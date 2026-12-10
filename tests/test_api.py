import pytest
from httpx import ASGITransport, AsyncClient

from app.database import db
from app.main import create_app
from app.models import RepoMetadata
from app.services.analyzer import analyze_repo_heuristic
from app.services.health_evaluator import evaluate_health


@pytest.mark.asyncio
async def test_settings_and_library_crud_and_compare(tmp_path):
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

        # Clear LLM key so compare runs deterministically in heuristic mode
        resp = await client.put("/api/settings", json={"llm_api_key": ""})
        assert resp.json()["analysis_mode"] == "heuristic"

        # 2. Seed two repos in DB and test library + bookmark + markdown + compare
        for full_name, stars in [("demo/alpha", 3200), ("demo/beta", 1500)]:
            meta = RepoMetadata(
                full_name=full_name,
                name=full_name.split("/")[1],
                owner="demo",
                html_url=f"https://github.com/{full_name}",
                description="Enterprise crawler and analyzer",
                language="Python",
                stars=stars,
                forks=stars // 5,
                license_spdx="MIT",
                pushed_at="2026-12-05T00:00:00Z",
                created_at="2025-01-01T00:00:00Z",
                tree_paths=["app/", "app/services/", "tests/", "Dockerfile"],
                readme_excerpt="# Demo\n\n## Features\n- Async GitHub crawler\n- Architecture analyzer",
            )
            health = evaluate_health(meta)
            analysis = analyze_repo_heuristic(meta, health, "爬取分析 GitHub 开源项目")
            await db.upsert_repository(meta, health, analysis=analysis, requirement="爬取分析 GitHub 开源项目")

        list_resp = await client.get("/api/repos")
        assert list_resp.status_code == 200
        assert len(list_resp.json()) == 2

        bm_resp = await client.patch("/api/repos/demo/alpha/bookmark", json={"bookmarked": True})
        assert bm_resp.status_code == 200
        assert bm_resp.json()["bookmarked"] is True

        bm_only = await client.get("/api/repos", params={"bookmarked_only": "true"})
        assert len(bm_only.json()) == 1
        assert bm_only.json()[0]["repo"]["full_name"] == "demo/alpha"

        md_resp = await client.get("/api/repos/demo/alpha/markdown")
        assert md_resp.status_code == 200
        assert "# demo/alpha" in md_resp.text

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
