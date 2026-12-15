from __future__ import annotations

import json
from pathlib import Path

import aiosqlite
import httpx
import pytest
from httpx import ASGITransport, AsyncClient

from app.database import db
from app.main import create_app
from app.mcp_server import handle_mcp_message
from app.models import RepoMetadata, RuntimeConfig
from app.services.analyzer import analyze_repo_heuristic
from app.services.code_graph import (
    build_code_graph_from_files,
    compute_extraction_slice,
)
from app.services.health_evaluator import evaluate_health
from app.services.llm_client import (
    chat_completion,
    is_llm_configured,
    is_local_ollama_base,
)


def test_local_ollama_keyless_detection():
    assert is_local_ollama_base("http://localhost:11434/v1") is True
    assert is_local_ollama_base("http://127.0.0.1:11434/v1") is True
    assert is_local_ollama_base("http://host.docker.internal:11434/v1") is True
    assert is_local_ollama_base("https://api.openai.com/v1") is False
    assert is_local_ollama_base("http://evil.example:11434/v1") is False

    ollama_cfg = RuntimeConfig(
        llm_api_base="http://localhost:11434/v1",
        llm_api_key="",
        llm_model="qwen2.5:14b",
    )
    assert is_llm_configured(ollama_cfg) is True

    cloud_cfg = RuntimeConfig(
        llm_api_base="https://api.openai.com/v1",
        llm_api_key="",
        llm_model="gpt-4o-mini",
    )
    assert is_llm_configured(cloud_cfg) is False


@pytest.mark.asyncio
async def test_ollama_keyless_chat_completion_and_public_config(tmp_path, monkeypatch):
    db._db_path = tmp_path / "ollama_cfg.db"
    await db.init()

    await db.update_runtime_config(
        llm_api_base="http://localhost:11434/v1",
        llm_api_key="",
        llm_model="qwen2.5:14b",
    )
    pub = await db.get_public_runtime_config()
    assert pub.has_llm_api_key is False
    assert pub.analysis_mode == "llm"

    captured_headers = {}

    class FakeResp:
        status_code = 200
        text = "ok"

        def raise_for_status(self):
            return None

        def json(self):
            return {"choices": [{"message": {"content": "OK"}}]}

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def post(self, url, headers=None, json=None):
            captured_headers.update(headers or {})
            return FakeResp()

    monkeypatch.setattr(httpx, "AsyncClient", FakeClient)
    cfg = await db.get_runtime_config()
    reply = await chat_completion(cfg, [{"role": "user", "content": "ping"}], retries=0)
    assert reply == "OK"
    assert captured_headers.get("Authorization") == "Bearer ollama"


def test_code_graph_multiline_python_comments_and_escape_imports():
    files = {
        "pkg/service.py": (
            "from pkg.core import (\n"
            "    Alpha,  # core entry\n"
            "    Beta,\n"
            ")\n"
            "from ....escaped import secret\n\n"
            "class Service:\n"
            "    pass\n"
        ),
        "pkg/core.py": "class Alpha:\n    pass\n\nclass Beta:\n    pass\n",
        "web/app.ts": "import { util } from './util';\nimport nope from '../../../outside/file';\nexport const run = () => util();\n",
        "web/util.ts": "export function util() { return 1; }\n",
    }
    graph = build_code_graph_from_files("acme/edge-cases", files, list(files.keys()))
    edge_pairs = {(e.source, e.target) for e in graph.edges}
    assert ("pkg/service.py", "pkg/core.py") in edge_pairs
    assert ("web/app.ts", "web/util.ts") in edge_pairs
    # Must not produce comment pollution in edge raw imports, node imports, or bogus escaped edges
    for e in graph.edges:
        assert "#" not in e.import_raw
        assert e.target in files
    for n in graph.nodes:
        assert all("#" not in imp for imp in n.imports)
    # Clickable Mermaid node path map must resolve to real graph files
    assert graph.mermaid_node_paths
    for node_id, fp in graph.mermaid_node_paths.items():
        assert node_id.startswith("CG_")
        assert node_id in graph.mermaid_dependency
        assert fp in files


def test_code_graph_go_stdlib_does_not_collide_with_local_dirs():
    files = {
        "cmd/server/main.go": (
            'package main\n\n'
            'import (\n'
            '    "fmt"\n'
            '    "net/http"\n'
            '    "github.com/acme/proj/internal/http"\n'
            ')\n\n'
            'func main() { fmt.Println("hi") }\n'
        ),
        "internal/http/server.go": (
            'package http\n\n'
            'import "net/http"\n\n'
            'func Serve() {}\n'
        ),
        "internal/fmt/printer.go": 'package fmt\n\nfunc Print() {}\n',
    }
    graph = build_code_graph_from_files("acme/proj", files, list(files.keys()))
    edge_pairs = {(e.source, e.target) for e in graph.edges}
    # Explicit module import links to internal/http/server.go
    assert ("cmd/server/main.go", "internal/http/server.go") in edge_pairs
    # Stdlib "fmt" must NOT falsely link to internal/fmt/printer.go
    assert ("cmd/server/main.go", "internal/fmt/printer.go") not in edge_pairs
    # Stdlib "net/http" inside internal/http/server.go must NOT self-link
    assert ("internal/http/server.go", "internal/http/server.go") not in edge_pairs


def test_extraction_slice_prioritizes_hubs_over_init_files():
    files = {
        "core/__init__.py": "from .engine import Engine\n",
        "core/engine.py": "from .store import Store\n\nclass Engine:\n    def run(self): return Store()\n    def stop(self): pass\n",
        "core/store.py": "class Store:\n    def get(self): pass\n    def set(self): pass\n",
        "core/helpers.py": "def helper_a(): pass\n",
    }
    graph = build_code_graph_from_files("acme/hub-rank", files, list(files.keys()))
    sl = compute_extraction_slice(graph, "core", max_depth=2)
    assert sl.recommended_bundle
    # Hub files (engine.py / store.py) should appear before __init__.py
    assert sl.recommended_bundle[0] in {"core/engine.py", "core/store.py"}
    if "core/__init__.py" in sl.recommended_bundle:
        assert sl.recommended_bundle.index("core/engine.py") < sl.recommended_bundle.index("core/__init__.py")


@pytest.mark.asyncio
async def test_mcp_origin_protection_malformed_args_and_health_project_root(tmp_path):
    db._db_path = tmp_path / "mcp_sec.db"
    await db.init()

    meta = RepoMetadata(
        full_name="acme/sec-demo",
        name="sec-demo",
        owner="acme",
        html_url="https://github.com/acme/sec-demo",
        description="Security demo",
        language="Python",
        stars=500,
        license_spdx="MIT",
        tree_paths=["app/main.py", "app/core.py"],
        readme_excerpt="# Sec Demo",
    )
    health = evaluate_health(meta)
    analysis = analyze_repo_heuristic(meta, health, "安全测试")
    await db.upsert_repository(meta, health, analysis=analysis, requirement="安全测试")

    graph = build_code_graph_from_files(
        "acme/sec-demo",
        {
            "app/main.py": "from app.core import run\ndef main(): return run()\n",
            "app/core.py": "def run(): return 1\n",
        },
        meta.tree_paths,
    )
    await db.save_code_graph(graph)

    app = create_app()
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        # 1. Cross-site Origin must be rejected (HTTP 403)
        evil_resp = await client.post(
            "/mcp",
            headers={"Origin": "https://evil.example"},
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        )
        assert evil_resp.status_code == 403

        # 2. Localhost Origin is permitted
        local_resp = await client.post(
            "/mcp",
            headers={"Origin": "http://localhost:8000"},
            json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        )
        assert local_resp.status_code == 200

        # 3. Malformed integer parameters do not raise HTTP 500
        bad_limit = await client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "search_library", "arguments": {"query": "sec", "limit": "not-a-number"}},
            },
        )
        assert bad_limit.status_code == 200
        payload = json.loads(bad_limit.json()["result"]["content"][0]["text"])
        assert payload["count"] == 1

        # 4. get_repo_architecture includes clickable mermaid_node_paths
        arch_resp = await client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "get_repo_architecture", "arguments": {"repo": "acme/sec-demo"}},
            },
        )
        assert arch_resp.status_code == 200
        arch_data = json.loads(arch_resp.json()["result"]["content"][0]["text"])
        assert arch_data["code_graph"]["mermaid_node_paths"]

        # 5. /api/health returns valid mcp.project_root
        health_resp = await client.get("/api/health")
        assert health_resp.status_code == 200
        project_root = health_resp.json()["mcp"]["project_root"]
        assert Path(project_root).is_dir()
        assert (Path(project_root) / "app" / "mcp_server.py").is_file()


@pytest.mark.asyncio
async def test_mcp_unexpected_exception_returns_jsonrpc_internal_error(monkeypatch):
    async def boom(*args, **kwargs):
        raise RuntimeError("synthetic failure")

    monkeypatch.setattr("app.mcp_server._call_tool", boom)
    resp = await handle_mcp_message(
        {"jsonrpc": "2.0", "id": 99, "method": "tools/call", "params": {"name": "search_library", "arguments": {}}}
    )
    assert resp is not None
    assert resp["error"]["code"] == -32603
    assert "synthetic failure" in resp["error"]["message"]


@pytest.mark.asyncio
async def test_list_repositories_skips_corrupted_rows(tmp_path):
    db._db_path = tmp_path / "corrupt_row.db"
    await db.init()

    meta = RepoMetadata(
        full_name="acme/healthy-repo",
        name="healthy-repo",
        owner="acme",
        html_url="https://github.com/acme/healthy-repo",
        description="Valid repo",
        language="Python",
        stars=120,
        license_spdx="MIT",
        tree_paths=["app.py"],
    )
    health = evaluate_health(meta)
    analysis = analyze_repo_heuristic(meta, health, "测试")
    await db.upsert_repository(meta, health, analysis=analysis, requirement="测试")

    # Inject a corrupted JSON row directly into SQLite
    async with aiosqlite.connect(db._db_path) as conn:
        await conn.execute(
            """
            INSERT INTO repositories (
                full_name, metadata_json, health_json, latest_analysis_json,
                latest_requirement, bookmarked, user_note, user_tags_json,
                crawled_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "acme/corrupted-repo",
                "{invalid-json",
                "{}",
                "{}",
                "",
                0,
                "",
                "[]",
                "2026-12-10T00:00:00Z",
                "2026-12-10T00:00:00Z",
            ),
        )
        await conn.commit()

    repos = await db.list_repositories()
    assert len(repos) == 1
    assert repos[0].repo.full_name == "acme/healthy-repo"


def test_heuristic_ignores_hidden_and_example_module_paths():
    meta = RepoMetadata(
        full_name="pallets/flask",
        name="flask",
        owner="pallets",
        html_url="https://github.com/pallets/flask",
        description="The Python micro framework for building web applications.",
        language="Python",
        stars=70000,
        license_spdx="BSD-3-Clause",
        tree_paths=[
            ".github/",
            ".github/workflows/",
            "examples/",
            "examples/tutorial/",
            "examples/tutorial/auth/",
            "src/",
            "src/flask/",
            "src/flask/cli.py",
            "docs/",
            "tests/",
        ],
    )
    health = evaluate_health(meta)
    analysis = analyze_repo_heuristic(meta, health, "python web framework")
    hints = [m.path_hint for m in analysis.reusable_modules]
    assert ".github/workflows/" not in hints
    assert "examples/tutorial/auth/" not in hints
    assert all(m.name != "工作流引擎模块" for m in analysis.reusable_modules)


@pytest.mark.asyncio
async def test_library_search_cjk_and_multi_token_substring_fallback(tmp_path):
    db._db_path = tmp_path / "cjk_fts.db"
    await db.init()

    meta = RepoMetadata(
        full_name="acme/flow-engine",
        name="flow-engine",
        owner="acme",
        html_url="https://github.com/acme/flow-engine",
        description="可视化工作流编排引擎",
        language="Python",
        stars=900,
        license_spdx="MIT",
        tree_paths=["app/main.py"],
    )
    health = evaluate_health(meta)
    analysis = analyze_repo_heuristic(meta, health, "工作流编排与节点调度")
    await db.upsert_repository(meta, health, analysis=analysis, requirement="工作流编排与节点调度")

    # Mid-string CJK token ("编排") misses FTS5 unicode61 prefix match, must succeed via fallback
    by_mid_cjk = await db.list_repositories(query="编排")
    assert len(by_mid_cjk) == 1
    assert by_mid_cjk[0].repo.full_name == "acme/flow-engine"

    # Multi-token mixed query across language + mid-string CJK token
    by_mixed = await db.list_repositories(query="python 编排")
    assert len(by_mixed) == 1
    assert by_mixed[0].repo.full_name == "acme/flow-engine"

    # Non-matching token still returns empty
    assert await db.list_repositories(query="编排 kubernetes") == []


@pytest.mark.asyncio
async def test_settings_url_validation_and_compare_deduplication(tmp_path):
    db._db_path = tmp_path / "settings_cmp.db"
    await db.init()

    meta = RepoMetadata(
        full_name="acme/demo-app",
        name="demo-app",
        owner="acme",
        html_url="https://github.com/acme/demo-app",
        description="Demo app",
        language="Python",
        stars=300,
        license_spdx="MIT",
        tree_paths=["app.py"],
    )
    health = evaluate_health(meta)
    analysis = analyze_repo_heuristic(meta, health, "demo")
    await db.upsert_repository(meta, health, analysis=analysis, requirement="demo")

    app = create_app()
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        # Invalid URL scheme rejected immediately on PUT /api/settings
        bad_resp = await client.put("/api/settings", json={"llm_api_base": "file:///etc/passwd"})
        assert bad_resp.status_code == 400

        # Valid URL normalized without trailing slash
        ok_resp = await client.put("/api/settings", json={"llm_api_base": "https://api.openai.com/v1/"})
        assert ok_resp.status_code == 200
        assert ok_resp.json()["llm_api_base"] == "https://api.openai.com/v1"

        # Case-variant duplicate repos rejected by /api/compare
        dup_cmp = await client.post(
            "/api/compare",
            json={"repo_full_names": ["acme/demo-app", "ACME/DEMO-APP"], "requirement": "test"},
        )
        assert dup_cmp.status_code == 400

        # Case-variant duplicate repos rejected by MCP compare_repos
        mcp_dup = await client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 11,
                "method": "tools/call",
                "params": {"name": "compare_repos", "arguments": {"repos": ["acme/demo-app", "ACME/DEMO-APP"]}},
            },
        )
        assert mcp_dup.status_code == 200
        assert mcp_dup.json()["result"]["isError"] is True


@pytest.mark.asyncio
async def test_crawler_rejects_backslash_and_null_byte_paths():
    from app.services.github_crawler import GitHubCrawler

    crawler = GitHubCrawler()
    with pytest.raises(ValueError):
        await crawler.fetch_file_content("acme/demo", "main", r"src\..\secrets.env")
    with pytest.raises(ValueError):
        await crawler.fetch_file_content("acme/demo", "main", "src/app.py\x00.txt")


def test_batch_exports_include_external_scorecard_and_bus_factor():
    from app.models import AnalyzedRepo, ExternalHealthMetrics, OpenDiggerSummary, ScorecardSummary
    from app.services.comparator import render_batch_csv, render_batch_markdown

    meta = RepoMetadata(
        full_name="acme/secure-lib",
        name="secure-lib",
        owner="acme",
        html_url="https://github.com/acme/secure-lib",
        description="Secure library",
        language="Python",
        stars=1500,
        license_spdx="MIT",
        tree_paths=["src/lib.py"],
    )
    ext = ExternalHealthMetrics(
        scorecard=ScorecardSummary(score=8.4, date="2026-12-10"),
        opendigger=OpenDiggerSummary(openrank=42.1, bus_factor=9, latest_month="2026-11"),
    )
    health = evaluate_health(meta, external=ext)
    analysis = analyze_repo_heuristic(meta, health, "security library")
    item = AnalyzedRepo(repo=meta, health=health, analysis=analysis, requirement="security library")

    csv_out = render_batch_csv([item])
    assert "OpenSSF Scorecard" in csv_out
    assert "OpenDigger Bus Factor" in csv_out
    assert "8.4/10" in csv_out
    assert ",9," in csv_out

    md_out = render_batch_markdown("security library", [item])
    assert "Scorecard 8.4/10" in md_out
    assert "Bus Factor 9" in md_out


