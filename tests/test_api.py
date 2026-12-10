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
