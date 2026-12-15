from __future__ import annotations

import asyncio
import json
import sys
from typing import Any

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse

from app.database import db, is_cache_fresh, utc_now_iso
from app.models import AnalyzedRepo
from app.services.analyzer import analyze_repository, build_heuristic_mermaid_diagram
from app.services.code_graph import build_repo_code_graph, compute_extraction_slice
from app.services.comparator import generate_comparison, render_comparison_markdown, render_repo_markdown
from app.services.external_metrics import fetch_external_health_metrics
from app.services.github_crawler import GitHubCrawler, parse_repo_identifier
from app.services.health_evaluator import evaluate_health

MCP_SERVER_NAME = "reposcout-mcp"
MCP_SERVER_VERSION = "0.3.0"
SUPPORTED_PROTOCOL_VERSIONS = ("2025-03-26", "2024-11-05")

MCP_TOOLS: list[dict[str, Any]] = [
    {
        "name": "search_library",
        "description": "Search the local RepoScout SQLite FTS5 library of analyzed GitHub repositories by keyword, language, tag, or bookmark state.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Full-text search query (repo name, tech stack, modules, notes, or requirement)."},
                "language": {"type": "string", "description": "Optional programming language filter (e.g. Python, TypeScript, Go, Rust)."},
                "tag": {"type": "string", "description": "Optional status tag filter (e.g. 待验证, 核心复用, 架构参考, 已选用)."},
                "bookmarked_only": {"type": "boolean", "default": False},
                "sort_by": {"type": "string", "enum": ["updated", "match", "health", "stars"], "default": "updated"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 30, "default": 10},
            },
        },
    },
    {
        "name": "get_repo_report",
        "description": "Get the full structured evaluation report (match score, reusable modules, architecture, OpenSSF/OpenDigger health, and notes) for an analyzed repository.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "repo": {"type": "string", "description": "GitHub repository identifier (owner/repo or URL)."},
                "format": {"type": "string", "enum": ["markdown", "json"], "default": "markdown"},
            },
            "required": ["repo"],
        },
    },
    {
        "name": "get_repo_architecture",
        "description": "Inspect a repository's architecture pattern, Mermaid architecture diagram, clickable node paths, and SQLite Tree-sitter code dependency graph / extraction slice.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "repo": {"type": "string", "description": "GitHub repository identifier (owner/repo or URL)."},
                "build_graph": {
                    "type": "boolean",
                    "default": False,
                    "description": "If true and no SQLite code graph exists yet, fetch core files via raw.githubusercontent.com and build the AST dependency graph.",
                },
                "slice_path": {
                    "type": "string",
                    "description": "Optional file or module directory path to compute transitive extraction dependencies and upstream callers.",
                },
            },
            "required": ["repo"],
        },
    },
    {
        "name": "get_repo_file",
        "description": "Read a specific source file from a GitHub repository on demand (uses raw.githubusercontent.com first for zero GitHub API quota).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "repo": {"type": "string", "description": "GitHub repository identifier (owner/repo or URL)."},
                "path": {"type": "string", "description": "Relative file path inside the repository."},
                "max_chars": {"type": "integer", "minimum": 500, "maximum": 24000, "default": 12000},
            },
            "required": ["repo", "path"],
        },
    },
    {
        "name": "analyze_github_repo",
        "description": "Crawl and analyze any public GitHub repository against a requirement, enriching health with OpenSSF Scorecard & OpenDigger and saving to RepoScout's local SQLite library.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "repo": {"type": "string", "description": "GitHub repository URL or owner/repo."},
                "requirement": {
                    "type": "string",
                    "default": "全面评估该开源项目的核心功能、可复用业务模块与架构设计",
                    "description": "Target business or architecture requirement to evaluate against.",
                },
                "force_refresh": {"type": "boolean", "default": False},
            },
            "required": ["repo"],
        },
    },
    {
        "name": "compare_repos",
        "description": "Generate a structured side-by-side comparison matrix across 2 to 5 GitHub repositories.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "repos": {
                    "type": "array",
                    "items": {"type": "string"},
                    "minItems": 2,
                    "maxItems": 5,
                    "description": "List of 2 to 5 GitHub repository identifiers (owner/repo).",
                },
                "requirement": {"type": "string", "default": ""},
            },
            "required": ["repos"],
        },
    },
]


def _jsonrpc_result(req_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _jsonrpc_error(req_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}


def _tool_text(text: str, *, is_error: bool = False) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}], "isError": is_error}


def _ensure_mermaid(item: AnalyzedRepo) -> AnalyzedRepo:
    if not item.analysis.architecture.mermaid_diagram:
        diagram, node_paths = build_heuristic_mermaid_diagram(
            item.repo,
            item.analysis.architecture.tech_stack,
            item.analysis.architecture.entry_points,
            item.analysis.architecture.key_directories,
        )
        item.analysis.architecture.mermaid_diagram = diagram
        item.analysis.architecture.diagram_node_paths = node_paths
    return item


async def _load_analyzed_repo(full_name: str) -> AnalyzedRepo | None:
    cached = await db.get_cached_repo(full_name)
    if not cached or not cached[2]:
        return None
    meta, health, analysis, bookmarked, req, user_note, user_tags = cached
    return _ensure_mermaid(
        AnalyzedRepo(
            repo=meta,
            health=health,
            analysis=analysis,
            requirement=req,
            analyzed_at=meta.crawled_at or utc_now_iso(),
            bookmarked=bookmarked,
            user_note=user_note,
            user_tags=user_tags,
        )
    )


def _safe_int(value: Any, default: int, lo: int, hi: int) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, parsed))


def _is_allowed_mcp_origin(origin: str, request_host: str) -> bool:
    """Reject cross-site browser origins to guard local MCP Streamable HTTP against DNS rebinding."""
    if not origin:
        return True
    from urllib.parse import urlparse

    parsed = urlparse(origin)
    host = (parsed.hostname or "").lower()
    if host in {"localhost", "127.0.0.1", "::1"}:
        return True
    req_host = (request_host or "").split(":", 1)[0].lower()
    return bool(req_host and host == req_host)


async def _call_tool(name: str, args: dict[str, Any]) -> dict[str, Any]:
    if name == "search_library":
        items = await db.list_repositories(
            query=str(args.get("query") or ""),
            language=str(args.get("language") or ""),
            tag=str(args.get("tag") or ""),
            bookmarked_only=bool(args.get("bookmarked_only", False)),
            sort_by=str(args.get("sort_by") or "updated"),
            limit=_safe_int(args.get("limit"), 10, 1, 30),
        )
        summary = [
            {
                "full_name": it.repo.full_name,
                "url": it.repo.html_url,
                "language": it.repo.language,
                "stars": it.repo.stars,
                "match_score": it.analysis.match_score,
                "reference_type": it.analysis.reference_type,
                "health_score": it.health.total_score,
                "health_grade": it.health.grade,
                "license": it.health.license_type,
                "one_liner": it.analysis.one_liner,
                "reusable_modules": [m.name for m in it.analysis.reusable_modules[:3]],
                "bookmarked": it.bookmarked,
                "user_tags": it.user_tags,
            }
            for it in items
        ]
        return _tool_text(json.dumps({"count": len(summary), "items": summary}, ensure_ascii=False, indent=2))

    if name == "get_repo_report":
        full_name = parse_repo_identifier(str(args.get("repo") or ""))
        if not full_name:
            return _tool_text("无效仓库名，请传入 owner/repo 或 GitHub URL。", is_error=True)
        item = await _load_analyzed_repo(full_name)
        if item is None:
            return _tool_text(
                f"本地项目库中尚未收录 {full_name}，可先调用 analyze_github_repo 工具进行分析。",
                is_error=True,
            )
        fmt = str(args.get("format") or "markdown").lower()
        if fmt == "json":
            return _tool_text(item.model_dump_json(indent=2))
        return _tool_text(render_repo_markdown(item))

    if name == "get_repo_architecture":
        full_name = parse_repo_identifier(str(args.get("repo") or ""))
        if not full_name:
            return _tool_text("无效仓库名，请传入 owner/repo 或 GitHub URL。", is_error=True)
        item = await _load_analyzed_repo(full_name)
        if item is None:
            return _tool_text(
                f"本地项目库中尚未收录 {full_name}，请先调用 analyze_github_repo。",
                is_error=True,
            )
        graph = await db.get_code_graph(item.repo.full_name)
        if graph is None and bool(args.get("build_graph", False)):
            cfg = await db.get_runtime_config()
            async with GitHubCrawler(token=cfg.github_token) as crawler:
                graph = await build_repo_code_graph(item.repo, crawler)
            await db.save_code_graph(graph)

        payload: dict[str, Any] = {
            "full_name": item.repo.full_name,
            "architecture": item.analysis.architecture.model_dump(),
            "has_code_graph": graph is not None,
        }
        if graph is not None:
            payload["code_graph"] = {
                "parser_engine": graph.parser_engine,
                "file_count": graph.file_count,
                "symbol_count": graph.symbol_count,
                "edge_count": graph.edge_count,
                "hub_files": graph.hub_files,
                "communities": [c.model_dump() for c in graph.communities[:8]],
                "edges": [e.model_dump() for e in graph.edges[:40]],
                "mermaid_dependency": graph.mermaid_dependency,
                "mermaid_node_paths": graph.mermaid_node_paths,
                "built_at": graph.built_at,
            }
            slice_path = str(args.get("slice_path") or "").strip()
            if slice_path:
                payload["extraction_slice"] = compute_extraction_slice(graph, slice_path).model_dump()
        return _tool_text(json.dumps(payload, ensure_ascii=False, indent=2))

    if name == "get_repo_file":
        full_name = parse_repo_identifier(str(args.get("repo") or ""))
        path = str(args.get("path") or "").strip()
        if not full_name or not path:
            return _tool_text("必须提供合法的 repo（owner/repo）与 path 参数。", is_error=True)
        max_chars = _safe_int(args.get("max_chars"), 12000, 500, 24000)
        cached = await db.get_cached_repo(full_name)
        branch = cached[0].default_branch if cached else "main"
        cfg = await db.get_runtime_config()
        try:
            async with GitHubCrawler(token=cfg.github_token) as crawler:
                content, truncated, source = await crawler.fetch_file_content(
                    full_name, branch, path, max_chars=max_chars
                )
        except Exception as exc:
            return _tool_text(f"读取 {full_name}/{path} 失败：{exc}", is_error=True)
        header = f"# {full_name} :: {path} (source={source}, truncated={truncated})\n\n"
        return _tool_text(header + content)

    if name == "analyze_github_repo":
        full_name = parse_repo_identifier(str(args.get("repo") or ""))
        if not full_name:
            return _tool_text("无效仓库名，请传入 owner/repo 或 GitHub URL。", is_error=True)
        requirement = str(args.get("requirement") or "").strip() or "全面评估该开源项目的核心功能、可复用业务模块与架构设计"
        force_refresh = bool(args.get("force_refresh", False))
        cfg = await db.get_runtime_config()

        cached = None if force_refresh else await db.get_cached_repo(full_name)
        if cached and is_cache_fresh(cached[0].crawled_at, 24):
            repo_meta, health_report = cached[0], cached[1]
        else:
            try:
                async with GitHubCrawler(token=cfg.github_token) as crawler:
                    repo_meta, external = await asyncio.gather(
                        crawler.fetch_repository_details(full_name),
                        fetch_external_health_metrics(full_name),
                    )
            except Exception as exc:
                return _tool_text(f"抓取 {full_name} 失败：{exc}", is_error=True)
            health_report = evaluate_health(repo_meta, external=external)

        analysis = await analyze_repository(repo_meta, health_report, requirement, cfg)
        saved = await db.upsert_repository(repo_meta, health_report, analysis=analysis, requirement=requirement)
        assert saved is not None
        return _tool_text(render_repo_markdown(saved))

    if name == "compare_repos":
        raw_repos = args.get("repos") or []
        if not isinstance(raw_repos, list) or len(raw_repos) < 2:
            return _tool_text("repos 参数至少需要包含 2 个 GitHub 仓库。", is_error=True)
        unique_names: list[str] = []
        seen_lower: set[str] = set()
        for raw_name in raw_repos:
            fn = parse_repo_identifier(str(raw_name))
            if fn and fn.lower() not in seen_lower:
                seen_lower.add(fn.lower())
                unique_names.append(fn)
            if len(unique_names) >= 5:
                break
        if len(unique_names) < 2:
            return _tool_text("去重后有效仓库不足 2 个，无法生成横向对比矩阵。", is_error=True)

        requirement = str(args.get("requirement") or "")
        cfg = await db.get_runtime_config()
        sem = asyncio.Semaphore(3)

        async with GitHubCrawler(token=cfg.github_token) as crawler:

            async def _resolve_one(fn: str) -> AnalyzedRepo | None:
                item = await _load_analyzed_repo(fn)
                if item is not None:
                    return item
                async with sem:
                    try:
                        meta, ext = await asyncio.gather(
                            crawler.fetch_repository_details(fn),
                            fetch_external_health_metrics(fn),
                        )
                        health = evaluate_health(meta, external=ext)
                        analysis = await analyze_repository(meta, health, requirement or "多项目横向对比分析", cfg)
                        return await db.upsert_repository(meta, health, analysis=analysis, requirement=requirement)
                    except Exception:
                        return None

            resolved = await asyncio.gather(*(_resolve_one(fn) for fn in unique_names))

        analyzed = [it for it in resolved if it is not None]
        if len(analyzed) < 2:
            return _tool_text("有效仓库不足 2 个，无法生成横向对比矩阵。", is_error=True)
        report = await generate_comparison(analyzed, requirement, cfg)
        await db.save_comparison(report)
        return _tool_text(render_comparison_markdown(report))

    return _tool_text(f"未知 MCP 工具：{name}", is_error=True)


async def _list_resources() -> list[dict[str, Any]]:
    resources: list[dict[str, Any]] = [
        {
            "uri": "reposcout://library",
            "name": "RepoScout 本地项目库索引",
            "description": "所有已分析 GitHub 开源项目的结构化清单（JSON）。",
            "mimeType": "application/json",
        }
    ]
    items = await db.list_repositories(limit=40)
    for it in items:
        resources.append(
            {
                "uri": f"reposcout://repo/{it.repo.full_name}",
                "name": f"{it.repo.full_name} 调研报告",
                "description": it.analysis.one_liner,
                "mimeType": "text/markdown",
            }
        )
    return resources


async def _read_resource(uri: str) -> dict[str, Any] | None:
    if uri == "reposcout://library":
        items = await db.list_repositories(limit=50)
        data = [
            {
                "full_name": it.repo.full_name,
                "match_score": it.analysis.match_score,
                "reference_type": it.analysis.reference_type,
                "health_score": it.health.total_score,
                "stars": it.repo.stars,
                "one_liner": it.analysis.one_liner,
            }
            for it in items
        ]
        return {
            "contents": [
                {
                    "uri": uri,
                    "mimeType": "application/json",
                    "text": json.dumps(data, ensure_ascii=False, indent=2),
                }
            ]
        }

    if uri.startswith("reposcout://repo/"):
        full_name = uri[len("reposcout://repo/") :].strip("/")
        item = await _load_analyzed_repo(full_name)
        if item is None:
            return None
        return {
            "contents": [
                {
                    "uri": uri,
                    "mimeType": "text/markdown",
                    "text": render_repo_markdown(item),
                }
            ]
        }
    return None


async def handle_mcp_message(message: dict[str, Any]) -> dict[str, Any] | None:
    """Process a single MCP JSON-RPC 2.0 request or notification."""
    if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
        return _jsonrpc_error(message.get("id") if isinstance(message, dict) else None, -32600, "Invalid Request")

    method = str(message.get("method") or "")
    req_id = message.get("id")
    params = message.get("params") if isinstance(message.get("params"), dict) else {}

    # Notifications have no id and expect no JSON-RPC response body
    if req_id is None and method.startswith("notifications/"):
        return None

    try:
        if method == "initialize":
            requested = str(params.get("protocolVersion") or SUPPORTED_PROTOCOL_VERSIONS[0])
            negotiated = requested if requested in SUPPORTED_PROTOCOL_VERSIONS else SUPPORTED_PROTOCOL_VERSIONS[0]
            return _jsonrpc_result(
                req_id,
                {
                    "protocolVersion": negotiated,
                    "capabilities": {
                        "tools": {"listChanged": False},
                        "resources": {"subscribe": False, "listChanged": False},
                    },
                    "serverInfo": {
                        "name": MCP_SERVER_NAME,
                        "version": MCP_SERVER_VERSION,
                    },
                },
            )

        if method == "ping":
            return _jsonrpc_result(req_id, {})

        if method == "tools/list":
            return _jsonrpc_result(req_id, {"tools": MCP_TOOLS})

        if method == "tools/call":
            tool_name = str(params.get("name") or "")
            arguments = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
            if not tool_name:
                return _jsonrpc_error(req_id, -32602, "Missing tool name")
            result = await _call_tool(tool_name, arguments)
            return _jsonrpc_result(req_id, result)

        if method == "resources/list":
            resources = await _list_resources()
            return _jsonrpc_result(req_id, {"resources": resources})

        if method == "resources/read":
            uri = str(params.get("uri") or "")
            if not uri:
                return _jsonrpc_error(req_id, -32602, "Missing resource uri")
            read_res = await _read_resource(uri)
            if read_res is None:
                return _jsonrpc_error(req_id, -32002, f"Resource not found: {uri}")
            return _jsonrpc_result(req_id, read_res)

        return _jsonrpc_error(req_id, -32601, f"Method not found: {method}")
    except Exception as exc:
        return _jsonrpc_error(req_id, -32603, f"Internal MCP error: {exc}")


mcp_router = APIRouter(tags=["mcp"])


@mcp_router.get("/mcp")
async def mcp_info(request: Request) -> dict[str, Any]:
    """Discoverability endpoint describing RepoScout's built-in MCP Server."""
    base_url = str(request.base_url).rstrip("/")
    return {
        "name": MCP_SERVER_NAME,
        "version": MCP_SERVER_VERSION,
        "protocol_versions": list(SUPPORTED_PROTOCOL_VERSIONS),
        "transport": "streamable-http",
        "endpoint": f"{base_url}/mcp",
        "stdio_command": ["python3", "-m", "app.mcp_server"],
        "tools": [t["name"] for t in MCP_TOOLS],
    }


@mcp_router.post("/mcp")
async def mcp_jsonrpc_endpoint(request: Request) -> Response:
    """MCP Streamable HTTP JSON-RPC 2.0 endpoint with Origin validation."""
    origin = request.headers.get("origin", "")
    if origin and not _is_allowed_mcp_origin(origin, request.headers.get("host", "")):
        return JSONResponse(_jsonrpc_error(None, -32000, "Forbidden cross-site Origin"), status_code=403)

    try:
        payload = await request.json()
    except Exception:
        return JSONResponse(_jsonrpc_error(None, -32700, "Parse error"), status_code=400)

    if isinstance(payload, list):
        responses = []
        for item in payload:
            res = await handle_mcp_message(item)
            if res is not None:
                responses.append(res)
        if not responses:
            return Response(status_code=202)
        return JSONResponse(responses)

    res = await handle_mcp_message(payload)
    if res is None:
        return Response(status_code=202)
    return JSONResponse(res)


async def _run_stdio_loop() -> None:
    """Run RepoScout MCP Server over standard input/output (newline-delimited JSON-RPC 2.0)."""
    await db.init()
    loop = asyncio.get_running_loop()
    while True:
        line = await loop.run_in_executor(None, sys.stdin.readline)
        if not line:
            break
        raw = line.strip()
        if not raw:
            continue
        try:
            msg = json.loads(raw)
        except json.JSONDecodeError:
            resp = _jsonrpc_error(None, -32700, "Parse error")
        else:
            resp = await handle_mcp_message(msg)
        if resp is not None:
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()


def main() -> None:
    asyncio.run(_run_stdio_loop())


if __name__ == "__main__":
    main()
