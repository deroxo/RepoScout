from __future__ import annotations

import asyncio
import json
from typing import AsyncGenerator

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import PlainTextResponse, StreamingResponse
from pydantic import BaseModel

from app.database import db, utc_now_iso
from app.models import (
    AnalyzedRepo,
    BookmarkToggleRequest,
    CompareRequest,
    ComparisonReport,
    DirectAnalyzeRequest,
    PublicRuntimeConfig,
    SearchRequest,
    SearchSessionSummary,
)
from app.services.analyzer import analyze_repository
from app.services.comparator import (
    generate_comparison,
    render_comparison_markdown,
    render_repo_markdown,
)
from app.services.github_crawler import (
    GitHubCrawler,
    GitHubRateLimitError,
    parse_repo_identifier,
)
from app.services.health_evaluator import evaluate_health
from app.services.query_planner import plan_github_queries

router = APIRouter(prefix="/api", tags=["reposcout"])


class UpdateSettingsRequest(BaseModel):
    github_token: str | None = None
    llm_api_base: str | None = None
    llm_api_key: str | None = None
    llm_model: str | None = None


def _sse_event(event: str, payload: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"


@router.get("/health")
async def get_health() -> dict:
    cfg = await db.get_runtime_config()
    public_cfg = await db.get_public_runtime_config()
    crawler = GitHubCrawler(token=cfg.github_token)
    try:
        rate_limit = await crawler.get_rate_limit()
    except Exception:
        rate_limit = {"core_remaining": None, "core_limit": None}
    return {
        "status": "ok",
        "config": public_cfg.model_dump(),
        "github_rate_limit": rate_limit,
    }


@router.get("/settings", response_model=PublicRuntimeConfig)
async def get_settings() -> PublicRuntimeConfig:
    return await db.get_public_runtime_config()


@router.put("/settings", response_model=PublicRuntimeConfig)
async def update_settings(body: UpdateSettingsRequest) -> PublicRuntimeConfig:
    return await db.update_runtime_config(
        github_token=body.github_token,
        llm_api_base=body.llm_api_base,
        llm_api_key=body.llm_api_key,
        llm_model=body.llm_model,
    )


@router.post("/discover/stream")
async def discover_repositories_stream(body: SearchRequest) -> StreamingResponse:
    async def event_generator() -> AsyncGenerator[str, None]:
        try:
            cfg = await db.get_runtime_config()
            mode = "llm" if (cfg.llm_api_key.strip() and cfg.llm_api_base.strip()) else "heuristic"
            crawler = GitHubCrawler(token=cfg.github_token)

            yield _sse_event(
                "stage",
                {
                    "step": "planning",
                    "message": "正在拆解你的需求，生成精准 GitHub 检索策略...",
                    "analysis_mode": mode,
                },
            )

            planned_queries = await plan_github_queries(
                body.requirement,
                cfg,
                language=body.language,
            )
            yield _sse_event(
                "queries",
                {
                    "queries": planned_queries,
                    "message": f"已生成 {len(planned_queries)} 组检索词，正在检索 GitHub 候选项目...",
                },
            )

            candidates = await crawler.search_repositories(
                planned_queries,
                language=body.language,
                min_stars=body.min_stars,
                limit=body.limit,
                sort_by=body.sort_by,
                include_archived=body.include_archived,
            )

            if not candidates:
                yield _sse_event(
                    "done",
                    {
                        "session_id": "",
                        "planned_queries": planned_queries,
                        "total": 0,
                        "message": "未检索到满足条件的仓库，建议调低最低 Star 数或简化需求描述重试。",
                    },
                )
                return

            yield _sse_event(
                "stage",
                {
                    "step": "crawling",
                    "total": len(candidates),
                    "message": f"召回 {len(candidates)} 个候选开源项目，正在并发爬取 README、目录树、依赖与健康度指标...",
                },
            )

            semaphore = asyncio.Semaphore(3)
            analyzed_results: list[AnalyzedRepo] = []

            async def _process_one(idx: int, raw_item: dict) -> AnalyzedRepo:
                full_name = raw_item["full_name"]
                async with semaphore:
                    cached = await db.get_cached_repo(full_name) if body.use_cache else None
                    if cached and cached[0].crawled_at:
                        repo_meta, health_report = cached[0], cached[1]
                    else:
                        repo_meta = await crawler.fetch_repository_details(full_name, base_item=raw_item)
                        health_report = evaluate_health(repo_meta)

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
                    return saved

            tasks = [asyncio.create_task(_process_one(i, item)) for i, item in enumerate(candidates)]
            completed = 0
            for coro in asyncio.as_completed(tasks):
                try:
                    result = await coro
                    completed += 1
                    analyzed_results.append(result)
                    yield _sse_event(
                        "repo_result",
                        {
                            "completed": completed,
                            "total": len(candidates),
                            "item": result.model_dump(),
                        },
                    )
                except GitHubRateLimitError as exc:
                    for pending in tasks:
                        pending.cancel()
                    yield _sse_event("error", {"message": str(exc)})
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
        except Exception as exc:
            yield _sse_event("error", {"message": f"检索分析过程中出现异常：{exc}"})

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
async def analyze_direct_repos(body: DirectAnalyzeRequest) -> list[AnalyzedRepo]:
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
    crawler = GitHubCrawler(token=cfg.github_token)
    results: list[AnalyzedRepo] = []

    for full_name in normalized:
        try:
            cached = None if body.force_refresh else await db.get_cached_repo(full_name)
            if cached:
                repo_meta, health_report = cached[0], cached[1]
            else:
                repo_meta = await crawler.fetch_repository_details(full_name)
                health_report = evaluate_health(repo_meta)

            analysis = await analyze_repository(repo_meta, health_report, body.requirement, cfg)
            saved = await db.upsert_repository(
                repo_meta,
                health_report,
                analysis=analysis,
                requirement=body.requirement,
            )
            if saved:
                results.append(saved)
        except GitHubRateLimitError as exc:
            raise HTTPException(status_code=429, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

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


@router.get("/repos", response_model=list[AnalyzedRepo])
async def list_repos(
    bookmarked_only: bool = False,
    q: str = "",
    language: str = "",
    limit: int = Query(default=100, ge=1, le=200),
) -> list[AnalyzedRepo]:
    return await db.list_repositories(
        bookmarked_only=bookmarked_only,
        query=q,
        language=language,
        limit=limit,
    )


@router.get("/repos/{owner}/{repo}", response_model=AnalyzedRepo)
async def get_repo(owner: str, repo: str) -> AnalyzedRepo:
    full_name = f"{owner}/{repo}"
    cached = await db.get_cached_repo(full_name)
    if not cached or not cached[2]:
        raise HTTPException(status_code=404, detail="项目尚未在本地分析库中")
    meta, health, analysis, bookmarked, req = cached
    return AnalyzedRepo(
        repo=meta,
        health=health,
        analysis=analysis,
        requirement=req,
        analyzed_at=meta.crawled_at or utc_now_iso(),
        bookmarked=bookmarked,
    )


@router.get("/repos/{owner}/{repo}/markdown")
async def export_repo_markdown(owner: str, repo: str) -> PlainTextResponse:
    item = await get_repo(owner, repo)
    md = render_repo_markdown(item)
    safe_name = f"{owner}_{repo}_report.md"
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


@router.delete("/repos/{owner}/{repo}")
async def delete_repo(owner: str, repo: str) -> dict:
    ok = await db.delete_repository(f"{owner}/{repo}")
    if not ok:
        raise HTTPException(status_code=404, detail="项目不存在")
    return {"ok": True}


@router.post("/compare", response_model=ComparisonReport)
async def compare_repos(body: CompareRequest) -> ComparisonReport:
    cfg = await db.get_runtime_config()
    crawler = GitHubCrawler(token=cfg.github_token)
    analyzed_list: list[AnalyzedRepo] = []

    for raw_name in body.repo_full_names:
        full_name = parse_repo_identifier(raw_name) or raw_name.strip()
        cached = await db.get_cached_repo(full_name)
        if cached and cached[2]:
            meta, health, analysis, bookmarked, req = cached
            analyzed_list.append(
                AnalyzedRepo(
                    repo=meta,
                    health=health,
                    analysis=analysis,
                    requirement=req,
                    analyzed_at=meta.crawled_at or utc_now_iso(),
                    bookmarked=bookmarked,
                )
            )
        else:
            meta = await crawler.fetch_repository_details(full_name)
            health = evaluate_health(meta)
            analysis = await analyze_repository(meta, health, body.requirement or "多项目横向对比分析", cfg)
            saved = await db.upsert_repository(meta, health, analysis=analysis, requirement=body.requirement)
            if saved:
                analyzed_list.append(saved)

    if len(analyzed_list) < 2:
        raise HTTPException(status_code=400, detail="至少需要 2 个有效项目才能进行横向对比")

    report = await generate_comparison(analyzed_list, body.requirement, cfg)
    await db.save_comparison(report)
    return report


@router.get("/comparisons", response_model=list[ComparisonReport])
async def list_comparisons(limit: int = Query(default=15, ge=1, le=50)) -> list[ComparisonReport]:
    return await db.list_comparisons(limit=limit)


@router.post("/compare/markdown")
async def export_comparison_markdown(report: ComparisonReport) -> PlainTextResponse:
    md = render_comparison_markdown(report)
    return PlainTextResponse(
        content=md,
        media_type="text/markdown; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="comparison_{report.id}.md"'},
    )
