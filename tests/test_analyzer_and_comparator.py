import pytest

from app.models import AnalyzedRepo, RepoMetadata, RuntimeConfig
from app.services.analyzer import analyze_repo_heuristic
from app.services.comparator import (
    generate_comparison,
    render_comparison_markdown,
    render_repo_markdown,
)
from app.services.health_evaluator import evaluate_health


def _sample_repo(full_name: str, stars: int, desc: str, lang: str = "Python") -> RepoMetadata:
    return RepoMetadata(
        full_name=full_name,
        name=full_name.split("/")[1],
        owner=full_name.split("/")[0],
        html_url=f"https://github.com/{full_name}",
        description=desc,
        language=lang,
        languages={lang: 85000},
        topics=["workflow", "automation", "rag"],
        stars=stars,
        forks=stars // 10,
        open_issues=15,
        license_spdx="Apache-2.0",
        pushed_at="2026-12-01T00:00:00Z",
        created_at="2024-06-01T00:00:00Z",
        recent_commits_30d=12,
        readme_excerpt=(
            "# Demo\n\n## Features\n"
            "- Visual workflow DAG builder with retries\n"
            "- Hybrid vector knowledge base retrieval\n"
            "- Multi-tenant RBAC auth middleware\n"
        ),
        tree_paths=[
            "backend/",
            "frontend/",
            "backend/services/",
            "backend/auth/",
            "backend/workflow/",
            "tests/",
            "Dockerfile",
            "pyproject.toml",
        ],
        manifests={"pyproject.toml": 'dependencies = ["fastapi", "sqlalchemy", "redis"]'},
    )


def test_heuristic_analysis_extracts_modules_and_stack():
    repo = _sample_repo("org/flow-engine", 4200, "Visual workflow orchestration and RAG platform")
    health = evaluate_health(repo)
    analysis = analyze_repo_heuristic(repo, health, "需要可视化工作流编排与权限控制功能")

    assert analysis.analysis_mode == "heuristic"
    assert 40 <= analysis.match_score <= 95
    assert "FastAPI" in analysis.architecture.tech_stack
    assert "Redis" in analysis.architecture.tech_stack
    assert analysis.architecture.pattern == "前后端分离全栈架构"
    assert len(analysis.reusable_modules) >= 2
    assert len(analysis.core_features) >= 2

    md = render_repo_markdown(
        AnalyzedRepo(repo=repo, health=health, analysis=analysis, requirement="工作流编排")
    )
    assert "# org/flow-engine" in md
    assert "可复用业务模块" in md


@pytest.mark.asyncio
async def test_comparison_matrix_and_markdown_export():
    r1 = _sample_repo("org/flow-a", 5200, "Workflow automation engine")
    r2 = _sample_repo("org/flow-b", 1800, "Lightweight DAG scheduler", lang="Go")
    items = []
    for r in (r1, r2):
        h = evaluate_health(r)
        a = analyze_repo_heuristic(r, h, "工作流调度引擎")
        items.append(AnalyzedRepo(repo=r, health=h, analysis=a, requirement="工作流调度引擎"))

    report = await generate_comparison(items, "工作流调度引擎", RuntimeConfig())
    assert len(report.matrix) >= 8
    assert "org/flow-a" in report.best_for
    assert "org/flow-b" in report.best_for
    md = render_comparison_markdown(report)
    assert "| 对比维度 | org/flow-a | org/flow-b |" in md


def test_heuristic_avoids_false_positive_modules_and_frameworks():
    repo = RepoMetadata(
        full_name="org/plain-storage",
        name="plain-storage",
        owner="org",
        html_url="https://github.com/org/plain-storage",
        description="=HYPERLINK(\"http://evil.com\",\"Click\") storage engine",
        language="Go",
        stars=600,
        forks=50,
        license_spdx="MIT",
        pushed_at="2026-12-01T00:00:00Z",
        created_at="2025-01-01T00:00:00Z",
        tree_paths=[
            "build/",
            "guide/",
            "storage/",
            "migrations/",
            "client/",
            "cmd/main.go",
        ],
        manifests={"go.mod": "module example.com/revenue-reactive-nexttick\n"},
    )
    health = evaluate_health(repo)
    analysis = analyze_repo_heuristic(repo, health, "分布式存储引擎")

    mod_names = {m.name for m in analysis.reusable_modules}
    assert "检索增强（RAG）模块" not in mod_names
    assert "前端组件/交互层" not in mod_names
    assert "命令行工具模块" not in mod_names

    assert "Vue.js" not in analysis.architecture.tech_stack
    assert "React" not in analysis.architecture.tech_stack
    assert "Next.js" not in analysis.architecture.tech_stack

    from app.services.comparator import render_batch_csv

    csv_text = render_batch_csv([AnalyzedRepo(repo=repo, health=health, analysis=analysis)])
    assert "'=HYPERLINK" in csv_text

