from __future__ import annotations

import json
import pytest
from httpx import ASGITransport, AsyncClient

from app.database import db
from app.main import create_app
from app.models import RepoMetadata
from app.services.analyzer import (
    analyze_repo_heuristic,
    sanitize_mermaid_diagram,
)
from app.services.code_graph import (
    build_code_graph_from_files,
    compute_extraction_slice,
    select_core_source_files,
)
from app.services.external_metrics import (
    parse_opendigger_payloads,
    parse_scorecard_payload,
)
from app.services.github_crawler import GitHubCrawler
from app.services.health_evaluator import evaluate_health


def test_external_metrics_parsing_and_health_enrichment():
    sc = parse_scorecard_payload(
        "ossf/scorecard",
        {
            "score": 8.6,
            "date": "2026-12-08T04:01:53Z",
            "checks": [
                {"name": "Maintained", "score": 10, "reason": "30 commits"},
                {"name": "Vulnerabilities", "score": 10, "reason": "no vulns"},
                {"name": "IgnoredCheck", "score": -1, "reason": "n/a"},
            ],
        },
    )
    assert sc is not None
    assert sc.score == 8.6
    assert sc.date == "2026-12-08"
    assert len(sc.checks) == 2
    assert all(c.score >= 0 for c in sc.checks)

    od = parse_opendigger_payloads(
        {"2025": 900.0, "2026-06": 40.5, "2026-07": 45.2, "2026-08": 52.8, "2026-Q1": 100},
        {"2025": 20, "2026-06": 6, "2026-07": 8, "2026-08": 11},
    )
    assert od is not None
    assert od.openrank == 52.8
    assert od.bus_factor == 11
    assert od.latest_month == "2026-08"
    assert len(od.openrank_trend) == 3

    from app.models import ExternalHealthMetrics

    meta = RepoMetadata(
        full_name="acme/secure-service",
        name="secure-service",
        owner="acme",
        html_url="https://github.com/acme/secure-service",
        description="Production API service",
        language="Python",
        stars=600,
        forks=80,
        license_spdx="MIT",
        pushed_at="2026-12-05T00:00:00Z",
        created_at="2025-01-01T00:00:00Z",
        tree_paths=["app/", "app/main.py", "tests/", ".github/workflows/ci.yml"],
        readme_excerpt="# Secure Service\n" + "docs " * 120,
    )
    base_health = evaluate_health(meta)
    enriched = evaluate_health(meta, external=ExternalHealthMetrics(scorecard=sc, opendigger=od))
    assert enriched.external is not None
    assert enriched.total_score >= base_health.total_score
    assert any("OpenSSF Scorecard" in s for s in enriched.signals)
    assert any("Bus Factor=11" in s for s in enriched.signals)

    # Low scorecard + bus_factor=1 should emit warnings
    weak_sc = parse_scorecard_payload(
        "acme/risky",
        {
            "score": 3.1,
            "date": "2026-12-01",
            "checks": [{"name": "Vulnerabilities", "score": 0, "reason": "CVE detected"}],
        },
    )
    weak_od = parse_opendigger_payloads({"2026-10": 1.2}, {"2026-10": 1})
    risky_health = evaluate_health(meta, external=ExternalHealthMetrics(scorecard=weak_sc, opendigger=weak_od))
    assert any("OpenSSF" in w for w in risky_health.warnings)
    assert any("Bus Factor=1" in w for w in risky_health.warnings)


def test_mermaid_generation_and_sanitization():
    meta = RepoMetadata(
        full_name="acme/workbench",
        name="workbench",
        owner="acme",
        html_url="https://github.com/acme/workbench",
        description="Fullstack workflow app",
        language="Python",
        stars=1200,
        license_spdx="MIT",
        tree_paths=[
            "web/",
            "app/",
            "app/main.py",
            "app/api/",
            "app/services/",
            "app/database.py",
            "tests/",
            "Dockerfile",
        ],
    )
    health = evaluate_health(meta)
    analysis = analyze_repo_heuristic(meta, health, "工作流全栈架构")
    arch = analysis.architecture
    assert arch.mermaid_diagram.startswith("flowchart LR")
    assert len(arch.diagram_node_paths) >= 3
    assert all(p in meta.tree_paths for p in arch.diagram_node_paths.values())

    # Sanitizer strips click/javascript directives and validates real paths
    unsafe_raw = (
        "```mermaid\n"
        "flowchart LR\n"
        '  N_API["API Layer"] --> N_SVC["Services"]\n'
        '  click N_API "javascript:alert(1)"\n'
        "```"
    )
    cleaned, paths = sanitize_mermaid_diagram(
        unsafe_raw,
        {"N_API": "app/api", "N_SVC": "app/services/", "N_FAKE": "does/not/exist.py"},
        meta.tree_paths,
        arch.mermaid_diagram,
        arch.diagram_node_paths,
    )
    assert "javascript:" not in cleaned.lower()
    assert "click " not in cleaned.lower()
    assert paths == {"N_API": "app/api/", "N_SVC": "app/services/"}


def test_tree_sitter_code_graph_and_extraction_slice():
    files = {
        "app/main.py": "from app.api.routes import router\nfrom app.database import Database\n\ndef create_app():\n    return router\n",
        "app/api/routes.py": "from app.services.engine import Engine\n\ndef handle_request():\n    return Engine().run()\n",
        "app/services/engine.py": "from app.database import Database\n\nclass Engine:\n    def run(self):\n        return Database()\n",
        "app/database.py": "class Database:\n    def query(self):\n        return []\n",
        "web/js/app.ts": "import { helper } from './helper';\nexport function initApp() { return helper(); }\n",
        "web/js/helper.ts": "export interface Config { id: string; }\nexport function helper(): Config { return { id: '1' }; }\n",
    }
    tree_paths = list(files.keys()) + ["node_modules/pkg/index.js", "tests/test_engine.py"]

    selected = select_core_source_files(tree_paths, max_files=10)
    assert "node_modules/pkg/index.js" not in selected
    assert selected.index("app/main.py") < selected.index("tests/test_engine.py")

    graph = build_code_graph_from_files("acme/demo", files, tree_paths)
    assert graph.file_count == 6
    assert graph.symbol_count >= 7
    assert graph.edge_count >= 5
    edge_pairs = {(e.source, e.target) for e in graph.edges}
    assert ("app/api/routes.py", "app/services/engine.py") in edge_pairs
    assert ("app/services/engine.py", "app/database.py") in edge_pairs
    assert ("web/js/app.ts", "web/js/helper.ts") in edge_pairs
    assert "flowchart LR" in graph.mermaid_dependency

    sl = compute_extraction_slice(graph, "app/services/engine.py", max_depth=2)
    assert "app/database.py" in sl.dependencies
    assert "app/api/routes.py" in sl.dependents
    assert "app/services/engine.py" in sl.recommended_bundle
    assert "app/database.py" in sl.recommended_bundle


@pytest.mark.asyncio
async def test_code_graph_api_and_mcp_http_server(tmp_path, monkeypatch):
    db._db_path = tmp_path / "test_mcp_graph.db"
    await db.init()

    sample_sources = {
        "app/main.py": "from app.services.core import CoreEngine\n\ndef start():\n    return CoreEngine()\n",
        "app/services/core.py": "from app.models import Item\n\nclass CoreEngine:\n    def build(self):\n        return Item()\n",
        "app/models.py": "class Item:\n    pass\n",
    }

    meta = RepoMetadata(
        full_name="acme/graph-demo",
        name="graph-demo",
        owner="acme",
        html_url="https://github.com/acme/graph-demo",
        description="Modular Python workflow engine",
        language="Python",
        stars=2400,
        forks=310,
        license_spdx="MIT",
        pushed_at="2026-12-08T00:00:00Z",
        created_at="2025-02-01T00:00:00Z",
        tree_paths=["app/", "app/main.py", "app/services/", "app/services/core.py", "app/models.py", "tests/"],
        readme_excerpt="# Graph Demo\n\n## Features\n- Modular core engine\n",
    )
    health = evaluate_health(meta)
    analysis = analyze_repo_heuristic(meta, health, "工作流核心引擎")
    await db.upsert_repository(meta, health, analysis=analysis, requirement="工作流核心引擎")

    async def fake_fetch_file(self, full_name, branch, file_path, *, max_chars=18000):
        if file_path not in sample_sources:
            raise FileNotFoundError(file_path)
        return sample_sources[file_path][:max_chars], False, "raw"

    monkeypatch.setattr(GitHubCrawler, "fetch_file_content", fake_fetch_file)

    app = create_app()
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        # 1. Graph initially absent, then built and persisted to SQLite
        g0 = await client.get("/api/repos/acme/graph-demo/graph")
        assert g0.status_code == 200
        assert g0.json()["exists"] is False

        g1 = await client.post("/api/repos/acme/graph-demo/graph", json={"force_refresh": False})
        assert g1.status_code == 200
        gdata = g1.json()
        assert gdata["file_count"] == 3
        assert gdata["edge_count"] == 2
        assert any(n["file_path"] == "app/services/core.py" for n in gdata["nodes"])

        # Persisted lookup returns exists=True
        g2 = await client.get("/api/repos/acme/graph-demo/graph")
        assert g2.json()["exists"] is True

        # Slice endpoint computes transitive dependencies
        sl_resp = await client.get("/api/repos/acme/graph-demo/graph/slice", params={"path": "app/services/core.py"})
        assert sl_resp.status_code == 200
        sl = sl_resp.json()
        assert "app/models.py" in sl["dependencies"]
        assert "app/main.py" in sl["dependents"]

        # Q&A endpoint leverages code graph symbols/dependencies in heuristic mode
        ask_resp = await client.post(
            "/api/repos/acme/graph-demo/ask",
            json={"question": "CoreEngine 依赖了什么模块？", "file_paths": []},
        )
        assert ask_resp.status_code == 200
        assert "CoreEngine" in ask_resp.json()["answer"]

        # 2. MCP Server GET discovery & JSON-RPC 2.0 lifecycle
        mcp_info = await client.get("/mcp")
        assert mcp_info.status_code == 200
        assert "search_library" in mcp_info.json()["tools"]

        init_resp = await client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2025-03-26", "clientInfo": {"name": "pytest"}},
            },
        )
        assert init_resp.status_code == 200
        assert init_resp.json()["result"]["serverInfo"]["name"] == "reposcout-mcp"

        tools_resp = await client.post("/mcp", json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        assert tools_resp.status_code == 200
        tool_names = [t["name"] for t in tools_resp.json()["result"]["tools"]]
        assert {"search_library", "get_repo_report", "get_repo_architecture", "get_repo_file", "analyze_github_repo", "compare_repos"} <= set(tool_names)

        # Call search_library via MCP
        search_call = await client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "search_library", "arguments": {"query": "workflow"}},
            },
        )
        assert search_call.status_code == 200
        search_payload = json.loads(search_call.json()["result"]["content"][0]["text"])
        assert search_payload["count"] == 1
        assert search_payload["items"][0]["full_name"] == "acme/graph-demo"

        # Call get_repo_architecture with slice_path via MCP
        arch_call = await client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {
                    "name": "get_repo_architecture",
                    "arguments": {"repo": "acme/graph-demo", "slice_path": "app/services/core.py"},
                },
            },
        )
        assert arch_call.status_code == 200
        arch_payload = json.loads(arch_call.json()["result"]["content"][0]["text"])
        assert arch_payload["has_code_graph"] is True
        assert "app/models.py" in arch_payload["extraction_slice"]["dependencies"]
        assert "flowchart LR" in arch_payload["architecture"]["mermaid_diagram"]

        # Resources list & read
        res_list = await client.post("/mcp", json={"jsonrpc": "2.0", "id": 5, "method": "resources/list"})
        uris = [r["uri"] for r in res_list.json()["result"]["resources"]]
        assert "reposcout://repo/acme/graph-demo" in uris

        res_read = await client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 6,
                "method": "resources/read",
                "params": {"uri": "reposcout://repo/acme/graph-demo"},
            },
        )
        md_text = res_read.json()["result"]["contents"][0]["text"]
        assert "# acme/graph-demo" in md_text
        assert "```mermaid" in md_text
