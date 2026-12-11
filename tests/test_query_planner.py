from datetime import datetime, timedelta, timezone

from app.database import is_cache_fresh
from app.services.github_crawler import is_non_engineering_repo, parse_repo_identifier
from app.services.query_planner import build_fallback_queries, extract_keywords_fallback


def test_extract_keywords_bilingual():
    req = "我想做一个支持 RBAC 权限控制和 RAG 知识库问答的 FastAPI 后台管理系统"
    kws = extract_keywords_fallback(req)
    assert "rbac" in kws
    assert "rag" in kws
    assert "fastapi" in kws
    assert "knowledge-base" in kws


def test_build_fallback_queries_produces_non_empty_queries():
    queries = build_fallback_queries("高并发网页爬虫和定时任务调度引擎")
    assert 1 <= len(queries) <= 3
    assert any("crawler" in q or "scraper" in q for q in queries)
    # Primary query should combine distinct concepts instead of AND-ing synonyms
    assert "crawler scraper" not in queries[0]


def test_parse_repo_identifier_variants():
    assert parse_repo_identifier("fastapi/fastapi") == "fastapi/fastapi"
    assert parse_repo_identifier("https://github.com/langgenius/dify") == "langgenius/dify"
    assert parse_repo_identifier("https://github.com/owner/repo.git") == "owner/repo"
    assert parse_repo_identifier("https://github.com/owner/repo/tree/main/src") == "owner/repo"
    assert parse_repo_identifier("https://github.com/owner/repo?tab=readme-ov-file#top") == "owner/repo"
    assert parse_repo_identifier("git@github.com:owner/repo.git") == "owner/repo"
    assert parse_repo_identifier("not-a-repo") is None
    assert parse_repo_identifier("../etc") is None


def test_non_engineering_repo_filter():
    assert is_non_engineering_repo(
        {"name": "awesome-rag", "description": "A curated list of RAG tools", "language": "Markdown", "topics": ["awesome"]}
    ) is True
    assert is_non_engineering_repo(
        {"name": "llm-interview-questions", "description": "面试题合集", "language": None, "topics": []}
    ) is True
    assert is_non_engineering_repo(
        {"name": "ragflow", "description": "Open-source RAG engine based on deep document understanding", "language": "Python", "topics": ["rag", "llm"]}
    ) is False
    # Token-boundary check: real engineering projects containing substrings like 'books' or 'paper' must NOT be filtered
    assert is_non_engineering_repo(
        {"name": "paperless-ngx", "description": "Community-supported document management system", "language": "Python", "topics": ["dms"]}
    ) is False
    assert is_non_engineering_repo(
        {"name": "quickbooks-sdk", "description": "Accounting API SDK", "language": "TypeScript", "topics": ["sdk"]}
    ) is False


def test_cache_ttl_freshness():
    now = datetime.now(timezone.utc)
    recent = (now - timedelta(hours=2)).isoformat()
    stale = (now - timedelta(hours=30)).isoformat()
    assert is_cache_fresh(recent, 24) is True
    assert is_cache_fresh(stale, 24) is False
    assert is_cache_fresh(recent, 0) is False
