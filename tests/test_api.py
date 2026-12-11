import pytest
from httpx import ASGITransport, AsyncClient

from app.database import db
from app.main import create_app
from app.models import RepoMetadata
from app.services.analyzer import analyze_repo_heuristic
from app.services.health_evaluator import evaluate_health


@pytest.mark.asyncio
async def test_settings_library_fts_notes_history_qa_and_batch_export(tmp_path):
    db._db_path = tmp_path / "test_reposcout.db"
    await db.init()

    app = create_app()
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        # 1. Settings update and masking
        resp = await client.put(
            "/api/settings",
            json={
                "llm_api_base": "https://api.deepseek.com/v1",
                "llm_api_key": "sk-test-secret-1234567890",
                "llm_model": "deepseek-chat",
            },
        )
        assert resp.status_code == 200
        cfg = resp.json()
        assert cfg["has_llm_api_key"] is True
        assert cfg["analysis_mode"] == "llm"
        assert "1234567890" not in cfg["llm_api_key_preview"]

        # Clear LLM key so heuristic mode runs deterministically
        resp = await client.put("/api/settings", json={"llm_api_key": ""})
        assert resp.json()["analysis_mode"] == "heuristic"

        # 2. Seed two repos and record a second analysis perspective for demo/alpha
        for full_name, stars, desc in [
            ("demo/alpha", 3200, "Enterprise crawler and workflow scheduler"),
            ("demo/beta", 1500, "Multi-tenant RBAC authentication starter"),
        ]:
            meta = RepoMetadata(
                full_name=full_name,
                name=full_name.split("/")[1],
                owner="demo",
                html_url=f"https://github.com/{full_name}",
                description=desc,
                language="Python",
                stars=stars,
                forks=stars // 5,
                license_spdx="MIT",
                pushed_at="2026-12-05T00:00:00Z",
                created_at="2025-01-01T00:00:00Z",
                tree_paths=["app/", "app/services/", "app/auth/rbac.py", "tests/", "Dockerfile"],
                readme_excerpt="# Demo\n\n## Features\n- Async GitHub crawler\n- Architecture analyzer",
            )
            health = evaluate_health(meta)
            analysis = analyze_repo_heuristic(meta, health, "爬取分析 GitHub 开源项目")
            await db.upsert_repository(meta, health, analysis=analysis, requirement="爬取分析 GitHub 开源项目")

        # Add a second perspective to demo/alpha to verify multi-perspective history
        cached_alpha = await db.get_cached_repo("demo/alpha")
        assert cached_alpha is not None
        second_analysis = analyze_repo_heuristic(cached_alpha[0], cached_alpha[1], "工作流定时调度模块参考")
        await db.upsert_repository(
            cached_alpha[0],
            cached_alpha[1],
            analysis=second_analysis,
            requirement="工作流定时调度模块参考",
        )

        hist_resp = await client.get("/api/repos/demo/alpha/history")
        assert hist_resp.status_code == 200
        assert len(hist_resp.json()) == 2

        # 3. Notes, tags, FTS5 search, and tag filtering
        note_resp = await client.patch(
            "/api/repos/demo/alpha/notes",
            json={"user_note": "准备重点抽取它的分布式调度队列", "user_tags": ["核心复用", "待验证"]},
        )
        assert note_resp.status_code == 200

        tag_filter_resp = await client.get("/api/repos", params={"tag": "核心复用"})
        assert tag_filter_resp.status_code == 200
        assert len(tag_filter_resp.json()) == 1
        assert tag_filter_resp.json()[0]["repo"]["full_name"] == "demo/alpha"
        assert "分布式调度队列" in tag_filter_resp.json()[0]["user_note"]

        fts_resp = await client.get("/api/repos", params={"q": "RBAC"})
        assert fts_resp.status_code == 200
        assert len(fts_resp.json()) == 1
        assert fts_resp.json()[0]["repo"]["full_name"] == "demo/beta"

        # 4. Repo Q&A endpoint (heuristic mode)
        ask_resp = await client.post(
            "/api/repos/demo/alpha/ask",
            json={"question": "权限 RBAC 相关代码在哪个目录？", "file_paths": []},
        )
        assert ask_resp.status_code == 200
        ask_data = ask_resp.json()
        assert ask_data["analysis_mode"] == "heuristic"
        assert "app/auth/rbac.py" in ask_data["answer"]

        # 5. Bookmark + single Markdown + batch export (CSV/MD/JSON)
        bm_resp = await client.patch("/api/repos/demo/alpha/bookmark", json={"bookmarked": True})
        assert bm_resp.status_code == 200
        assert bm_resp.json()["bookmarked"] is True

        md_resp = await client.get("/api/repos/demo/alpha/markdown")
        assert md_resp.status_code == 200
        assert "# demo/alpha" in md_resp.text
        assert "分布式调度队列" in md_resp.text

        all_items = (await client.get("/api/repos")).json()
        csv_resp = await client.post(
            "/api/export/batch",
            json={"requirement": "测试汇总导出", "format": "csv", "items": all_items},
        )
        assert csv_resp.status_code == 200
        assert "demo/alpha" in csv_resp.text

        batch_md_resp = await client.post(
            "/api/export/batch",
            json={"requirement": "测试汇总导出", "format": "markdown", "items": all_items},
        )
        assert batch_md_resp.status_code == 200
        assert "# GitHub 开源项目调研汇总报告" in batch_md_resp.text

        # 6. Compare & delete
        cmp_resp = await client.post(
            "/api/compare",
            json={"repo_full_names": ["demo/alpha", "demo/beta"], "requirement": "对比爬虫架构"},
        )
        assert cmp_resp.status_code == 200
        cmp_data = cmp_resp.json()
        assert len(cmp_data["matrix"]) >= 8
        assert cmp_data["repo_full_names"] == ["demo/alpha", "demo/beta"]

        del_resp = await client.delete("/api/repos/demo/beta")
        assert del_resp.status_code == 200
        assert len((await client.get("/api/repos")).json()) == 1

        # 7. Stats endpoint + delete comparison
        stats_resp = await client.get("/api/stats")
        assert stats_resp.status_code == 200
        stats = stats_resp.json()
        assert stats["library_count"] == 1
        assert stats["bookmarked_count"] == 1
        assert stats["comparison_count"] == 1

        del_cmp_resp = await client.delete(f"/api/comparisons/{cmp_data['id']}")
        assert del_cmp_resp.status_code == 200
        assert (await client.get("/api/stats")).json()["comparison_count"] == 0


@pytest.mark.asyncio
async def test_db_case_insensitive_upsert_filter_before_limit_and_sessions(tmp_path):
    import asyncio

    db._db_path = tmp_path / "test_hardening.db"
    await db.init()

    # Seed an older Rust repo + 3 newer Python repos and verify limit=1 with language=Rust still finds it
    def _make(full_name: str, lang: str, stars: int) -> RepoMetadata:
        return RepoMetadata(
            full_name=full_name,
            name=full_name.split("/")[1],
            owner=full_name.split("/")[0],
            html_url=f"https://github.com/{full_name}",
            description=f"{lang} project",
            language=lang,
            stars=stars,
            forks=10,
            license_spdx="MIT",
            pushed_at="2026-12-01T00:00:00Z",
            created_at="2025-01-01T00:00:00Z",
            tree_paths=["src/"],
        )

    rust_meta = _make("acme/Rust-Engine", "Rust", 9000)
    rust_health = evaluate_health(rust_meta)
    rust_analysis = analyze_repo_heuristic(rust_meta, rust_health, "rust engine")
    saved_rust = await db.upsert_repository(rust_meta, rust_health, analysis=rust_analysis, requirement="rust engine")
    assert saved_rust is not None

    # Concurrent upserts should not fail with sqlite database locked
    py_metas = [_make(f"acme/py-{i}", "Python", 100 * (i + 1)) for i in range(4)]

    async def _seed(m: RepoMetadata):
        h = evaluate_health(m)
        a = analyze_repo_heuristic(m, h, "python service")
        return await db.upsert_repository(m, h, analysis=a, requirement="python service")

    await asyncio.gather(*(_seed(m) for m in py_metas))

    # Case-variant upsert should update in place rather than duplicate
    rust_lower = _make("acme/rust-engine", "Rust", 9500)
    await db.upsert_repository(rust_lower, evaluate_health(rust_lower), analysis=rust_analysis, requirement="rust engine")
    all_repos = await db.list_repositories(limit=50)
    assert len(all_repos) == 5

    # Filter-before-LIMIT: even with limit=1, older Rust repo is returned!
    rust_only = await db.list_repositories(language="Rust", limit=1)
    assert len(rust_only) == 1
    assert rust_only[0].repo.full_name == "acme/rust-engine"

    # Sort by stars descending
    by_stars = await db.list_repositories(sort_by="stars", limit=5)
    assert by_stars[0].repo.stars == 9500

    # Session save, hydrate & delete
    sid = await db.save_search_session(
        requirement="test session",
        planned_queries=["rust engine"],
        language="Rust",
        min_stars=100,
        results=[saved_rust],
    )
    await db.set_bookmark("acme/rust-engine", True)

    app = create_app()
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        sess_resp = await client.get(f"/api/sessions/{sid}")
        assert sess_resp.status_code == 200
        assert sess_resp.json()["results"][0]["bookmarked"] is True

        del_sess = await client.delete(f"/api/sessions/{sid}")
        assert del_sess.status_code == 200
        assert (await client.get(f"/api/sessions/{sid}")).status_code == 404


@pytest.mark.asyncio
async def test_analyze_urls_partial_success_and_discover_stream(tmp_path, monkeypatch):
    from urllib.parse import unquote
    import json
    from app.services.github_crawler import GitHubCrawler

    db._db_path = tmp_path / "test_stream.db"
    await db.init()

    async def fake_search(self, queries, **kwargs):
        return [
            {
                "full_name": "acme/good-repo",
                "name": "good-repo",
                "owner": {"login": "acme"},
                "html_url": "https://github.com/acme/good-repo",
                "description": "Fast Python workflow automation engine",
                "language": "Python",
                "stargazers_count": 1200,
                "forks_count": 120,
                "open_issues_count": 8,
                "default_branch": "main",
                "license": {"spdx_id": "MIT", "name": "MIT License"},
                "archived": False,
                "fork": False,
                "created_at": "2024-01-01T00:00:00Z",
                "updated_at": "2026-12-01T00:00:00Z",
                "pushed_at": "2026-12-05T00:00:00Z",
                "topics": ["workflow", "automation"],
            }
        ]

    async def fake_details(self, full_name, *, base_item=None):
        if full_name == "acme/missing-repo":
            raise ValueError(f"未找到 GitHub 仓库：{full_name}")
        return RepoMetadata(
            full_name=full_name,
            name=full_name.split("/")[1],
            owner=full_name.split("/")[0],
            html_url=f"https://github.com/{full_name}",
            description="Fast Python workflow automation engine",
            language="Python",
            languages={"Python": 90000},
            topics=["workflow", "automation"],
            stars=1200,
            forks=120,
            open_issues=8,
            license_spdx="MIT",
            pushed_at="2026-12-05T00:00:00Z",
            created_at="2024-01-01T00:00:00Z",
            tree_paths=["src/", "src/workflow/", "tests/", "pyproject.toml"],
            readme_excerpt="# Good Repo\n\n## Features\n- DAG workflow runner",
        )

    monkeypatch.setattr(GitHubCrawler, "search_repositories", fake_search)
    monkeypatch.setattr(GitHubCrawler, "fetch_repository_details", fake_details)

    app = create_app()
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        # 1. Partial success on /api/analyze-urls
        resp = await client.post(
            "/api/analyze-urls",
            json={"repos": ["acme/good-repo", "acme/missing-repo", "badformat"], "requirement": "工作流引擎"},
        )
        assert resp.status_code == 200
        data = resp.json()
        assert len(data) == 1
        assert data[0]["repo"]["full_name"] == "acme/good-repo"
        skipped_hdr = resp.headers.get("X-RepoScout-Skipped")
        assert skipped_hdr is not None
        skipped_list = json.loads(unquote(skipped_hdr))
        assert len(skipped_list) == 2

        # 2. SSE discover stream produces queries, repo_result, and done events
        sse_resp = await client.post(
            "/api/discover/stream",
            json={"requirement": "可视化工作流编排引擎", "limit": 3, "use_cache": False},
        )
        assert sse_resp.status_code == 200
        body = sse_resp.text
        assert "event: queries" in body
        assert "event: repo_result" in body
        assert "event: done" in body
        assert "acme/good-repo" in body


