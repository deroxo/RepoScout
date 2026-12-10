from __future__ import annotations

from typing import Any, Literal
from pydantic import BaseModel, Field


class RuntimeConfig(BaseModel):
    github_token: str = ""
    llm_api_base: str = "https://api.openai.com/v1"
    llm_api_key: str = ""
    llm_model: str = "gpt-4o-mini"


class PublicRuntimeConfig(BaseModel):
    has_github_token: bool
    github_token_preview: str = ""
    llm_api_base: str
    has_llm_api_key: bool
    llm_api_key_preview: str = ""
    llm_model: str
    analysis_mode: Literal["llm", "heuristic"]


class ConnectionTestRequest(BaseModel):
    github_token: str | None = None
    llm_api_base: str | None = None
    llm_api_key: str | None = None
    llm_model: str | None = None


class ConnectionTestResponse(BaseModel):
    github_ok: bool
    github_message: str
    github_rate_limit: dict[str, Any] = Field(default_factory=dict)
    llm_ok: bool | None = None
    llm_message: str = ""


class SearchRequest(BaseModel):
    requirement: str = Field(..., min_length=2, max_length=2000, description="Natural language requirement or scenario")
    language: str | None = Field(default=None, description="Optional primary programming language filter")
    min_stars: int = Field(default=50, ge=0, le=500000)
    limit: int = Field(default=8, ge=1, le=20)
    sort_by: Literal["best-match", "stars", "updated"] = "best-match"
    include_archived: bool = False
    exclude_awesome: bool = True
    updated_within_days: int | None = Field(default=None, ge=7, le=3650)
    use_cache: bool = True
    cache_ttl_hours: int = Field(default=24, ge=0, le=720)


class DirectAnalyzeRequest(BaseModel):
    repos: list[str] = Field(..., min_length=1, max_length=10, description="GitHub repo URLs or owner/repo strings")
    requirement: str = Field(default="全面评估该开源项目的核心功能、可复用业务模块与架构设计", min_length=2, max_length=2000)
    force_refresh: bool = False


class RefreshRepoRequest(BaseModel):
    requirement: str = Field(default="", max_length=2000)


class CompareRequest(BaseModel):
    repo_full_names: list[str] = Field(..., min_length=2, max_length=5)
    requirement: str = Field(default="", max_length=2000)


class HealthSubScores(BaseModel):
    activity: int = Field(..., ge=0, le=25)
    community: int = Field(..., ge=0, le=25)
    maintenance: int = Field(..., ge=0, le=25)
    governance: int = Field(..., ge=0, le=25)


class HealthReport(BaseModel):
    total_score: int = Field(..., ge=0, le=100)
    grade: Literal["优秀", "良好", "一般", "需谨慎"]
    sub_scores: HealthSubScores
    days_since_push: int | None = None
    stars_per_month: float = 0.0
    license_type: str = "未声明"
    commercial_friendly: bool | None = None
    signals: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


class ReusableModule(BaseModel):
    name: str
    path_hint: str = ""
    business_scenario: str
    how_to_reference: str


class ArchitectureSummary(BaseModel):
    pattern: str
    tech_stack: list[str] = Field(default_factory=list)
    entry_points: list[str] = Field(default_factory=list)
    key_directories: list[str] = Field(default_factory=list)
    strengths: list[str] = Field(default_factory=list)
    tradeoffs: list[str] = Field(default_factory=list)


class RepoAnalysis(BaseModel):
    analysis_mode: Literal["llm", "heuristic"]
    match_score: int = Field(..., ge=0, le=100)
    reference_type: Literal["直接选用", "核心模块参考", "架构设计参考", "部分灵感借鉴"]
    one_liner: str
    match_summary: str
    core_features: list[str] = Field(default_factory=list)
    reusable_modules: list[ReusableModule] = Field(default_factory=list)
    architecture: ArchitectureSummary
    adoption_risks: list[str] = Field(default_factory=list)
    fallback_reason: str = ""


class RepoMetadata(BaseModel):
    full_name: str
    name: str
    owner: str
    html_url: str
    description: str = ""
    homepage: str = ""
    language: str = ""
    languages: dict[str, int] = Field(default_factory=dict)
    topics: list[str] = Field(default_factory=list)
    stars: int = 0
    forks: int = 0
    open_issues: int = 0
    watchers: int = 0
    default_branch: str = "main"
    license_spdx: str = ""
    license_name: str = ""
    is_archived: bool = False
    is_fork: bool = False
    created_at: str = ""
    updated_at: str = ""
    pushed_at: str = ""
    size_kb: int = 0
    recent_commits_30d: int = 0
    latest_release: str = ""
    releases_count: int = 0
    readme_excerpt: str = ""
    tree_paths: list[str] = Field(default_factory=list)
    manifests: dict[str, str] = Field(default_factory=dict)
    crawled_at: str = ""


class AnalyzedRepo(BaseModel):
    repo: RepoMetadata
    health: HealthReport
    analysis: RepoAnalysis
    requirement: str = ""
    analyzed_at: str = ""
    bookmarked: bool = False
    user_note: str = ""
    user_tags: list[str] = Field(default_factory=list)


class AnalysisHistoryItem(BaseModel):
    id: str
    full_name: str
    requirement: str
    analysis: RepoAnalysis
    created_at: str


class FileContentResponse(BaseModel):
    full_name: str
    path: str
    content: str
    truncated: bool = False
    source: str = "raw"


class RepoAskRequest(BaseModel):
    question: str = Field(..., min_length=2, max_length=2000)
    file_paths: list[str] = Field(default_factory=list, max_length=4)


class RepoAskResponse(BaseModel):
    full_name: str
    question: str
    answer: str
    referenced_files: list[str] = Field(default_factory=list)
    analysis_mode: Literal["llm", "heuristic"]
    fallback_reason: str = ""


class SearchSessionSummary(BaseModel):
    id: str
    requirement: str
    planned_queries: list[str]
    language: str | None = None
    min_stars: int = 0
    repo_count: int = 0
    created_at: str


class ComparisonRow(BaseModel):
    dimension: str
    values: dict[str, str]


class ComparisonReport(BaseModel):
    id: str
    requirement: str
    repo_full_names: list[str]
    recommendation: str
    best_for: dict[str, str] = Field(default_factory=dict)
    matrix: list[ComparisonRow] = Field(default_factory=list)
    repos: list[AnalyzedRepo] = Field(default_factory=list)
    analysis_mode: Literal["llm", "heuristic"]
    fallback_reason: str = ""
    created_at: str


class BookmarkToggleRequest(BaseModel):
    bookmarked: bool


class NoteUpdateRequest(BaseModel):
    user_note: str = Field(default="", max_length=4000)
    user_tags: list[str] = Field(default_factory=list, max_length=12)


class GenericStatus(BaseModel):
    ok: bool = True
    message: str = ""
    data: dict[str, Any] = Field(default_factory=dict)
