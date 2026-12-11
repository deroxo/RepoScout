from __future__ import annotations

import re

from app.models import RuntimeConfig
from app.services.llm_client import (
    LLMClientError,
    chat_completion,
    extract_json_object,
    is_llm_configured,
)

# Backwards-compatible alias
_extract_json = extract_json_object

# Bilingual domain vocabulary for high-recall fallback query planning without LLM
CN_TO_EN_TERMS: dict[str, list[str]] = {
    "爬虫": ["crawler", "scraper"],
    "抓取": ["scraper", "web-scraping"],
    "数据分析": ["data-analysis", "analytics"],
    "知识库": ["knowledge-base", "rag"],
    "问答": ["qa", "rag", "chatbot"],
    "智能体": ["ai-agent", "agent"],
    "工作流": ["workflow", "automation"],
    "编排": ["orchestration", "workflow"],
    "权限": ["rbac", "auth", "permission"],
    "认证": ["authentication", "oauth", "auth"],
    "后台管理": ["admin-dashboard", "admin"],
    "低代码": ["low-code", "nocode"],
    "表单": ["form-builder", "form"],
    "可视化": ["visualization", "dashboard"],
    "大屏": ["dashboard", "bi"],
    "报表": ["reporting", "bi"],
    "电商": ["ecommerce", "shop"],
    "支付": ["payment", "billing"],
    "订阅": ["subscription", "billing"],
    "客服": ["helpdesk", "customer-support"],
    "工单": ["ticketing", "helpdesk"],
    "聊天": ["chat", "messaging"],
    "即时通讯": ["instant-messaging", "chat"],
    "搜索": ["search-engine", "search"],
    "向量": ["vector-search", "embedding"],
    "文档": ["documentation", "wiki"],
    "笔记": ["notes", "knowledge-management"],
    "日程": ["calendar", "scheduling"],
    "预约": ["booking", "scheduling"],
    "定时任务": ["scheduler", "cron", "job-queue"],
    "任务队列": ["task-queue", "worker"],
    "消息队列": ["message-queue", "broker"],
    "监控": ["monitoring", "observability"],
    "告警": ["alerting", "monitoring"],
    "日志": ["logging", "log-management"],
    "网关": ["api-gateway", "proxy"],
    "限流": ["rate-limiter", "rate-limit"],
    "微服务": ["microservices", "distributed"],
    "短链": ["url-shortener"],
    "图床": ["image-hosting", "object-storage"],
    "文件管理": ["file-manager", "cloud-storage"],
    "网盘": ["cloud-storage", "file-sharing"],
    "视频": ["video", "streaming"],
    "音频": ["audio", "speech"],
    "语音": ["tts", "asr", "voice"],
    "翻译": ["translation", "i18n"],
    "邮件": ["email", "newsletter"],
    "推送": ["notification", "push"],
    "多租户": ["multi-tenant", "saas"],
    "开源": ["open-source"],
    "脚手架": ["boilerplate", "starter"],
    "模板": ["template", "starter"],
    "量化": ["quant", "trading"],
    "财务": ["accounting", "finance"],
    "记账": ["personal-finance", "ledger"],
    "项目管理": ["project-management", "kanban"],
    "看板": ["kanban", "issue-tracker"],
    "代码审查": ["code-review", "static-analysis"],
    "自动化测试": ["test-automation", "e2e"],
    "部署": ["deployment", "paas"],
    "容器": ["docker", "kubernetes"],
    "协同": ["collaborative", "crdt"],
    "白板": ["whiteboard", "canvas"],
    "组件库": ["ui-components", "component-library"],
    "解析": ["parser", "extractor"],
    "图数据库": ["graph-database", "knowledge-graph"],
    "cms": ["cms", "headless-cms"],
    "crm": ["crm"],
    "erp": ["erp"],
    "saas": ["saas", "boilerplate"],
    "rag": ["rag", "llm"],
    "mcp": ["mcp", "model-context-protocol"],
    "ocr": ["ocr", "document-ai"],
    "pdf": ["pdf", "document-parser"],
}

STOPWORDS = {
    "a", "an", "the", "and", "or", "for", "with", "to", "of", "in", "on", "by",
    "is", "are", "be", "can", "want", "need", "build", "create", "make", "project",
    "system", "app", "application", "tool", "platform", "github", "repo", "repository",
    "open", "source", "using", "based", "support", "like", "similar",
}


def _extract_concept_groups(requirement: str) -> list[list[str]]:
    """Extract ordered concept synonym groups so fallback queries combine distinct concepts."""
    req_lower = requirement.lower()
    groups: list[list[str]] = []
    seen_terms: set[str] = set()

    for cn_key, en_terms in CN_TO_EN_TERMS.items():
        if cn_key in req_lower:
            group = [t for t in en_terms if t not in seen_terms]
            if group:
                groups.append(group)
                seen_terms.update(group)

    ascii_tokens = re.findall(r"[a-zA-Z][a-zA-Z0-9+#._-]{1,24}", requirement)
    for tok in ascii_tokens:
        cleaned = tok.strip("._-").lower()
        if len(cleaned) >= 2 and cleaned not in STOPWORDS and cleaned not in seen_terms:
            groups.append([cleaned])
            seen_terms.add(cleaned)

    return groups


def extract_keywords_fallback(requirement: str) -> list[str]:
    flattened: list[str] = []
    for group in _extract_concept_groups(requirement):
        for term in group:
            if term not in flattened:
                flattened.append(term)
    return flattened


def build_fallback_queries(requirement: str, language: str | None = None) -> list[str]:
    groups = _extract_concept_groups(requirement)
    queries: list[str] = []

    if len(groups) >= 2:
        # Query 1: primary term from top 2-3 distinct concepts (avoids AND-ing synonyms together)
        primary = [g[0] for g in groups[:3]]
        queries.append(" ".join(primary))

        # Query 2: alternate synonym variation for broader recall
        alt_terms: list[str] = []
        for g in groups[:3]:
            pick = g[1] if len(g) > 1 else g[0]
            if pick not in alt_terms:
                alt_terms.append(pick)
        if alt_terms:
            queries.append(" ".join(alt_terms[:3]))

        # Query 3: focused 2-concept anchor or next concepts
        if len(groups) >= 4:
            queries.append(" ".join(g[0] for g in [groups[0], groups[2], groups[3]]))
        elif len(groups) == 3:
            queries.append(" ".join([groups[0][0], groups[2][0]]))
    elif len(groups) == 1:
        for term in groups[0][:2]:
            queries.append(term)
    else:
        cleaned = re.sub(r"[^\w\u4e00-\u9fff\s-]+", " ", requirement).strip()
        queries.append(cleaned[:80] or "open source framework")

    deduped: list[str] = []
    for q in queries:
        q = q.strip()
        if q and q not in deduped:
            deduped.append(q)
    return deduped[:3]


async def plan_github_queries(
    requirement: str,
    config: RuntimeConfig,
    language: str | None = None,
) -> tuple[list[str], str]:
    """Use LLM when configured to plan 2-3 GitHub queries; returns (queries, fallback_reason)."""
    if not is_llm_configured(config):
        return build_fallback_queries(requirement, language=language), ""

    system_prompt = (
        "You are an expert GitHub open-source researcher. Convert the user's business or technical "
        "requirement into 2 to 3 concise, high-recall English GitHub repository search queries "
        "(keywords only, DO NOT include qualifiers like stars: or language: because the system adds them). "
        "Target real engineering codebases rather than curated lists. "
        'Return STRICT JSON: {"queries": ["query 1", "query 2", "query 3"]}.'
    )
    user_prompt = f"User requirement: {requirement}"
    if language:
        user_prompt += f"\nPreferred language: {language}"

    fallback_reason = ""
    try:
        content = await chat_completion(
            config,
            [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            temperature=0.2,
            timeout=20.0,
            retries=1,
        )
        parsed = extract_json_object(content)
        queries = parsed.get("queries", []) if isinstance(parsed, dict) else []
        cleaned = [
            re.sub(r"\b(stars|language|fork|archived|pushed):\S+", "", str(q)).strip()
            for q in queries
            if str(q).strip()
        ]
        cleaned = [q for q in cleaned if q]
        if cleaned:
            return cleaned[:3], ""
        fallback_reason = "LLM 检索词规划返回格式异常，已自动切回本地词库策略"
    except LLMClientError as exc:
        if exc.status_code:
            fallback_reason = f"LLM 检索词规划调用失败（HTTP {exc.status_code}），已降级为本地词库策略"
        elif exc.is_timeout:
            fallback_reason = "LLM 检索词规划请求超时，已降级为本地词库策略"
        else:
            fallback_reason = f"LLM 检索词规划连接异常（{exc}），已降级为本地词库策略"

    return build_fallback_queries(requirement, language=language), fallback_reason

