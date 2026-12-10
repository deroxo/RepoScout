from datetime import datetime, timedelta, timezone

from app.models import RepoMetadata
from app.services.health_evaluator import evaluate_health


def test_healthy_active_repo_scores_high():
    now = datetime.now(timezone.utc)
    repo = RepoMetadata(
        full_name="acme/awesome-rag",
        name="awesome-rag",
        owner="acme",
        html_url="https://github.com/acme/awesome-rag",
        description="Production RAG engine with hybrid search",
        homepage="https://acme.dev",
        language="Python",
        languages={"Python": 120000, "TypeScript": 30000},
        topics=["rag", "llm", "knowledge-base"],
        stars=6800,
        forks=650,
        open_issues=42,
        license_spdx="MIT",
        license_name="MIT License",
        is_archived=False,
        is_fork=False,
        created_at=(now - timedelta(days=365)).isoformat(),
        pushed_at=(now - timedelta(days=3)).isoformat(),
        recent_commits_30d=14,
        latest_release="v1.8.0",
        releases_count=5,
        readme_excerpt="# Awesome RAG\n" + ("Detailed architecture and usage guide. " * 60),
        tree_paths=[
            "src/",
            "src/rag/",
            "tests/",
            ".github/workflows/ci.yml",
            "Dockerfile",
            "pyproject.toml",
        ],
    )

    report = evaluate_health(repo)
    assert report.total_score >= 80
    assert report.grade == "优秀"
    assert report.commercial_friendly is True
    assert report.sub_scores.activity >= 20
    assert report.sub_scores.governance >= 20


def test_archived_unlicensed_repo_has_warnings():
    now = datetime.now(timezone.utc)
    repo = RepoMetadata(
        full_name="legacy/abandoned-tool",
        name="abandoned-tool",
        owner="legacy",
        html_url="https://github.com/legacy/abandoned-tool",
        stars=12,
        forks=1,
        open_issues=20,
        license_spdx="",
        is_archived=True,
        is_fork=True,
        created_at=(now - timedelta(days=1200)).isoformat(),
        pushed_at=(now - timedelta(days=600)).isoformat(),
        recent_commits_30d=0,
        readme_excerpt="",
        tree_paths=["main.py"],
    )

    report = evaluate_health(repo)
    assert report.total_score < 45
    assert report.grade == "需谨慎"
    assert report.commercial_friendly is False
    assert any("归档" in w for w in report.warnings)
    assert any("许可证" in w for w in report.warnings)
