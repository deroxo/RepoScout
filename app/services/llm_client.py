from __future__ import annotations

import asyncio
import json
from typing import Any
from urllib.parse import urlparse

import httpx

from app.models import RuntimeConfig


class LLMClientError(RuntimeError):
    """Structured error raised when an OpenAI-compatible LLM request fails."""

    def __init__(self, message: str, *, status_code: int | None = None, is_timeout: bool = False) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.is_timeout = is_timeout


def is_local_ollama_base(base_url: str) -> bool:
    """Detect local Ollama OpenAI-compatible endpoints that do not require an API key."""
    cleaned = base_url.strip()
    if not cleaned:
        return False
    parsed = urlparse(cleaned)
    host = (parsed.hostname or "").lower()
    return parsed.scheme in {"http", "https"} and host in {"localhost", "127.0.0.1", "host.docker.internal"} and parsed.port == 11434


def is_llm_configured(config: RuntimeConfig) -> bool:
    base = config.llm_api_base.strip()
    if not base:
        return False
    return bool(config.llm_api_key.strip()) or is_local_ollama_base(base)


def validate_llm_base_url(base_url: str) -> str:
    cleaned = base_url.strip().rstrip("/")
    parsed = urlparse(cleaned)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise LLMClientError("LLM API Base URL 格式无效，仅支持 http:// 或 https:// 地址")
    return cleaned


def extract_json_object(text: str) -> dict[str, Any] | list[Any] | None:
    """Extract the first valid JSON object or array from an LLM response safely."""
    if not text:
        return None
    cleaned = text.strip()

    # Strip fenced markdown code blocks if present
    if cleaned.startswith("```"):
        lines = cleaned.splitlines()
        if lines and lines[0].strip().startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        cleaned = "\n".join(lines).strip()

    try:
        return json.loads(cleaned)
    except json.JSONDecodeError:
        pass

    # Balanced brace/bracket scan to avoid greedy regex capturing trailing prose
    decoder = json.JSONDecoder()
    for idx, ch in enumerate(cleaned):
        if ch in "{[":
            try:
                obj, _ = decoder.raw_decode(cleaned, idx)
                if isinstance(obj, (dict, list)):
                    return obj
            except json.JSONDecodeError:
                continue
    return None


def _extract_choice_content(data: dict[str, Any]) -> str:
    choices = data.get("choices")
    if not isinstance(choices, list) or not choices:
        return ""
    first = choices[0]
    if not isinstance(first, dict):
        return ""
    message = first.get("message")
    if not isinstance(message, dict):
        return ""
    content = message.get("content")
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts: list[str] = []
        for chunk in content:
            if isinstance(chunk, dict) and isinstance(chunk.get("text"), str):
                parts.append(chunk["text"])
            elif isinstance(chunk, str):
                parts.append(chunk)
        return "\n".join(parts).strip()
    return ""


async def chat_completion(
    config: RuntimeConfig,
    messages: list[dict[str, str]],
    *,
    temperature: float = 0.2,
    max_tokens: int | None = None,
    timeout: float = 45.0,
    retries: int = 1,
) -> str:
    """Call an OpenAI-compatible /chat/completions endpoint with bounded retry on transient errors."""
    base_url = validate_llm_base_url(config.llm_api_base)
    endpoint = f"{base_url}/chat/completions"
    headers = {"Content-Type": "application/json"}
    api_key = config.llm_api_key.strip()
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    elif is_local_ollama_base(base_url):
        headers["Authorization"] = "Bearer ollama"
    payload: dict[str, Any] = {
        "model": config.llm_model.strip() or "gpt-4o-mini",
        "temperature": temperature,
        "messages": messages,
    }
    if max_tokens is not None:
        payload["max_tokens"] = max_tokens

    last_error: LLMClientError | None = None
    attempts = max(1, retries + 1)

    async with httpx.AsyncClient(timeout=timeout) as client:
        for attempt in range(attempts):
            try:
                resp = await client.post(endpoint, headers=headers, json=payload)
                if resp.status_code in {429, 500, 502, 503, 504} and attempt < attempts - 1:
                    await asyncio.sleep(0.6 * (attempt + 1))
                    continue
                resp.raise_for_status()
                data = resp.json()
                return _extract_choice_content(data)
            except httpx.HTTPStatusError as exc:
                detail = exc.response.text[:140].strip()
                last_error = LLMClientError(
                    f"HTTP {exc.response.status_code}: {detail}" if detail else f"HTTP {exc.response.status_code}",
                    status_code=exc.response.status_code,
                )
                break
            except httpx.TimeoutException as exc:
                last_error = LLMClientError("请求超时", is_timeout=True)
                if attempt < attempts - 1:
                    await asyncio.sleep(0.5)
                    continue
                raise last_error from exc
            except Exception as exc:
                last_error = LLMClientError(f"{type(exc).__name__}: {exc}")
                if attempt < attempts - 1:
                    await asyncio.sleep(0.5)
                    continue
                break

    assert last_error is not None
    raise last_error
