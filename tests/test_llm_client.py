import httpx
import pytest

from app.models import RuntimeConfig
from app.services.llm_client import (
    LLMClientError,
    chat_completion,
    extract_json_object,
    validate_llm_base_url,
)


def test_extract_json_object_handles_fences_and_trailing_braces():
    raw = (
        "Here is the analysis:\n"
        '```json\n{"match_score": 88, "nested": {"a": 1}}\n```\n'
        "Extra note {not json}"
    )
    parsed = extract_json_object(raw)
    assert parsed == {"match_score": 88, "nested": {"a": 1}}


def test_extract_json_object_ignores_leading_prose_and_trailing_object():
    raw = 'Sure! {"queries": ["rag python", "knowledge base"]} Hope this helps {foo: bar}.'
    parsed = extract_json_object(raw)
    assert parsed == {"queries": ["rag python", "knowledge base"]}


def test_validate_llm_base_url_rejects_non_http_schemes():
    assert validate_llm_base_url("https://api.openai.com/v1/") == "https://api.openai.com/v1"
    with pytest.raises(LLMClientError):
        validate_llm_base_url("file:///etc/passwd")
    with pytest.raises(LLMClientError):
        validate_llm_base_url("not-a-url")


@pytest.mark.asyncio
async def test_chat_completion_retries_once_on_transient_503(monkeypatch):
    attempts = {"count": 0}

    class FakeResponse:
        def __init__(self, status_code: int, payload: dict):
            self.status_code = status_code
            self._payload = payload
            self.text = str(payload)

        def raise_for_status(self):
            if self.status_code >= 400:
                req = httpx.Request("POST", "https://api.example.com/v1/chat/completions")
                raise httpx.HTTPStatusError("err", request=req, response=httpx.Response(self.status_code, request=req))

        def json(self):
            return self._payload

    class FakeAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def post(self, *args, **kwargs):
            attempts["count"] += 1
            if attempts["count"] == 1:
                return FakeResponse(503, {"error": "overloaded"})
            return FakeResponse(
                200,
                {"choices": [{"message": {"content": [{"type": "text", "text": "OK"}]}}]},
            )

    monkeypatch.setattr(httpx, "AsyncClient", FakeAsyncClient)
    cfg = RuntimeConfig(llm_api_base="https://api.example.com/v1", llm_api_key="sk-demo", llm_model="demo")
    reply = await chat_completion(cfg, [{"role": "user", "content": "ping"}], retries=1)
    assert reply == "OK"
    assert attempts["count"] == 2
