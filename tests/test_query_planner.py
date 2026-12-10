from app.services.github_crawler import parse_repo_identifier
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


def test_parse_repo_identifier_variants():
    assert parse_repo_identifier("fastapi/fastapi") == "fastapi/fastapi"
    assert parse_repo_identifier("https://github.com/langgenius/dify") == "langgenius/dify"
    assert parse_repo_identifier("https://github.com/owner/repo.git") == "owner/repo"
    assert parse_repo_identifier("https://github.com/owner/repo/tree/main/src") == "owner/repo"
    assert parse_repo_identifier("not-a-repo") is None
