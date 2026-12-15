from __future__ import annotations

import asyncio
import json
import re
import time
from typing import Any, AsyncGenerator, Literal
from urllib.parse import quote

from fastapi import APIRouter, HTTPException, Query, Request, Response
from fastapi.responses import PlainTextResponse, StreamingResponse
from pydantic import BaseModel, Field

from app.database import db, is_cache_fresh, utc_now_iso
from app.models import (
    AnalysisHistoryItem,
    AnalyzedRepo,
    BookmarkToggleRequest,
    CodeGraphSummary,
    CompareRequest,
    ComparisonReport,
    ConnectionTestRequest,
    ConnectionTestResponse,
    DirectAnalyzeRequest,
    ExtractionSliceResponse,
    FileContentResponse,
    NoteUpdateRequest,
    PublicRuntimeConfig,
    RefreshRepoRequest,
    RepoAskRequest,
    RepoAskResponse,
    RuntimeConfig,
    SearchRequest,
    SearchSessionSummary,
)
from app.services.analyzer import (
    analyze_repository,
    answer_repo_question,
    build_heuristic_mermaid_diagram,
    test_llm_connection,
)
from app.services.code_graph import build_repo_code_graph, compute_extraction_slice
from app.services.comparator import (
    generate_comparison,
    render_batch_csv,
    render_batch_markdown,
    render_comparison_markdown,
    render_repo_markdown,
)
from app.services.external_metrics import fetch_external_health_metrics
from app.services.github_crawler import (
    GitHubCrawler,
    GitHubRateLimitError,
    parse_repo_identifier,
)
from app.services.health_evaluator import evaluate_health
from app.services.llm_client import LLMClientError, is_llm_configured, validate_llm_base_url
from app.services.query_planner import plan_github_queries

router = APIRouter(prefix="/api", tags=["reposcout"])


class BuildGraphRequest(BaseModel):
    force_refresh: bool = False
    max_files: int = Field(default=24, ge=4, le=40)


def _ensure_architecture_diagram(item: AnalyzedRepo) -> AnalyzedRepo:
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

# Short-lived in-memory cache for /api/health GitHub rate-limit probe (avoids slow network stalls)
_rate_limit_cache: dict[str, Any] = {"ts": 0.0, "token_hash": "", "data": None}
_RATE_LIMIT_TTL_SECONDS = 30.0


def _invalidate_rate_limit_cache() -> None:
    _rate_limit_cache["ts"] = 0.0
    _rate_limit_cache["data"] = None


def _safe_filename(name: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", name).strip("._")
    return cleaned or "reposcout_export"


class UpdateSettingsRequest(BaseModel):
    github_token: str | None = None
    llm_api_base: str | None = None
    llm_api_key: str | None = None
    llm_model: str | None = None


class BatchExportRequest(BaseModel):
    requirement: str = ""
    format: Literal["markdown", "csv", "json"] = "markdown"
    items: list[AnalyzedRepo] = Field(..., min_length=1)


def _sse_event(event: str, payload: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"


@router.get("/health")
async def get_health(refresh_quota: bool = False) -> dict:
    cfg = await db.get_runtime_config()
    public_cfg = await db.get_public_runtime_config()
    stats = await db.get_stats()

    token_key = str(hash(cfg.github_token))
    now = time.monotonic()
    if (
        not refresh_quota
        and _rate_limit_cache["data"] is not None
        and _rate_limit_cache["token_hash"] == token_key
        and (now - _rate_limit_cache["ts"]) < _RATE_LIMIT_TTL_SECONDS
    ):
        rate_limit = _rate_limit_cache["data"]
    else:
        crawler = GitHubCrawler(token=cfg.github_token, timeout=4.0)
        try:
            rate_limit = await crawler.get_rate_limit()
            _rate_limit_cache["ts"] = now
            _rate_limit_cache["token_hash"] = token_key
            _rate_limit_cache["data"] = rate_limit
        except Exception:
            rate_limit = {"core_remaining": None, "core_limit": None}

    from pathlib import Path

    project_root = str(Path(__file__).resolve().parent.parent.parent)
    return {
        "status": "ok",
        "config": public_cfg.model_dump(),
        "github_rate_limit": rate_limit,
        "stats": stats,
        "mcp": {
            "endpoint": "/mcp",
            "stdio": "python3 -m app.mcp_server",
            "project_root": project_root,
        },
    }


@router.get("/stats")
async def get_stats() -> dict[str, int]:
    return await db.get_stats()


@router.get("/settings", response_model=PublicRuntimeConfig)
async def get_settings() -> PublicRuntimeConfig:
    return await db.get_public_runtime_config()


@router.put("/settings", response_model=PublicRuntimeConfig)
async def update_settings(body: UpdateSettingsRequest) -> PublicRuntimeConfig:
    validated_base = body.llm_api_base
    if validated_base is not None and validated_base.strip():
        try:
            validated_base = validate_llm_base_url(validated_base)
        except LLMClientError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    _invalidate_rate_limit_cache()
    return await db.update_runtime_config(
        github_token=body.github_token,
        llm_api_base=validated_base,
        llm_api_key=body.llm_api_key,
        llm_model=body.llm_model,
    )


@router.post("/settings/test", response_model=ConnectionTestResponse)
async def test_settings_connection(body: ConnectionTestRequest) -> ConnectionTestResponse:
    saved = await db.get_runtime_config()

    gh_token = saved.github_token
    if body.github_token is not None and body.github_token.strip():
        gh_token = "" if body.github_token.strip().lower() == "clear" else body.github_token.strip()

    llm_key = saved.llm_api_key
    if body.llm_api_key is not None and body.llm_api_key.strip():
        llm_key = "" if body.llm_api_key.strip().lower() == "clear" else body.llm_api_key.strip()

    effective = RuntimeConfig(
        github_token=gh_token,
        llm_api_base=(body.llm_api_base or saved.llm_api_base).strip(),
        llm_api_key=llm_key,
        llm_model=(body.llm_model or saved.llm_model).strip(),
    )

    crawler = GitHubCrawler(token=effective.github_token, timeout=12.0)
    (gh_ok, gh_msg, gh_rl), (llm_ok, llm_msg) = await asyncio.gather(
        crawler.verify_token(),
        test_llm_connection(effective),
    )

    return ConnectionTestResponse(
        github_ok=gh_ok,
        github_message=gh_msg,
        github_rate_limit=gh_rl,
        llm_ok=llm_ok,
        llm_message=llm_msg,
    )


@router.post("/discover/stream")
async def discover_repositories_stream(body: SearchRequest, request: Request) -> StreamingResponse:
    async def event_generator() -> AsyncGenerator[str, None]:
        tasks: list[asyncio.Task[AnalyzedRepo]] = []
        try:
            cfg = await db.get_runtime_config()
            mode = "llm" if is_llm_configured(cfg) else "heuristic"

            yield _sse_event(
                "stage",
                {
                    "step": "planning",
                    "message": "正在拆解你的需求，生成精准 GitHub 检索策略...",
                    "analysis_mode": mode,
                },
            )

            planned_queries, plan_fallback = await plan_github_queries(
                body.requirement,
                cfg,
                language=body.language,
            )
            if plan_fallback:
                yield _sse_event("fallback_warning", {"message": plan_fallback})

            yield _sse_event(
                "queries",
                {
                    "queries": planned_queries,
                    "message": f"已生成 {len(planned_queries)} 组检索词，正在检索 GitHub 候选项目...",
                },
            )

            async with GitHubCrawler(token=cfg.github_token) as crawler:
                candidates = await crawler.search_repositories(
                    planned_queries,
                    language=body.language,
                    min_stars=body.min_stars,
                    limit=body.limit,
                    sort_by=body.sort_by,
                    include_archived=body.include_archived,
                    exclude_awesome=body.exclude_awesome,
                    updated_within_days=body.updated_within_days,
                )

                if not candidates:
                    yield _sse_event(
                        "done",
                        {
                            "session_id": "",
                            "planned_queries": planned_queries,
                            "total": 0,
                            "message": "未检索到满足条件的工程项目，建议调低最低 Star 数、放宽活跃时间或取消过滤榜单重试。",
                        },
                    )
                    return

                yield _sse_event(
                    "stage",
                    {
                        "step": "crawling",
                        "total": len(candidates),
                        "message": f"召回 {len(candidates)} 个候选工程项目，正在并发爬取 README、目录树、OpenSSF/OpenDigger 指标...",
                    },
                )

                semaphore = asyncio.Semaphore(3)
                analyzed_results: list[AnalyzedRepo] = []
                notified_fallback = False

                async def _process_one(raw_item: dict) -> AnalyzedRepo:
                    full_name = raw_item["full_name"]
                    async with semaphore:
                        cached = await db.get_cached_repo(full_name) if body.use_cache else None
                        if cached and is_cache_fresh(cached[0].crawled_at, body.cache_ttl_hours):
                            repo_meta, health_report = cached[0], cached[1]
                        else:
                            repo_meta, ext_metrics = await asyncio.gather(
                                crawler.fetch_repository_details(full_name, base_item=raw_item),
                                fetch_external_health_metrics(full_name),
                            )
                            health_report = evaluate_health(repo_meta, external=ext_metrics)

                        analysis = await analyze_repository(
                            repo_meta,
                            health_report,
                            body.requirement,
                            cfg,
                        )
                        saved = await db.upsert_repository(
                            repo_meta,
                            health_report,
                            analysis=analysis,
                            requirement=body.requirement,
                        )
                        assert saved is not None
                        return _ensure_architecture_diagram(saved)

                tasks = [asyncio.create_task(_process_one(item)) for item in candidates]
                completed = 0
                for coro in asyncio.as_completed(tasks):
                    if await request.is_disconnected():
                        return
                    try:
                        result = await coro
                        completed += 1
                        analyzed_results.append(result)
                        if result.analysis.fallback_reason and not notified_fallback:
                            notified_fallback = True
                            yield _sse_event("fallback_warning", {"message": result.analysis.fallback_reason})
                        yield _sse_event(
                            "repo_result",
                            {
                                "completed": completed,
                                "total": len(candidates),
                                "item": result.model_dump(),
                            },
                        )
                    except GitHubRateLimitError as exc:
                        yield _sse_event("error", {"message": str(exc)})
                        return
                    except asyncio.CancelledError:
                        return
                    except Exception as exc:
                        completed += 1
                        yield _sse_event(
                            "warning",
                            {"completed": completed, "total": len(candidates), "message": f"单个仓库解析跳过：{exc}"},
                        )

            analyzed_results.sort(
                key=lambda r: (r.analysis.match_score, r.health.total_score, r.repo.stars),
                reverse=True,
            )

            session_id = await db.save_search_session(
                requirement=body.requirement,
                planned_queries=planned_queries,
                language=body.language,
                min_stars=body.min_stars,
                results=analyzed_results,
            )

            yield _sse_event(
                "done",
                {
                    "session_id": session_id,
                    "planned_queries": planned_queries,
                    "total": len(analyzed_results),
                    "analysis_mode": mode,
                    "message": f"分析完成，共深度解析 {len(analyzed_results)} 个开源项目。",
                },
            )
        except GitHubRateLimitError as exc:
            yield _sse_event("error", {"message": str(exc)})
        except asyncio.CancelledError:
            return
        except Exception as exc:
            yield _sse_event("error", {"message": f"检索分析过程中出现异常：{exc}"})
        finally:
            for pending in tasks:
                if not pending.done():
                    pending.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.post("/analyze-urls", response_model=list[AnalyzedRepo])
async def analyze_direct_repos(body: DirectAnalyzeRequest, response: Response) -> list[AnalyzedRepo]:
    normalized: list[str] = []
    invalid: list[str] = []
    for raw in body.repos:
        parsed = parse_repo_identifier(raw)
        if parsed:
            if parsed not in normalized:
                normalized.append(parsed)
        else:
            invalid.append(raw)

    if not normalized:
        raise HTTPException(
            status_code=400,
            detail=f"未能识别有效的 GitHub 仓库格式（请输入 owner/repo 或完整 GitHub URL）：{', '.join(invalid)}",
        )

    cfg = await db.get_runtime_config()
    semaphore = asyncio.Semaphore(3)
    skipped: list[str] = [f"{bad}（格式无效）" for bad in invalid]

    async with GitHubCrawler(token=cfg.github_token) as crawler:

        async def _analyze_one(full_name: str) -> AnalyzedRepo | None:
            async with semaphore:
                cached = None if body.force_refresh else await db.get_cached_repo(full_name)
                if cached and is_cache_fresh(cached[0].crawled_at, 24):
                    repo_meta, health_report = cached[0], cached[1]
                else:
                    repo_meta, ext_metrics = await asyncio.gather(
                        crawler.fetch_repository_details(full_name),
                        fetch_external_health_metrics(full_name),
                    )
                    health_report = evaluate_health(repo_meta, external=ext_metrics)

                analysis = await analyze_repository(repo_meta, health_report, body.requirement, cfg)
                saved = await db.upsert_repository(
                    repo_meta,
                    health_report,
                    analysis=analysis,
                    requirement=body.requirement,
                )
                return _ensure_architecture_diagram(saved) if saved else None

        outcomes = await asyncio.gather(*(_analyze_one(fn) for fn in normalized), return_exceptions=True)

    results: list[AnalyzedRepo] = []
    first_not_found: str | None = None
    for full_name, outcome in zip(normalized, outcomes):
        if isinstance(outcome, GitHubRateLimitError):
            raise HTTPException(status_code=429, detail=str(outcome))
        if isinstance(outcome, ValueError):
            if first_not_found is None:
                first_not_found = str(outcome)
            skipped.append(f"{full_name}（未找到仓库）")
            continue
        if isinstance(outcome, Exception):
            skipped.append(f"{full_name}（{outcome}）")
            continue
        if outcome is not None:
            results.append(outcome)

    if not results:
        raise HTTPException(
            status_code=404,
            detail=first_not_found or f"所有指定仓库均分析失败：{'; '.join(skipped)}",
        )

    if skipped:
        response.headers["X-RepoScout-Skipped"] = quote(json.dumps(skipped, ensure_ascii=False))

    results.sort(key=lambda r: (r.analysis.match_score, r.health.total_score), reverse=True)
    return results


@router.get("/sessions", response_model=list[SearchSessionSummary])
async def list_sessions(limit: int = Query(default=20, ge=1, le=50)) -> list[SearchSessionSummary]:
    return await db.list_search_sessions(limit=limit)


@router.get("/sessions/{session_id}")
async def get_session(session_id: str) -> dict:
    session = await db.get_search_session(session_id)
    if not session:
        raise HTTPException(status_code=404, detail="未找到该检索记录")
    return session


@router.delete("/sessions/{session_id}")
async def delete_session(session_id: str) -> dict:
    ok = await db.delete_search_session(session_id)
    if not ok:
        raise HTTPException(status_code=404, detail="未找到该检索记录")
    return {"ok": True}


@router.post("/export/batch")
async def export_batch_results(body: BatchExportRequest) -> PlainTextResponse:
    if body.format == "csv":
        content = render_batch_csv(body.items)
        return PlainTextResponse(
            content="\ufeff" + content,
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="reposcout_results.csv"'},
        )
    if body.format == "json":
        content = json.dumps([it.model_dump() for it in body.items], ensure_ascii=False, indent=2)
        return PlainTextResponse(
            content=content,
            media_type="application/json; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="reposcout_results.json"'},
        )
    content = render_batch_markdown(body.requirement, body.items)
    return PlainTextResponse(
        content=content,
        media_type="text/markdown; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="reposcout_summary.md"'},
    )


@router.get("/repos", response_model=list[AnalyzedRepo])
async def list_repos(
    bookmarked_only: bool = False,
    q: str = "",
    language: str = "",
    tag: str = "",
    sort_by: Literal["updated", "match", "health", "stars"] = "updated",
    limit: int = Query(default=100, ge=1, le=200),
) -> list[AnalyzedRepo]:
    items = await db.list_repositories(
        bookmarked_only=bookmarked_only,
        query=q,
        language=language,
        tag=tag,
        sort_by=sort_by,
        limit=limit,
    )
    return [_ensure_architecture_diagram(it) for it in items]


@router.get("/repos/{owner}/{repo}", response_model=AnalyzedRepo)
async def get_repo(owner: str, repo: str) -> AnalyzedRepo:
    full_name = f"{owner}/{repo}"
    cached = await db.get_cached_repo(full_name)
    if not cached or not cached[2]:
        raise HTTPException(status_code=404, detail="项目尚未在本地分析库中")
    meta, health, analysis, bookmarked, req, user_note, user_tags = cached
    return _ensure_architecture_diagram(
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


@router.post("/repos/{owner}/{repo}/refresh", response_model=AnalyzedRepo)
async def refresh_repo(owner: str, repo: str, body: RefreshRepoRequest) -> AnalyzedRepo:
    full_name = f"{owner}/{repo}"
    cached = await db.get_cached_repo(full_name)
    req = body.requirement.strip() or (cached[4] if cached else "全面评估该开源项目的核心功能与架构")
    cfg = await db.get_runtime_config()

    try:
        async with GitHubCrawler(token=cfg.github_token) as crawler:
            meta, ext_metrics = await asyncio.gather(
                crawler.fetch_repository_details(full_name),
                fetch_external_health_metrics(full_name),
            )
    except GitHubRateLimitError as exc:
        raise HTTPException(status_code=429, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    health = evaluate_health(meta, external=ext_metrics)
    analysis = await analyze_repository(meta, health, req, cfg)
    saved = await db.upsert_repository(meta, health, analysis=analysis, requirement=req)
    assert saved is not None
    return _ensure_architecture_diagram(saved)


@router.get("/repos/{owner}/{repo}/graph")
async def get_repo_code_graph(owner: str, repo: str) -> dict[str, Any]:
    full_name = f"{owner}/{repo}"
    graph = await db.get_code_graph(full_name)
    return {
        "exists": graph is not None,
        "graph": graph.model_dump() if graph is not None else None,
    }


@router.post("/repos/{owner}/{repo}/graph", response_model=CodeGraphSummary)
async def build_repo_graph_endpoint(
    owner: str,
    repo: str,
    body: BuildGraphRequest | None = None,
) -> CodeGraphSummary:
    req_body = body or BuildGraphRequest()
    item = await get_repo(owner, repo)
    if not req_body.force_refresh:
        existing = await db.get_code_graph(item.repo.full_name)
        if existing is not None:
            return existing

    cfg = await db.get_runtime_config()
    try:
        async with GitHubCrawler(token=cfg.github_token) as crawler:
            graph = await build_repo_code_graph(item.repo, crawler, max_files=req_body.max_files)
    except GitHubRateLimitError as exc:
        raise HTTPException(status_code=429, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"构建代码依赖图谱失败：{exc}") from exc

    await db.save_code_graph(graph)
    return graph


@router.get("/repos/{owner}/{repo}/graph/slice", response_model=ExtractionSliceResponse)
async def get_repo_graph_slice(
    owner: str,
    repo: str,
    path: str = Query(..., min_length=1, max_length=500),
    max_depth: int = Query(default=2, ge=1, le=4),
) -> ExtractionSliceResponse:
    full_name = f"{owner}/{repo}"
    graph = await db.get_code_graph(full_name)
    if graph is None:
        raise HTTPException(status_code=404, detail="尚未为该仓库构建代码依赖图谱，请先构建图谱。")
    return compute_extraction_slice(graph, path, max_depth=max_depth)


@router.get("/repos/{owner}/{repo}/file", response_model=FileContentResponse)
async def get_repo_file(
    owner: str,
    repo: str,
    path: str = Query(..., min_length=1, max_length=500),
) -> FileContentResponse:
    full_name = parse_repo_identifier(f"{owner}/{repo}")
    if not full_name:
        raise HTTPException(status_code=400, detail="无效的 GitHub 仓库标识")
    cached = await db.get_cached_repo(full_name)
    branch = cached[0].default_branch if cached else "main"
    cfg = await db.get_runtime_config()

    try:
        async with GitHubCrawler(token=cfg.github_token) as crawler:
            content, truncated, source = await crawler.fetch_file_content(full_name, branch, path)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except GitHubRateLimitError as exc:
        raise HTTPException(status_code=429, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"拉取文件内容失败：{exc}") from exc

    return FileContentResponse(
        full_name=full_name,
        path=path,
        content=content,
        truncated=truncated,
        source=source,
    )


@router.post("/repos/{owner}/{repo}/ask", response_model=RepoAskResponse)
async def ask_repo_question(owner: str, repo: str, body: RepoAskRequest) -> RepoAskResponse:
    item = await get_repo(owner, repo)
    cfg = await db.get_runtime_config()
    code_graph = await db.get_code_graph(item.repo.full_name)

    file_snippets: dict[str, str] = {}
    unique_paths = list(dict.fromkeys(p.strip() for p in body.file_paths if p and p.strip()))[:4]
    if unique_paths:
        async with GitHubCrawler(token=cfg.github_token) as crawler:

            async def _fetch_snippet(fpath: str) -> tuple[str, str]:
                try:
                    content, _, _ = await crawler.fetch_file_content(
                        item.repo.full_name,
                        item.repo.default_branch,
                        fpath,
                        max_chars=8000,
                    )
                    return fpath, content or ""
                except Exception:
                    return fpath, ""

            fetched = await asyncio.gather(*(_fetch_snippet(fp) for fp in unique_paths))
            for fpath, content in fetched:
                if content:
                    file_snippets[fpath] = content

    return await answer_repo_question(
        item.repo,
        item.health,
        item.analysis,
        body.question,
        file_snippets,
        cfg,
        code_graph=code_graph,
    )


@router.get("/repos/{owner}/{repo}/history", response_model=list[AnalysisHistoryItem])
async def get_repo_history(owner: str, repo: str) -> list[AnalysisHistoryItem]:
    return await db.list_repo_history(f"{owner}/{repo}")


@router.get("/repos/{owner}/{repo}/markdown")
async def export_repo_markdown(owner: str, repo: str) -> PlainTextResponse:
    item = await get_repo(owner, repo)
    md = render_repo_markdown(item)
    safe_name = f"{_safe_filename(owner)}_{_safe_filename(repo)}_report.md"
    return PlainTextResponse(
        content=md,
        media_type="text/markdown; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{safe_name}"'},
    )


@router.patch("/repos/{owner}/{repo}/bookmark")
async def toggle_bookmark(owner: str, repo: str, body: BookmarkToggleRequest) -> dict:
    ok = await db.set_bookmark(f"{owner}/{repo}", body.bookmarked)
    if not ok:
        raise HTTPException(status_code=404, detail="项目不存在")
    return {"ok": True, "full_name": f"{owner}/{repo}", "bookmarked": body.bookmarked}


@router.patch("/repos/{owner}/{repo}/notes")
async def update_repo_notes(owner: str, repo: str, body: NoteUpdateRequest) -> dict:
    ok = await db.update_notes_and_tags(
        f"{owner}/{repo}",
        user_note=body.user_note,
        user_tags=body.user_tags,
    )
    if not ok:
        raise HTTPException(status_code=404, detail="项目不存在")
    return {"ok": True, "user_note": body.user_note.strip(), "user_tags": body.user_tags}


@router.delete("/repos/{owner}/{repo}")
async def delete_repo(owner: str, repo: str) -> dict:
    ok = await db.delete_repository(f"{owner}/{repo}")
    if not ok:
        raise HTTPException(status_code=404, detail="项目不存在")
    return {"ok": True}


@router.post("/compare", response_model=ComparisonReport)
async def compare_repos(body: CompareRequest) -> ComparisonReport:
    unique_names: list[str] = []
    seen_lower: set[str] = set()
    for raw_name in body.repo_full_names:
        parsed = parse_repo_identifier(raw_name) or raw_name.strip()
        if parsed and parsed.lower() not in seen_lower:
            seen_lower.add(parsed.lower())
            unique_names.append(parsed)

    if len(unique_names) < 2:
        raise HTTPException(status_code=400, detail="至少需要 2 个不同的有效项目才能进行横向对比")

    cfg = await db.get_runtime_config()
    semaphore = asyncio.Semaphore(3)

    async with GitHubCrawler(token=cfg.github_token) as crawler:

        async def _resolve_repo(full_name: str) -> AnalyzedRepo | None:
            cached = await db.get_cached_repo(full_name)
            if cached and cached[2]:
                meta, health, analysis, bookmarked, req, user_note, user_tags = cached
                return _ensure_architecture_diagram(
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
            async with semaphore:
                meta, ext_metrics = await asyncio.gather(
                    crawler.fetch_repository_details(full_name),
                    fetch_external_health_metrics(full_name),
                )
                health = evaluate_health(meta, external=ext_metrics)
                analysis = await analyze_repository(meta, health, body.requirement or "多项目横向对比分析", cfg)
                saved = await db.upsert_repository(meta, health, analysis=analysis, requirement=body.requirement)
                return _ensure_architecture_diagram(saved) if saved else None

        outcomes = await asyncio.gather(*(_resolve_repo(fn) for fn in unique_names), return_exceptions=True)

    analyzed_list: list[AnalyzedRepo] = []
    for outcome in outcomes:
        if isinstance(outcome, GitHubRateLimitError):
            raise HTTPException(status_code=429, detail=str(outcome))
        if isinstance(outcome, ValueError):
            raise HTTPException(status_code=404, detail=str(outcome))
        if isinstance(outcome, Exception):
            raise HTTPException(status_code=502, detail=f"获取对比项目失败：{outcome}")
        if outcome is not None:
            analyzed_list.append(outcome)

    if len(analyzed_list) < 2:
        raise HTTPException(status_code=400, detail="至少需要 2 个有效项目才能进行横向对比")

    report = await generate_comparison(analyzed_list, body.requirement, cfg)
    await db.save_comparison(report)
    return report


@router.get("/comparisons", response_model=list[ComparisonReport])
async def list_comparisons(limit: int = Query(default=15, ge=1, le=50)) -> list[ComparisonReport]:
    return await db.list_comparisons(limit=limit)


@router.delete("/comparisons/{comparison_id}")
async def delete_comparison(comparison_id: str) -> dict:
    ok = await db.delete_comparison(comparison_id)
    if not ok:
        raise HTTPException(status_code=404, detail="未找到该对比记录")
    return {"ok": True}


@router.post("/compare/markdown")
async def export_comparison_markdown(report: ComparisonReport) -> PlainTextResponse:
    md = render_comparison_markdown(report)
    safe_id = _safe_filename(report.id)
    return PlainTextResponse(
        content=md,
        media_type="text/markdown; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="comparison_{safe_id}.md"'},
    )
