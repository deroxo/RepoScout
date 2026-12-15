from __future__ import annotations

import asyncio
import json
import re
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import AsyncIterator

import aiosqlite

from app.config import settings
from app.models import (
    AnalysisHistoryItem,
    AnalyzedRepo,
    CodeGraphSummary,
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


def is_cache_fresh(crawled_at: str, ttl_hours: int) -> bool:
    if not crawled_at or ttl_hours <= 0:
        return False
    try:
        crawled_dt = datetime.fromisoformat(crawled_at.replace("Z", "+00:00"))
        return datetime.now(timezone.utc) - crawled_dt <= timedelta(hours=ttl_hours)
    except ValueError:
        return False


def _mask_secret(value: str) -> str:
    if not value:
        return ""
    if len(value) <= 8:
        return "*" * len(value)
    return f"{value[:4]}...{value[-4:]}"


def _build_fts_query(raw: str) -> str:
    tokens = re.findall(r"[A-Za-z0-9_+#.-]+|[\u4e00-\u9fff]+", raw.strip())
    if not tokens:
        return ""
    parts = []
    for tok in tokens[:8]:
        safe = tok.replace('"', "")
        if safe:
            parts.append(f'"{safe}"*')
    return " AND ".join(parts)


class Database:
    def __init__(self, db_path: Path | None = None) -> None:
        self._db_path = db_path or settings.db_file
        self._fts_enabled = False
        self._write_lock: asyncio.Lock | None = None
        self._lock_loop: asyncio.AbstractEventLoop | None = None

    @property
    def db_path(self) -> Path:
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        return self._db_path

    def _get_write_lock(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        if self._write_lock is None or self._lock_loop is not loop:
            self._write_lock = asyncio.Lock()
            self._lock_loop = loop
        return self._write_lock

    @asynccontextmanager
    async def _connect(self) -> AsyncIterator[aiosqlite.Connection]:
        async with aiosqlite.connect(self.db_path, timeout=15.0) as conn:
            await conn.execute("PRAGMA busy_timeout=5000")
            await conn.execute("PRAGMA foreign_keys=ON")
            yield conn

    async def init(self) -> None:
        async with self._get_write_lock():
            async with self._connect() as db:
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
                        user_tags_json TEXT DEFAULT '[]',
                        crawled_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS repo_analyses_history (
                        id TEXT PRIMARY KEY,
                        full_name TEXT NOT NULL,
                        requirement TEXT NOT NULL,
                        analysis_json TEXT NOT NULL,
                        created_at TEXT NOT NULL
                    );
                    CREATE INDEX IF NOT EXISTS idx_repo_history_name
                        ON repo_analyses_history (LOWER(full_name), created_at DESC);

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

                    CREATE TABLE IF NOT EXISTS repo_code_graphs (
                        full_name TEXT PRIMARY KEY,
                        graph_json TEXT NOT NULL,
                        parser_engine TEXT NOT NULL,
                        file_count INTEGER DEFAULT 0,
                        edge_count INTEGER DEFAULT 0,
                        built_at TEXT NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS repo_code_nodes (
                        repo_full_name TEXT NOT NULL,
                        file_path TEXT NOT NULL,
                        language TEXT NOT NULL,
                        community TEXT NOT NULL,
                        symbols_json TEXT NOT NULL,
                        imports_json TEXT NOT NULL,
                        lines INTEGER DEFAULT 0,
                        PRIMARY KEY (repo_full_name, file_path)
                    );
                    CREATE INDEX IF NOT EXISTS idx_code_nodes_repo
                        ON repo_code_nodes (LOWER(repo_full_name));

                    CREATE TABLE IF NOT EXISTS repo_code_edges (
                        repo_full_name TEXT NOT NULL,
                        source_path TEXT NOT NULL,
                        target_path TEXT NOT NULL,
                        import_raw TEXT NOT NULL,
                        kind TEXT DEFAULT 'import',
                        PRIMARY KEY (repo_full_name, source_path, target_path)
                    );
                    CREATE INDEX IF NOT EXISTS idx_code_edges_repo
                        ON repo_code_edges (LOWER(repo_full_name));
                    """
                )

                # Safe schema migration for existing DBs missing user_tags_json
                async with db.execute("PRAGMA table_info(repositories)") as cur:
                    cols = {row[1] async for row in cur}
                if "user_tags_json" not in cols:
                    await db.execute("ALTER TABLE repositories ADD COLUMN user_tags_json TEXT DEFAULT '[]'")

                # Optional SQLite FTS5 index for fast multi-term search
                try:
                    await db.execute(
                        """
                        CREATE VIRTUAL TABLE IF NOT EXISTS repositories_fts USING fts5(
                            full_name UNINDEXED,
                            searchable_text,
                            tokenize='unicode61'
                        )
                        """
                    )
                    self._fts_enabled = True
                except Exception:
                    self._fts_enabled = False

                await db.commit()

        if self._fts_enabled:
            await self._backfill_fts_if_needed()

    async def _backfill_fts_if_needed(self) -> None:
        async with self._get_write_lock():
            async with self._connect() as db:
                db.row_factory = aiosqlite.Row
                async with db.execute(
                    "SELECT COUNT(*) FROM repositories WHERE latest_analysis_json IS NOT NULL"
                ) as c1:
                    repo_cnt = (await c1.fetchone())[0]
                async with db.execute("SELECT COUNT(*) FROM repositories_fts") as c2:
                    fts_cnt = (await c2.fetchone())[0]
                if repo_cnt > 0 and fts_cnt < repo_cnt:
                    await db.execute("DELETE FROM repositories_fts")
                    async with db.execute(
                        """
                        SELECT full_name, metadata_json, latest_analysis_json,
                               latest_requirement, user_note, user_tags_json
                        FROM repositories WHERE latest_analysis_json IS NOT NULL
                        """
                    ) as cur:
                        async for row in cur:
                            repo = RepoMetadata.model_validate_json(row["metadata_json"])
                            analysis = RepoAnalysis.model_validate_json(row["latest_analysis_json"])
                            tags = json.loads(row["user_tags_json"] or "[]")
                            blob = self._compose_fts_blob(
                                repo, analysis, row["latest_requirement"] or "", row["user_note"] or "", tags
                            )
                            await db.execute(
                                "INSERT INTO repositories_fts (full_name, searchable_text) VALUES (?, ?)",
                                (row["full_name"], blob),
                            )
                    await db.commit()

    @staticmethod
    def _compose_fts_blob(
        repo: RepoMetadata,
        analysis: RepoAnalysis | None,
        requirement: str,
        user_note: str,
        user_tags: list[str],
    ) -> str:
        parts = [
            repo.full_name,
            repo.description,
            repo.language,
            " ".join(repo.topics),
            requirement,
            user_note,
            " ".join(user_tags),
        ]
        if analysis:
            parts.extend(
                [
                    analysis.one_liner,
                    analysis.match_summary,
                    analysis.reference_type,
                    analysis.architecture.pattern,
                    " ".join(analysis.architecture.tech_stack),
                    " ".join(analysis.core_features),
                    " ".join(f"{m.name} {m.business_scenario}" for m in analysis.reusable_modules),
                ]
            )
        return " ".join(p for p in parts if p)

    async def _sync_fts_row(
        self,
        db: aiosqlite.Connection,
        full_name: str,
        blob: str,
    ) -> None:
        if not self._fts_enabled:
            return
        await db.execute("DELETE FROM repositories_fts WHERE LOWER(full_name) = LOWER(?)", (full_name,))
        await db.execute(
            "INSERT INTO repositories_fts (full_name, searchable_text) VALUES (?, ?)",
            (full_name, blob),
        )

    async def get_runtime_config(self) -> RuntimeConfig:
        overrides: dict[str, str] = {}
        async with self._connect() as db:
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
        from app.services.llm_client import is_llm_configured

        cfg = await self.get_runtime_config()
        has_key = bool(cfg.llm_api_key.strip())
        llm_active = is_llm_configured(cfg)
        return PublicRuntimeConfig(
            has_github_token=bool(cfg.github_token.strip()),
            github_token_preview=_mask_secret(cfg.github_token.strip()),
            llm_api_base=cfg.llm_api_base.strip(),
            has_llm_api_key=has_key,
            llm_api_key_preview=_mask_secret(cfg.llm_api_key.strip()),
            llm_model=cfg.llm_model.strip(),
            analysis_mode="llm" if llm_active else "heuristic",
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
            async with self._get_write_lock():
                async with self._connect() as db:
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
        async with self._get_write_lock():
            async with self._connect() as db:
                db.row_factory = aiosqlite.Row
                async with db.execute(
                    """
                    SELECT full_name, bookmarked, latest_analysis_json, latest_requirement, user_note, user_tags_json
                    FROM repositories WHERE LOWER(full_name) = LOWER(?)
                    """,
                    (repo.full_name,),
                ) as cur:
                    existing = await cur.fetchone()

                bookmarked = bool(existing["bookmarked"]) if existing else False
                user_note = (existing["user_note"] or "") if existing else ""
                user_tags = json.loads(existing["user_tags_json"] or "[]") if existing else []

                # Remove stale case-variant primary key if casing changed (e.g. Org/Repo vs org/repo)
                if existing and existing["full_name"] != repo.full_name:
                    await db.execute("DELETE FROM repositories WHERE full_name = ?", (existing["full_name"],))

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
                        latest_requirement, bookmarked, user_note, user_tags_json, crawled_at, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(full_name) DO UPDATE SET
                        metadata_json=excluded.metadata_json,
                        health_json=excluded.health_json,
                        latest_analysis_json=COALESCE(excluded.latest_analysis_json, repositories.latest_analysis_json),
                        latest_requirement=CASE
                            WHEN excluded.latest_requirement != '' THEN excluded.latest_requirement
                            ELSE repositories.latest_requirement
                        END,
                        bookmarked=excluded.bookmarked,
                        user_note=excluded.user_note,
                        user_tags_json=excluded.user_tags_json,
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
                        user_note,
                        json.dumps(user_tags, ensure_ascii=False),
                        repo.crawled_at or now,
                        now,
                    ),
                )

                final_analysis = (
                    analysis
                    if analysis is not None
                    else (RepoAnalysis.model_validate_json(analysis_json) if analysis_json else None)
                )

                if analysis is not None:
                    await db.execute(
                        """
                        INSERT INTO repo_analyses_history (id, full_name, requirement, analysis_json, created_at)
                        VALUES (?, ?, ?, ?, ?)
                        """,
                        (uuid.uuid4().hex[:12], repo.full_name, req_val or "综合评估", analysis.model_dump_json(), now),
                    )

                if final_analysis is not None:
                    blob = self._compose_fts_blob(repo, final_analysis, req_val, user_note, user_tags)
                    await self._sync_fts_row(db, repo.full_name, blob)

                await db.commit()

        if final_analysis is None:
            return None
        return AnalyzedRepo(
            repo=repo,
            health=health,
            analysis=final_analysis,
            requirement=req_val,
            analyzed_at=now,
            bookmarked=bookmarked,
            user_note=user_note,
            user_tags=user_tags,
        )

    async def get_cached_repo(
        self, full_name: str
    ) -> tuple[RepoMetadata, HealthReport, RepoAnalysis | None, bool, str, str, list[str]] | None:
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                """
                SELECT metadata_json, health_json, latest_analysis_json, bookmarked,
                       latest_requirement, user_note, user_tags_json
                FROM repositories
                WHERE LOWER(full_name) = LOWER(?)
                """,
                (full_name,),
            ) as cur:
                row = await cur.fetchone()
                if not row:
                    return None
                try:
                    meta = RepoMetadata.model_validate_json(row["metadata_json"])
                    health = HealthReport.model_validate_json(row["health_json"])
                    analysis = (
                        RepoAnalysis.model_validate_json(row["latest_analysis_json"])
                        if row["latest_analysis_json"]
                        else None
                    )
                    tags = json.loads(row["user_tags_json"] or "[]")
                except Exception:
                    return None
                return (
                    meta,
                    health,
                    analysis,
                    bool(row["bookmarked"]),
                    row["latest_requirement"] or "",
                    row["user_note"] or "",
                    tags if isinstance(tags, list) else [],
                )

    async def get_stats(self) -> dict[str, int]:
        async with self._connect() as db:
            async with db.execute(
                "SELECT COUNT(*), COALESCE(SUM(bookmarked), 0) FROM repositories WHERE latest_analysis_json IS NOT NULL"
            ) as c1:
                row1 = await c1.fetchone()
                library_count = int(row1[0] or 0)
                bookmarked_count = int(row1[1] or 0)
            async with db.execute("SELECT COUNT(*) FROM search_sessions") as c2:
                session_count = int((await c2.fetchone())[0] or 0)
            async with db.execute("SELECT COUNT(*) FROM comparisons") as c3:
                comparison_count = int((await c3.fetchone())[0] or 0)
        return {
            "library_count": library_count,
            "bookmarked_count": bookmarked_count,
            "session_count": session_count,
            "comparison_count": comparison_count,
        }

    async def list_repo_history(self, full_name: str, limit: int = 12) -> list[AnalysisHistoryItem]:
        items: list[AnalysisHistoryItem] = []
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                """
                SELECT id, full_name, requirement, analysis_json, created_at
                FROM repo_analyses_history
                WHERE LOWER(full_name) = LOWER(?)
                ORDER BY created_at DESC
                LIMIT ?
                """,
                (full_name, limit),
            ) as cur:
                async for row in cur:
                    try:
                        parsed_analysis = RepoAnalysis.model_validate_json(row["analysis_json"])
                    except Exception:
                        continue
                    items.append(
                        AnalysisHistoryItem(
                            id=row["id"],
                            full_name=row["full_name"],
                            requirement=row["requirement"],
                            analysis=parsed_analysis,
                            created_at=row["created_at"],
                        )
                    )
        return items

    async def list_repositories(
        self,
        *,
        bookmarked_only: bool = False,
        query: str = "",
        language: str = "",
        tag: str = "",
        sort_by: str = "updated",
        limit: int = 100,
    ) -> list[AnalyzedRepo]:
        q_clean = query.strip()
        lang_lower = language.strip().lower()
        tag_lower = tag.strip().lower()

        matched_names: list[str] | None = None
        if q_clean and self._fts_enabled:
            fts_q = _build_fts_query(q_clean)
            if fts_q:
                try:
                    async with self._connect() as db:
                        async with db.execute(
                            """
                            SELECT full_name FROM repositories_fts
                            WHERE repositories_fts MATCH ?
                            ORDER BY bm25(repositories_fts)
                            LIMIT ?
                            """,
                            (fts_q, max(limit * 4, 200)),
                        ) as cur:
                            fts_hits = [row[0] async for row in cur]
                    # SQLite FTS5 unicode61 does not segment CJK substrings or mid-word tokens;
                    # fall back to token-aware substring matching whenever FTS5 yields 0 hits.
                    matched_names = fts_hits if fts_hits else None
                except Exception:
                    matched_names = None

        sql = """
            SELECT metadata_json, health_json, latest_analysis_json, latest_requirement,
                   bookmarked, user_note, user_tags_json, updated_at
            FROM repositories
            WHERE latest_analysis_json IS NOT NULL
        """
        params: list[object] = []
        if bookmarked_only:
            sql += " AND bookmarked = 1"

        if matched_names is not None:
            placeholders = ",".join("?" for _ in matched_names)
            sql += f" AND full_name IN ({placeholders})"
            params.extend(matched_names)

        # Only push SQL LIMIT down when no post-query Python filtering or custom sorting is required
        can_limit_in_sql = not (lang_lower or tag_lower or (q_clean and matched_names is None) or sort_by != "updated")
        sql += " ORDER BY updated_at DESC"
        if can_limit_in_sql:
            sql += " LIMIT ?"
            params.append(limit)

        results: list[AnalyzedRepo] = []
        q_tokens = [tok for tok in q_clean.lower().split() if tok]

        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(sql, params) as cur:
                async for row in cur:
                    try:
                        repo = RepoMetadata.model_validate_json(row["metadata_json"])
                        if lang_lower and repo.language.lower() != lang_lower:
                            continue
                        user_tags = json.loads(row["user_tags_json"] or "[]")
                        if not isinstance(user_tags, list):
                            user_tags = []
                        if tag_lower and not any(str(t).lower() == tag_lower for t in user_tags):
                            continue

                        health = HealthReport.model_validate_json(row["health_json"])
                        analysis = RepoAnalysis.model_validate_json(row["latest_analysis_json"])
                        user_note = row["user_note"] or ""
                    except Exception:
                        continue

                    if q_tokens and matched_names is None:
                        haystack = self._compose_fts_blob(
                            repo, analysis, row["latest_requirement"] or "", user_note, user_tags
                        ).lower()
                        if not all(tok in haystack for tok in q_tokens):
                            continue

                    results.append(
                        AnalyzedRepo(
                            repo=repo,
                            health=health,
                            analysis=analysis,
                            requirement=row["latest_requirement"] or "",
                            analyzed_at=row["updated_at"],
                            bookmarked=bool(row["bookmarked"]),
                            user_note=user_note,
                            user_tags=user_tags,
                        )
                    )

        if sort_by == "match":
            results.sort(key=lambda r: (r.analysis.match_score, r.health.total_score), reverse=True)
        elif sort_by == "health":
            results.sort(key=lambda r: (r.health.total_score, r.analysis.match_score), reverse=True)
        elif sort_by == "stars":
            results.sort(key=lambda r: r.repo.stars, reverse=True)
        elif matched_names is not None:
            order_map = {name: i for i, name in enumerate(matched_names)}
            results.sort(key=lambda r: order_map.get(r.repo.full_name, 9999))

        return results[:limit]

    async def set_bookmark(self, full_name: str, bookmarked: bool) -> bool:
        async with self._get_write_lock():
            async with self._connect() as db:
                cur = await db.execute(
                    "UPDATE repositories SET bookmarked = ?, updated_at = ? WHERE LOWER(full_name) = LOWER(?)",
                    (1 if bookmarked else 0, utc_now_iso(), full_name),
                )
                await db.commit()
                return cur.rowcount > 0

    async def update_notes_and_tags(
        self,
        full_name: str,
        *,
        user_note: str,
        user_tags: list[str],
    ) -> bool:
        cleaned_tags = [t.strip()[:24] for t in user_tags if t.strip()][:12]
        async with self._get_write_lock():
            async with self._connect() as db:
                db.row_factory = aiosqlite.Row
                cur = await db.execute(
                    """
                    UPDATE repositories
                    SET user_note = ?, user_tags_json = ?, updated_at = ?
                    WHERE LOWER(full_name) = LOWER(?)
                    """,
                    (user_note.strip(), json.dumps(cleaned_tags, ensure_ascii=False), utc_now_iso(), full_name),
                )
                if cur.rowcount == 0:
                    return False

                async with db.execute(
                    "SELECT full_name, metadata_json, latest_analysis_json, latest_requirement FROM repositories WHERE LOWER(full_name) = LOWER(?)",
                    (full_name,),
                ) as c2:
                    row = await c2.fetchone()
                    if row and row["latest_analysis_json"]:
                        repo = RepoMetadata.model_validate_json(row["metadata_json"])
                        analysis = RepoAnalysis.model_validate_json(row["latest_analysis_json"])
                        blob = self._compose_fts_blob(
                            repo, analysis, row["latest_requirement"] or "", user_note.strip(), cleaned_tags
                        )
                        await self._sync_fts_row(db, row["full_name"], blob)
                await db.commit()
                return True

    async def delete_repository(self, full_name: str) -> bool:
        async with self._get_write_lock():
            async with self._connect() as db:
                cur = await db.execute(
                    "DELETE FROM repositories WHERE LOWER(full_name) = LOWER(?)",
                    (full_name,),
                )
                await db.execute(
                    "DELETE FROM repo_analyses_history WHERE LOWER(full_name) = LOWER(?)",
                    (full_name,),
                )
                await db.execute(
                    "DELETE FROM repo_code_graphs WHERE LOWER(full_name) = LOWER(?)",
                    (full_name,),
                )
                await db.execute(
                    "DELETE FROM repo_code_nodes WHERE LOWER(repo_full_name) = LOWER(?)",
                    (full_name,),
                )
                await db.execute(
                    "DELETE FROM repo_code_edges WHERE LOWER(repo_full_name) = LOWER(?)",
                    (full_name,),
                )
                if self._fts_enabled:
                    await db.execute(
                        "DELETE FROM repositories_fts WHERE LOWER(full_name) = LOWER(?)",
                        (full_name,),
                    )
                await db.commit()
                return cur.rowcount > 0

    async def save_code_graph(self, graph: CodeGraphSummary) -> None:
        async with self._get_write_lock():
            async with self._connect() as db:
                await db.execute(
                    "DELETE FROM repo_code_graphs WHERE LOWER(full_name) = LOWER(?)",
                    (graph.full_name,),
                )
                await db.execute(
                    "DELETE FROM repo_code_nodes WHERE LOWER(repo_full_name) = LOWER(?)",
                    (graph.full_name,),
                )
                await db.execute(
                    "DELETE FROM repo_code_edges WHERE LOWER(repo_full_name) = LOWER(?)",
                    (graph.full_name,),
                )
                await db.execute(
                    """
                    INSERT INTO repo_code_graphs (full_name, graph_json, parser_engine, file_count, edge_count, built_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        graph.full_name,
                        graph.model_dump_json(),
                        graph.parser_engine,
                        graph.file_count,
                        graph.edge_count,
                        graph.built_at or utc_now_iso(),
                    ),
                )
                for node in graph.nodes:
                    await db.execute(
                        """
                        INSERT OR REPLACE INTO repo_code_nodes
                            (repo_full_name, file_path, language, community, symbols_json, imports_json, lines)
                        VALUES (?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            graph.full_name,
                            node.file_path,
                            node.language,
                            node.community,
                            json.dumps([s.model_dump() for s in node.symbols], ensure_ascii=False),
                            json.dumps(node.imports, ensure_ascii=False),
                            node.lines,
                        ),
                    )
                for edge in graph.edges:
                    await db.execute(
                        """
                        INSERT OR REPLACE INTO repo_code_edges
                            (repo_full_name, source_path, target_path, import_raw, kind)
                        VALUES (?, ?, ?, ?, ?)
                        """,
                        (
                            graph.full_name,
                            edge.source,
                            edge.target,
                            edge.import_raw,
                            edge.kind,
                        ),
                    )
                await db.commit()

    async def get_code_graph(self, full_name: str) -> CodeGraphSummary | None:
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT graph_json FROM repo_code_graphs WHERE LOWER(full_name) = LOWER(?)",
                (full_name,),
            ) as cur:
                row = await cur.fetchone()
                if not row:
                    return None
                try:
                    return CodeGraphSummary.model_validate_json(row["graph_json"])
                except Exception:
                    return None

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
        async with self._get_write_lock():
            async with self._connect() as db:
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
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT id, requirement, planned_queries_json, language, min_stars, results_json, created_at FROM search_sessions ORDER BY created_at DESC LIMIT ?",
                (limit,),
            ) as cur:
                async for row in cur:
                    try:
                        results = json.loads(row["results_json"])
                        planned = json.loads(row["planned_queries_json"])
                    except Exception:
                        continue
                    sessions.append(
                        SearchSessionSummary(
                            id=row["id"],
                            requirement=row["requirement"],
                            planned_queries=planned if isinstance(planned, list) else [],
                            language=row["language"],
                            min_stars=row["min_stars"],
                            repo_count=len(results) if isinstance(results, list) else 0,
                            created_at=row["created_at"],
                        )
                    )
        return sessions

    async def get_search_session(self, session_id: str) -> dict | None:
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT * FROM search_sessions WHERE id = ?",
                (session_id,),
            ) as cur:
                row = await cur.fetchone()
                if not row:
                    return None
                try:
                    raw_results = json.loads(row["results_json"])
                    planned_queries = json.loads(row["planned_queries_json"])
                except Exception:
                    return None
                results: list[AnalyzedRepo] = []
                for item in raw_results if isinstance(raw_results, list) else []:
                    try:
                        results.append(AnalyzedRepo.model_validate(item))
                    except Exception:
                        continue

                # Single batched query to hydrate latest bookmark/note/tags (avoids N+1 queries)
                if results:
                    lower_names = [it.repo.full_name.lower() for it in results]
                    placeholders = ",".join("?" for _ in lower_names)
                    state_map: dict[str, tuple[bool, str, list[str]]] = {}
                    async with db.execute(
                        f"""
                        SELECT LOWER(full_name) AS lname, bookmarked, user_note, user_tags_json
                        FROM repositories
                        WHERE LOWER(full_name) IN ({placeholders})
                        """,
                        lower_names,
                    ) as c2:
                        async for srow in c2:
                            try:
                                tags = json.loads(srow["user_tags_json"] or "[]")
                            except Exception:
                                tags = []
                            state_map[srow["lname"]] = (
                                bool(srow["bookmarked"]),
                                srow["user_note"] or "",
                                tags if isinstance(tags, list) else [],
                            )
                    for item in results:
                        live = state_map.get(item.repo.full_name.lower())
                        if live:
                            item.bookmarked, item.user_note, item.user_tags = live

                return {
                    "id": row["id"],
                    "requirement": row["requirement"],
                    "planned_queries": planned_queries if isinstance(planned_queries, list) else [],
                    "language": row["language"],
                    "min_stars": row["min_stars"],
                    "results": [r.model_dump() for r in results],
                    "created_at": row["created_at"],
                }

    async def delete_search_session(self, session_id: str) -> bool:
        async with self._get_write_lock():
            async with self._connect() as db:
                cur = await db.execute("DELETE FROM search_sessions WHERE id = ?", (session_id,))
                await db.commit()
                return cur.rowcount > 0

    async def save_comparison(self, report: ComparisonReport) -> None:
        async with self._get_write_lock():
            async with self._connect() as db:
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
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT report_json FROM comparisons ORDER BY created_at DESC LIMIT ?",
                (limit,),
            ) as cur:
                async for row in cur:
                    try:
                        items.append(ComparisonReport.model_validate_json(row["report_json"]))
                    except Exception:
                        continue
        return items

    async def delete_comparison(self, comparison_id: str) -> bool:
        async with self._get_write_lock():
            async with self._connect() as db:
                cur = await db.execute("DELETE FROM comparisons WHERE id = ?", (comparison_id,))
                await db.commit()
                return cur.rowcount > 0


db = Database()
