from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from pathlib import Path

import aiosqlite

from app.config import settings
from app.models import (
    AnalyzedRepo,
    ComparisonReport,
    HealthReport,
    PublicRuntimeConfig,
    RepoAnalysis,
    RepoMetadata,
    RuntimeConfig,
    SearchSessionSummary,
)


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _mask_secret(value: str) -> str:
    if not value:
        return ""
    if len(value) <= 8:
        return "*" * len(value)
    return f"{value[:4]}...{value[-4:]}"


class Database:
    def __init__(self, db_path: Path | None = None) -> None:
        self._db_path = db_path or settings.db_file

    @property
    def db_path(self) -> Path:
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        return self._db_path

    async def init(self) -> None:
        async with aiosqlite.connect(self.db_path) as db:
            await db.executescript(
                """
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS runtime_settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS repositories (
                    full_name TEXT PRIMARY KEY,
                    metadata_json TEXT NOT NULL,
                    health_json TEXT NOT NULL,
                    latest_analysis_json TEXT,
                    latest_requirement TEXT DEFAULT '',
                    bookmarked INTEGER DEFAULT 0,
                    user_note TEXT DEFAULT '',
                    crawled_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS search_sessions (
                    id TEXT PRIMARY KEY,
                    requirement TEXT NOT NULL,
                    planned_queries_json TEXT NOT NULL,
                    language TEXT,
                    min_stars INTEGER DEFAULT 0,
                    results_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS comparisons (
                    id TEXT PRIMARY KEY,
                    requirement TEXT NOT NULL,
                    repo_full_names_json TEXT NOT NULL,
                    report_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                """
            )
            await db.commit()

    async def get_runtime_config(self) -> RuntimeConfig:
        overrides: dict[str, str] = {}
        async with aiosqlite.connect(self.db_path) as db:
            async with db.execute("SELECT key, value FROM runtime_settings") as cur:
                async for key, value in cur:
                    overrides[key] = value

        return RuntimeConfig(
            github_token=overrides.get("github_token", settings.github_token),
            llm_api_base=overrides.get("llm_api_base", settings.llm_api_base) or "https://api.openai.com/v1",
            llm_api_key=overrides.get("llm_api_key", settings.llm_api_key),
            llm_model=overrides.get("llm_model", settings.llm_model) or "gpt-4o-mini",
        )

    async def get_public_runtime_config(self) -> PublicRuntimeConfig:
        cfg = await self.get_runtime_config()
        has_llm = bool(cfg.llm_api_key.strip() and cfg.llm_api_base.strip())
        return PublicRuntimeConfig(
            has_github_token=bool(cfg.github_token.strip()),
            github_token_preview=_mask_secret(cfg.github_token.strip()),
            llm_api_base=cfg.llm_api_base.strip(),
            has_llm_api_key=has_llm,
            llm_api_key_preview=_mask_secret(cfg.llm_api_key.strip()),
            llm_model=cfg.llm_model.strip(),
            analysis_mode="llm" if has_llm else "heuristic",
        )

    async def update_runtime_config(
        self,
        *,
        github_token: str | None = None,
        llm_api_base: str | None = None,
        llm_api_key: str | None = None,
        llm_model: str | None = None,
    ) -> PublicRuntimeConfig:
        now = utc_now_iso()
        updates: dict[str, str] = {}
        if github_token is not None:
            updates["github_token"] = github_token.strip()
        if llm_api_base is not None:
            updates["llm_api_base"] = llm_api_base.strip()
        if llm_api_key is not None:
            updates["llm_api_key"] = llm_api_key.strip()
        if llm_model is not None:
            updates["llm_model"] = llm_model.strip()

        if updates:
            async with aiosqlite.connect(self.db_path) as db:
                for key, value in updates.items():
                    await db.execute(
                        """
                        INSERT INTO runtime_settings (key, value, updated_at)
                        VALUES (?, ?, ?)
                        ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at
                        """,
                        (key, value, now),
                    )
                await db.commit()
        return await self.get_public_runtime_config()

    async def upsert_repository(
        self,
        repo: RepoMetadata,
        health: HealthReport,
        analysis: RepoAnalysis | None = None,
        requirement: str = "",
    ) -> AnalyzedRepo | None:
        now = utc_now_iso()
        async with aiosqlite.connect(self.db_path) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT bookmarked, latest_analysis_json, latest_requirement FROM repositories WHERE full_name = ?",
                (repo.full_name,),
            ) as cur:
                existing = await cur.fetchone()

            bookmarked = bool(existing["bookmarked"]) if existing else False
            analysis_json = (
                analysis.model_dump_json()
                if analysis is not None
                else (existing["latest_analysis_json"] if existing else None)
            )
            req_val = requirement if requirement else (existing["latest_requirement"] if existing else "")

            await db.execute(
                """
                INSERT INTO repositories (
                    full_name, metadata_json, health_json, latest_analysis_json,
                    latest_requirement, bookmarked, crawled_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(full_name) DO UPDATE SET
                    metadata_json=excluded.metadata_json,
                    health_json=excluded.health_json,
                    latest_analysis_json=COALESCE(excluded.latest_analysis_json, repositories.latest_analysis_json),
                    latest_requirement=CASE
                        WHEN excluded.latest_requirement != '' THEN excluded.latest_requirement
                        ELSE repositories.latest_requirement
                    END,
                    crawled_at=excluded.crawled_at,
                    updated_at=excluded.updated_at
                """,
                (
                    repo.full_name,
                    repo.model_dump_json(),
                    health.model_dump_json(),
                    analysis_json,
                    req_val,
                    1 if bookmarked else 0,
                    repo.crawled_at or now,
                    now,
                ),
            )
            await db.commit()

        if analysis is None and analysis_json:
            analysis = RepoAnalysis.model_validate_json(analysis_json)
        if analysis is None:
            return None
        return AnalyzedRepo(
            repo=repo,
            health=health,
            analysis=analysis,
            requirement=req_val,
            analyzed_at=now,
            bookmarked=bookmarked,
        )

    async def get_cached_repo(self, full_name: str) -> tuple[RepoMetadata, HealthReport, RepoAnalysis | None, bool, str] | None:
        async with aiosqlite.connect(self.db_path) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                """
                SELECT metadata_json, health_json, latest_analysis_json, bookmarked, latest_requirement
                FROM repositories
                WHERE LOWER(full_name) = LOWER(?)
                """,
                (full_name,),
            ) as cur:
                row = await cur.fetchone()
                if not row:
                    return None
                meta = RepoMetadata.model_validate_json(row["metadata_json"])
                health = HealthReport.model_validate_json(row["health_json"])
                analysis = (
                    RepoAnalysis.model_validate_json(row["latest_analysis_json"])
                    if row["latest_analysis_json"]
                    else None
                )
                return meta, health, analysis, bool(row["bookmarked"]), row["latest_requirement"] or ""

    async def list_repositories(
        self,
        *,
        bookmarked_only: bool = False,
        query: str = "",
        language: str = "",
        limit: int = 100,
    ) -> list[AnalyzedRepo]:
        sql = """
            SELECT metadata_json, health_json, latest_analysis_json, latest_requirement, bookmarked, updated_at
            FROM repositories
            WHERE latest_analysis_json IS NOT NULL
        """
        params: list[object] = []
        if bookmarked_only:
            sql += " AND bookmarked = 1"
        sql += " ORDER BY updated_at DESC LIMIT ?"
        params.append(limit)

        results: list[AnalyzedRepo] = []
        q_lower = query.strip().lower()
        lang_lower = language.strip().lower()

        async with aiosqlite.connect(self.db_path) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(sql, params) as cur:
                async for row in cur:
                    repo = RepoMetadata.model_validate_json(row["metadata_json"])
                    health = HealthReport.model_validate_json(row["health_json"])
                    analysis = RepoAnalysis.model_validate_json(row["latest_analysis_json"])

                    if lang_lower and repo.language.lower() != lang_lower:
                        continue
                    if q_lower:
                        haystack = " ".join(
                            [
                                repo.full_name,
                                repo.description,
                                " ".join(repo.topics),
                                analysis.one_liner,
                                analysis.match_summary,
                                " ".join(analysis.core_features),
                                row["latest_requirement"] or "",
                            ]
                        ).lower()
                        if q_lower not in haystack:
                            continue

                    results.append(
                        AnalyzedRepo(
                            repo=repo,
                            health=health,
                            analysis=analysis,
                            requirement=row["latest_requirement"] or "",
                            analyzed_at=row["updated_at"],
                            bookmarked=bool(row["bookmarked"]),
                        )
                    )
        return results

    async def set_bookmark(self, full_name: str, bookmarked: bool) -> bool:
        async with aiosqlite.connect(self.db_path) as db:
            cur = await db.execute(
                "UPDATE repositories SET bookmarked = ?, updated_at = ? WHERE LOWER(full_name) = LOWER(?)",
                (1 if bookmarked else 0, utc_now_iso(), full_name),
            )
            await db.commit()
            return cur.rowcount > 0

    async def delete_repository(self, full_name: str) -> bool:
        async with aiosqlite.connect(self.db_path) as db:
            cur = await db.execute(
                "DELETE FROM repositories WHERE LOWER(full_name) = LOWER(?)",
                (full_name,),
            )
            await db.commit()
            return cur.rowcount > 0

    async def save_search_session(
        self,
        *,
        requirement: str,
        planned_queries: list[str],
        language: str | None,
        min_stars: int,
        results: list[AnalyzedRepo],
    ) -> str:
        session_id = uuid.uuid4().hex[:12]
        now = utc_now_iso()
        payload = [item.model_dump() for item in results]
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute(
                """
                INSERT INTO search_sessions (id, requirement, planned_queries_json, language, min_stars, results_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    session_id,
                    requirement,
                    json.dumps(planned_queries, ensure_ascii=False),
                    language,
                    min_stars,
                    json.dumps(payload, ensure_ascii=False),
                    now,
                ),
            )
            await db.commit()
        return session_id

    async def list_search_sessions(self, limit: int = 20) -> list[SearchSessionSummary]:
        sessions: list[SearchSessionSummary] = []
        async with aiosqlite.connect(self.db_path) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT id, requirement, planned_queries_json, language, min_stars, results_json, created_at FROM search_sessions ORDER BY created_at DESC LIMIT ?",
                (limit,),
            ) as cur:
                async for row in cur:
                    results = json.loads(row["results_json"])
                    sessions.append(
                        SearchSessionSummary(
                            id=row["id"],
                            requirement=row["requirement"],
                            planned_queries=json.loads(row["planned_queries_json"]),
                            language=row["language"],
                            min_stars=row["min_stars"],
                            repo_count=len(results),
                            created_at=row["created_at"],
                        )
                    )
        return sessions

    async def get_search_session(self, session_id: str) -> dict | None:
        async with aiosqlite.connect(self.db_path) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT * FROM search_sessions WHERE id = ?",
                (session_id,),
            ) as cur:
                row = await cur.fetchone()
                if not row:
                    return None
                raw_results = json.loads(row["results_json"])
                results = [AnalyzedRepo.model_validate(item) for item in raw_results]
                # Refresh bookmark flags from repositories table
                for item in results:
                    cached = await self.get_cached_repo(item.repo.full_name)
                    if cached:
                        item.bookmarked = cached[3]
                return {
                    "id": row["id"],
                    "requirement": row["requirement"],
                    "planned_queries": json.loads(row["planned_queries_json"]),
                    "language": row["language"],
                    "min_stars": row["min_stars"],
                    "results": [r.model_dump() for r in results],
                    "created_at": row["created_at"],
                }

    async def save_comparison(self, report: ComparisonReport) -> None:
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute(
                """
                INSERT INTO comparisons (id, requirement, repo_full_names_json, report_json, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    report.id,
                    report.requirement,
                    json.dumps(report.repo_full_names, ensure_ascii=False),
                    report.model_dump_json(),
                    report.created_at,
                ),
            )
            await db.commit()

    async def list_comparisons(self, limit: int = 15) -> list[ComparisonReport]:
        items: list[ComparisonReport] = []
        async with aiosqlite.connect(self.db_path) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT report_json FROM comparisons ORDER BY created_at DESC LIMIT ?",
                (limit,),
            ) as cur:
                async for row in cur:
                    items.append(ComparisonReport.model_validate_json(row["report_json"]))
        return items


db = Database()
