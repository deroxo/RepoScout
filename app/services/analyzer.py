from __future__ import annotations

import json
import re
from typing import Any

import httpx

from app.models import (
    ArchitectureSummary,
    HealthReport,
    RepoAnalysis,
    RepoAskResponse,
    RepoMetadata,
    ReusableModule,
    RuntimeConfig,
)
from app.services.query_planner import _extract_json, extract_keywords_fallback

KNOWN_FRAMEWORKS: dict[str, str] = {
    "fastapi": "FastAPI",
    "django": "Django",
    "flask": "Flask",
    "sqlalchemy": "SQLAlchemy",
    "celery": "Celery",
    "playwright": "Playwright",
    "scrapy": "Scrapy",
    "langchain": "LangChain",
    "langgraph": "LangGraph",
    "llama-index": "LlamaIndex",
    "pydantic": "Pydantic",
    "next": "Next.js",
    "react": "React",
    "vue": "Vue.js",
    "nuxt": "Nuxt",
    "svelte": "Svelte",
    "tailwindcss": "Tailwind CSS",
    "prisma": "Prisma",
    "drizzle-orm": "Drizzle ORM",
    "express": "Express",
    "nestjs": "NestJS",
    "@nestjs/core": "NestJS",
    "fastify": "Fastify",
    "hono": "Hono",
    "gin-gonic": "Gin (Go)",
    "gofiber": "Fiber (Go)",
    "gorm": "GORM",
    "tokio": "Tokio (Rust)",
    "axum": "Axum (Rust)",
    "actix-web": "Actix Web (Rust)",
    "spring-boot": "Spring Boot",
    "redis": "Redis",
    "postgres": "PostgreSQL",
    "psycopg": "PostgreSQL",
    "mongodb": "MongoDB",
    "elasticsearch": "Elasticsearch",
    "qdrant": "Qdrant",
    "milvus": "Milvus",
    "chromadb": "ChromaDB",
    "sqlite": "SQLite",
    "docker": "Docker",
    "kubernetes": "Kubernetes",
    "graphql": "GraphQL",
    "grpc": "gRPC",
    "stripe": "Stripe",
    "supabase": "Supabase",
}

DIR_MODULE_HINTS: dict[str, tuple[str, str, str]] = {
    "auth": ("认证与权限模块", "用户登录、鉴权、RBAC 权限控制", "参考其中的中间件、Token 签发与权限校验分层设计"),
    "api": ("API 接口层", "对外 REST/GraphQL 路由与请求参数校验", "参考路由组织、错误码规范与 DTO 校验模式"),
    "services": ("核心业务服务层", "复杂业务编排与领域逻辑解耦", "重点参考业务用例拆分方式，可直接迁移同类流程逻辑"),
    "core": ("核心引擎/基础设施层", "配置管理、核心抽象与通用能力封装", "参考其核心抽象接口与插件扩展机制"),
    "plugins": ("插件/扩展体系", "可插拔功能扩展与第三方生态接入", "参考插件注册表、生命周期钩子与配置隔离实现"),
    "workers": ("异步任务/后台队列模块", "耗时任务异步处理、定时调度与失败重试", "参考任务分发、并发控制与状态持久化设计"),
    "crawler": ("爬虫/数据采集模块", "网页抓取、反爬策略与结构化提取", "参考请求限流、重试与解析器解耦结构"),
    "scraper": ("数据抓取模块", "目标站点内容提取与清洗管道", "参考抓取器基类与数据管道抽象"),
    "rag": ("检索增强（RAG）模块", "文档切片、向量化检索与上下文召回", "参考切片策略、混合检索与重排流程"),
    "agents": ("AI Agent 编排模块", "工具调用、多步骤规划与记忆管理", "参考工具定义协议、状态机与容错回退"),
    "workflow": ("工作流引擎模块", "节点编排、条件分支与流程执行", "参考 DAG 调度、节点抽象与执行日志记录"),
    "ui": ("前端组件/交互层", "可复用 UI 组件与页面状态管理", "参考交互布局、组件封装与前后端数据契约"),
    "web": ("Web 前端应用", "用户交互界面与可视化展示", "参考页面信息架构与接口联调方式"),
    "frontend": ("前端工程模块", "独立前端应用与状态流管理", "参考组件分层与 API Client 封装"),
    "backend": ("后端服务模块", "服务端 API、业务逻辑与数据持久层", "参考模块划分与依赖注入设计"),
    "sdk": ("客户端 SDK", "对外开发者工具包与接口封装", "参考易用的客户端接口设计与类型声明"),
    "cli": ("命令行工具模块", "CLI 参数解析、交互输出与批处理任务", "参考子命令组织与配置加载方式"),
    "docs": ("文档与架构说明", "开发指南、设计文档与部署方案", "用于快速理解系统边界、业务模型与最佳实践"),
}


def _truncate_text(text: str, limit: int) -> str:
    clean = " ".join(text.split())
    if len(clean) <= limit:
        return clean
    clipped = clean[: limit - 1]
    if " " in clipped[int(limit * 0.6) :]:
        clipped = clipped.rsplit(" ", 1)[0]
    return clipped.rstrip(" ,.;:") + "…"


def _detect_tech_stack(repo: RepoMetadata) -> list[str]:
    stack: list[str] = []
    if repo.language:
        stack.append(repo.language)
    for lang in list(repo.languages.keys())[:3]:
        if lang not in stack:
            stack.append(lang)

    combined = "\n".join(repo.manifests.values()).lower() + "\n" + " ".join(repo.topics).lower()
    for needle, label in KNOWN_FRAMEWORKS.items():
        if needle in combined and label not in stack:
            stack.append(label)

    tree_lower = " ".join(repo.tree_paths).lower()
    if ("dockerfile" in tree_lower or "docker-compose" in tree_lower) and "Docker" not in stack:
        stack.append("Docker")

    return stack[:10]


def _extract_readme_features(readme: str, description: str) -> list[str]:
    features: list[str] = []
    if not readme:
        return [description] if description else ["开源代码库，具体功能建议结合源码目录查看"]

    lines = readme.splitlines()
    in_feature_section = False
    for line in lines:
        stripped = line.strip()
        if re.match(r"^#{1,3}\s+", stripped):
            heading = stripped.lstrip("#").strip().lower()
            in_feature_section = any(
                kw in heading
                for kw in ("feature", "highlight", "capability", "what it does", "功能", "特性", "亮点", "核心")
            )
            continue

        if in_feature_section and re.match(r"^[-*•]\s+", stripped):
            item = re.sub(r"^[-*•]\s+", "", stripped)
            item = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", item)
            item = re.sub(r"[*_`]", "", item).strip()
            if 6 <= len(item) <= 140 and item not in features:
                features.append(item)
            if len(features) >= 6:
                break

    if len(features) < 3:
        for line in lines[:120]:
            stripped = line.strip()
            if re.match(r"^[-*]\s+\*\*[^*]+\*\*", stripped):
                item = re.sub(r"^[-*]\s+", "", stripped)
                item = re.sub(r"[*_`]", "", item).strip()
                if 6 <= len(item) <= 140 and item not in features:
                    features.append(item)
            if len(features) >= 5:
                break

    if not features and description:
        features.append(description)
    return features[:6]


def _infer_architecture(repo: RepoMetadata, tech_stack: list[str]) -> ArchitectureSummary:
    top_dirs = [p.rstrip("/") for p in repo.tree_paths if p.endswith("/") and "/" not in p.rstrip("/")]
    root_files = [p for p in repo.tree_paths if not p.endswith("/") and "/" not in p]
    dir_set = {d.lower() for d in top_dirs}

    if {"apps", "packages"} & dir_set or "pnpm-workspace.yaml" in root_files or "turbo.json" in root_files:
        pattern = "Monorepo 多包/多应用架构"
    elif ({"frontend", "backend"} <= dir_set) or ({"web", "server"} <= dir_set) or ({"client", "server"} <= dir_set):
        pattern = "前后端分离全栈架构"
    elif "services" in dir_set and ("cmd" in dir_set or "pkg" in dir_set):
        pattern = "分层模块化服务端架构"
    elif "cmd" in dir_set and ("internal" in dir_set or "pkg" in dir_set):
        pattern = "Go Standard Layout 分层架构"
    elif "src" in dir_set and ("tests" in dir_set or "test" in dir_set):
        pattern = "标准源码与测试分离架构"
    elif "plugins" in dir_set or "extensions" in dir_set:
        pattern = "核心 + 插件扩展架构"
    else:
        pattern = "轻量模块化单体架构"

    entry_candidates = [
        p
        for p in repo.tree_paths
        if any(
            p.lower().endswith(name)
            for name in (
                "main.py", "app.py", "server.py", "index.ts", "index.js", "main.go",
                "main.rs", "app.tsx", "docker-compose.yml", "docker-compose.yaml", "makefile",
            )
        )
    ][:5]

    key_dirs = [f"{d}/" for d in top_dirs if not d.startswith(".")][:8]

    strengths: list[str] = []
    tradeoffs: list[str] = []

    if any("docker" in p.lower() for p in repo.tree_paths):
        strengths.append("提供容器化配置，本地启动与部署验证成本低")
    if any("test" in p.lower() for p in repo.tree_paths):
        strengths.append("包含测试目录，便于理解关键用例与二次修改回归")
    if len(key_dirs) >= 3:
        strengths.append("目录边界清晰，适合按模块拆解借鉴")
    if not strengths:
        strengths.append("结构紧凑精简，代码阅读门槛较低")

    if repo.size_kb > 80000:
        tradeoffs.append("仓库体量较大，完整读懂和裁剪需要一定时间成本")
    if len(repo.languages) >= 4:
        tradeoffs.append("涉及多语言技术栈，团队维护或局部移植成本略高")
    if not any("doc" in d.lower() for d in top_dirs) and len(repo.readme_excerpt) < 600:
        tradeoffs.append("文档相对简略，更多设计细节需直接阅读源码")
    if not tradeoffs:
        tradeoffs.append("业务定制时仍需结合自身数据模型与权限体系做适配")

    return ArchitectureSummary(
        pattern=pattern,
        tech_stack=tech_stack,
        entry_points=entry_candidates,
        key_directories=key_dirs,
        strengths=strengths[:4],
        tradeoffs=tradeoffs[:4],
    )


def analyze_repo_heuristic(
    repo: RepoMetadata,
    health: HealthReport,
    requirement: str,
    *,
    fallback_reason: str = "",
) -> RepoAnalysis:
    """Deterministic local analyzer that works with zero LLM API keys."""
    req_keywords = extract_keywords_fallback(requirement)
    haystack = " ".join(
        [
            repo.full_name,
            repo.description,
            " ".join(repo.topics),
            repo.readme_excerpt[:4000],
        ]
    ).lower()

    matched_terms = [kw for kw in req_keywords if kw in haystack]
    if req_keywords:
        coverage = len(matched_terms) / max(1, min(len(req_keywords), 6))
    else:
        coverage = 0.55

    raw_score = int(42 + min(1.0, coverage) * 38 + (health.total_score / 100.0) * 18)
    if repo.is_archived:
        raw_score -= 15
    match_score = max(18, min(95, raw_score))

    if match_score >= 80 and health.total_score >= 65:
        ref_type = "直接选用"
    elif match_score >= 65:
        ref_type = "核心模块参考"
    elif health.total_score >= 65:
        ref_type = "架构设计参考"
    else:
        ref_type = "部分灵感借鉴"

    tech_stack = _detect_tech_stack(repo)
    features = _extract_readme_features(repo.readme_excerpt, repo.description)
    architecture = _infer_architecture(repo, tech_stack)

    reusable_modules: list[ReusableModule] = []
    seen_names: set[str] = set()
    for path in repo.tree_paths:
        clean = path.rstrip("/")
        segment = clean.split("/")[-1].lower()
        for hint_key, (mod_name, scenario, how_to) in DIR_MODULE_HINTS.items():
            if (segment == hint_key or hint_key in segment) and mod_name not in seen_names:
                seen_names.add(mod_name)
                reusable_modules.append(
                    ReusableModule(
                        name=mod_name,
                        path_hint=path,
                        business_scenario=scenario,
                        how_to_reference=how_to,
                    )
                )
                break
        if len(reusable_modules) >= 4:
            break

    if not reusable_modules:
        reusable_modules.append(
            ReusableModule(
                name="核心实现与工程骨架",
                path_hint=architecture.key_directories[0] if architecture.key_directories else "/",
                business_scenario=repo.description or "参考其核心流程与代码组织方式",
                how_to_reference="阅读入口文件与 README 使用示例，提炼核心数据流与接口抽象",
            )
        )

    matched_note = (
        f"命中需求关键词：{', '.join(matched_terms[:6])}。"
        if matched_terms
        else "通过 GitHub 搜索语义召回，与当前需求领域高度相关。"
    )
    one_liner_raw = repo.description or f"基于 {', '.join(tech_stack[:3]) or '开源技术栈'} 的开源参考项目"
    one_liner = _truncate_text(one_liner_raw, 155)
    match_summary = (
        f"{matched_note}该项目采用{architecture.pattern}（主要技术栈：{', '.join(tech_stack[:4]) or '未知'}），"
        f"综合健康度 {health.total_score}/100（{health.grade}），推荐作为「{ref_type}」对象。"
    )

    risks = list(health.warnings)
    if fallback_reason:
        risks.insert(0, fallback_reason)
    elif not risks:
        risks.append("当前为本地规则分析模式，可在右上角配置 LLM API Key 开启更深入的代码级与业务拆解。")

    return RepoAnalysis(
        analysis_mode="heuristic",
        match_score=match_score,
        reference_type=ref_type,
        one_liner=one_liner,
        match_summary=match_summary,
        core_features=features,
        reusable_modules=reusable_modules,
        architecture=architecture,
        adoption_risks=risks[:5],
        fallback_reason=fallback_reason,
    )


async def test_llm_connection(config: RuntimeConfig) -> tuple[bool | None, str]:
    """Send a minimal chat completion ping to verify OpenAI-compatible LLM connectivity."""
    if not (config.llm_api_key.strip() and config.llm_api_base.strip()):
        return None, "未填写 LLM API Key，当前将使用内置本地规则引擎。"

    endpoint = config.llm_api_base.rstrip("/") + "/chat/completions"
    headers = {
        "Authorization": f"Bearer {config.llm_api_key.strip()}",
        "Content-Type": "application/json",
    }
    payload = {
        "model": config.llm_model.strip() or "gpt-4o-mini",
        "max_tokens": 12,
        "temperature": 0,
        "messages": [{"role": "user", "content": "Reply with OK"}],
    }
    try:
        async with httpx.AsyncClient(timeout=18.0) as client:
            resp = await client.post(endpoint, headers=headers, json=payload)
            if resp.status_code == 401:
                return False, "LLM 鉴权失败（HTTP 401），请检查 API Key 是否正确。"
            if resp.status_code == 404:
                return False, f"接口或模型不存在（HTTP 404），请检查 Base URL 与模型名「{config.llm_model}」。"
            resp.raise_for_status()
            data = resp.json()
            reply = data.get("choices", [{}])[0].get("message", {}).get("content", "").strip()
            return True, f"LLM 连接成功（模型 {config.llm_model}，返回：{reply[:24] or 'OK'}）"
    except httpx.HTTPStatusError as exc:
        detail = exc.response.text[:140].strip()
        return False, f"LLM 接口报错 HTTP {exc.response.status_code}：{detail}"
    except Exception as exc:
        return False, f"无法连接 LLM 接口：{exc}"


async def analyze_repository(
    repo: RepoMetadata,
    health: HealthReport,
    requirement: str,
    config: RuntimeConfig,
) -> RepoAnalysis:
    """Analyze a repository using an OpenAI-compatible LLM if configured, else heuristic fallback."""
    if not (config.llm_api_key.strip() and config.llm_api_base.strip()):
        return analyze_repo_heuristic(repo, health, requirement)

    tech_stack_hint = _detect_tech_stack(repo)
    manifests_snippet = "\n\n".join(
        f"### {fname}\n{content[:1200]}" for fname, content in list(repo.manifests.items())[:2]
    )
    tree_snippet = "\n".join(repo.tree_paths[:110])

    system_prompt = """你是一位资深系统架构师与开源技术选型专家。
请根据用户的真实业务/技术需求，深入分析这个 GitHub 开源仓库，判断它能否直接满足需求，或者有哪些具体功能、业务模块、架构设计可供参考复用。
必须使用简洁专业的中文输出，严格返回 JSON 对象，字段结构如下：
{
  "match_score": 0-100 的整数,
  "reference_type": "直接选用" | "核心模块参考" | "架构设计参考" | "部分灵感借鉴",
  "one_liner": "一句话精准概括该项目定位（不超过45字）",
  "match_summary": "2-3句话解释为什么匹配（或不完全匹配）用户需求，以及最值得关注的点",
  "core_features": ["核心功能点1", "核心功能点2", ... 最多6条],
  "reusable_modules": [
    {
      "name": "可参考的业务/技术模块名",
      "path_hint": "对应目录或文件路径提示（来自文件树）",
      "business_scenario": "该模块解决什么业务场景",
      "how_to_reference": "具体可以如何借鉴、抽取或二次开发"
    }
  ],
  "architecture": {
    "pattern": "架构模式概括",
    "tech_stack": ["技术1", "技术2"],
    "entry_points": ["关键入口文件"],
    "key_directories": ["核心目录说明，如 src/services/ - 核心业务层"],
    "strengths": ["架构优点1", "架构优点2"],
    "tradeoffs": ["局限/取舍1", "局限/取舍2"]
  },
  "adoption_risks": ["采用或参考时的潜在风险与注意事项，如协议、复杂度、维护状态等"]
}"""

    user_prompt = f"""【用户需求】
{requirement}

【仓库基本信息】
- 仓库名：{repo.full_name}
- 描述：{repo.description}
- Topics：{', '.join(repo.topics)}
- 主语言：{repo.language} | 语言分布：{json.dumps(repo.languages, ensure_ascii=False)}
- 检测到的技术栈线索：{', '.join(tech_stack_hint)}
- Stars：{repo.stars} | Forks：{repo.forks} | Open Issues：{repo.open_issues}
- License：{repo.license_spdx or repo.license_name or '未声明'} | Archived：{repo.is_archived}
- 最近推送：{repo.pushed_at} | 近30天提交数：{repo.recent_commits_30d} | 最新版本：{repo.latest_release}
- 客观健康度评分：{health.total_score}/100（{health.grade}）

【目录结构（节选）】
{tree_snippet or '无'}

【依赖/配置文件（节选）】
{manifests_snippet or '无'}

【README（节选）】
{repo.readme_excerpt[:6500] or '无'}
"""

    endpoint = config.llm_api_base.rstrip("/") + "/chat/completions"
    headers = {
        "Authorization": f"Bearer {config.llm_api_key.strip()}",
        "Content-Type": "application/json",
    }
    payload: dict[str, Any] = {
        "model": config.llm_model.strip() or "gpt-4o-mini",
        "temperature": 0.2,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
    }

    fallback_reason = ""
    try:
        async with httpx.AsyncClient(timeout=45.0) as client:
            resp = await client.post(endpoint, headers=headers, json=payload)
            resp.raise_for_status()
            data = resp.json()
            content = data["choices"][0]["message"]["content"]
            parsed = _extract_json(content)
            if isinstance(parsed, dict):
                return _coerce_llm_analysis(parsed, repo, health, requirement)
            fallback_reason = "LLM 未返回有效 JSON 结构，已降级为本地规则分析"
    except httpx.HTTPStatusError as exc:
        fallback_reason = f"LLM 接口返回 HTTP {exc.response.status_code}，已自动降级为本地规则分析"
    except httpx.TimeoutException:
        fallback_reason = "LLM 请求超时，已自动降级为本地规则分析"
    except Exception as exc:
        fallback_reason = f"LLM 调用异常（{type(exc).__name__}），已自动降级为本地规则分析"

    return analyze_repo_heuristic(repo, health, requirement, fallback_reason=fallback_reason)


async def answer_repo_question(
    repo: RepoMetadata,
    health: HealthReport,
    analysis: RepoAnalysis,
    question: str,
    file_snippets: dict[str, str],
    config: RuntimeConfig,
) -> RepoAskResponse:
    """Answer a deep follow-up question about a repository using metadata, README, and fetched source files."""
    referenced = list(file_snippets.keys())

    if config.llm_api_key.strip() and config.llm_api_base.strip():
        files_block = "\n\n".join(
            f"### 源码文件：{path}\n```\n{content[:4500]}\n```"
            for path, content in file_snippets.items()
        )
        system_prompt = (
            "你是一位资深系统架构师，正在帮开发者深入解读一个 GitHub 开源项目以便借鉴其业务模块或做二次开发。"
            "请结合仓库结构、README 以及用户选中的源码文件内容，用清晰、务实的中文直接回答问题。"
            "回答时尽量引用具体的文件路径、模块边界和落地建议，避免空泛套话。"
        )
        user_prompt = f"""【目标仓库】{repo.full_name}（{repo.description}）
【技术栈】{', '.join(analysis.architecture.tech_stack)}
【架构模式】{analysis.architecture.pattern}
【健康度】{health.total_score}/100（协议：{health.license_type}）

【目录树（节选）】
{chr(10).join(repo.tree_paths[:100])}

【README（节选）】
{repo.readme_excerpt[:4000]}

{files_block}

【开发者追问】
{question}
"""
        endpoint = config.llm_api_base.rstrip("/") + "/chat/completions"
        headers = {
            "Authorization": f"Bearer {config.llm_api_key.strip()}",
            "Content-Type": "application/json",
        }
        payload = {
            "model": config.llm_model.strip() or "gpt-4o-mini",
            "temperature": 0.25,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
        }
        try:
            async with httpx.AsyncClient(timeout=45.0) as client:
                resp = await client.post(endpoint, headers=headers, json=payload)
                resp.raise_for_status()
                answer_text = resp.json()["choices"][0]["message"]["content"].strip()
                if answer_text:
                    return RepoAskResponse(
                        full_name=repo.full_name,
                        question=question,
                        answer=answer_text,
                        referenced_files=referenced,
                        analysis_mode="llm",
                    )
            fallback_reason = "LLM 返回内容为空，已切回本地结构化检索回答"
        except httpx.HTTPStatusError as exc:
            fallback_reason = f"LLM 调用失败（HTTP {exc.response.status_code}），已切回本地结构化检索回答"
        except Exception as exc:
            fallback_reason = f"LLM 连接异常（{type(exc).__name__}），已切回本地结构化检索回答"
    else:
        fallback_reason = ""

    # Heuristic structured Q&A fallback
    q_terms = extract_keywords_fallback(question)
    matching_paths = [
        p for p in repo.tree_paths if any(t in p.lower() for t in q_terms)
    ][:8]

    snippet_hits: list[str] = []
    for path, content in file_snippets.items():
        lines = content.splitlines()
        matched_lines = [
            f"L{idx + 1}: {line.strip()}"
            for idx, line in enumerate(lines)
            if any(t in line.lower() for t in q_terms) and line.strip()
        ][:4]
        if matched_lines:
            snippet_hits.append(f"- `{path}` 命中线索：\n  " + "\n  ".join(matched_lines))
        else:
            snippet_hits.append(f"- 已读取 `{path}`（共 {len(lines)} 行），建议配置 LLM API Key 后获取逐行架构解读。")

    answer_parts = [
        f"基于本地规则引擎对 **{repo.full_name}** 的结构化检索结果：",
        f"- **架构与技术栈**：{analysis.architecture.pattern}（{', '.join(analysis.architecture.tech_stack[:6]) or '未知'}）",
    ]
    if matching_paths:
        answer_parts.append("- **与你问题最相关的目录/文件**：" + "、".join(f"`{p}`" for p in matching_paths))
    if snippet_hits:
        answer_parts.append("- **选中源码分析**：\n" + "\n".join(snippet_hits))
    else:
        modules_hint = "；".join(
            f"{m.name}（{m.path_hint or '核心目录'}：{m.how_to_reference}）"
            for m in analysis.reusable_modules[:3]
        )
        answer_parts.append(f"- **建议优先阅读的模块**：{modules_hint}")
    answer_parts.append(
        "- **提示**：当前处于本地规则模式。你可以在「技术栈与架构」标签中点选核心源码文件并配置 LLM Key，即可获得结合真实代码的深度回答。"
    )

    return RepoAskResponse(
        full_name=repo.full_name,
        question=question,
        answer="\n".join(answer_parts),
        referenced_files=referenced,
        analysis_mode="heuristic",
        fallback_reason=fallback_reason,
    )


def _coerce_llm_analysis(
    parsed: dict[str, Any],
    repo: RepoMetadata,
    health: HealthReport,
    requirement: str,
) -> RepoAnalysis:
    fallback = analyze_repo_heuristic(repo, health, requirement)
    allowed_ref = {"直接选用", "核心模块参考", "架构设计参考", "部分灵感借鉴"}
    ref_type = parsed.get("reference_type", fallback.reference_type)
    if ref_type not in allowed_ref:
        ref_type = fallback.reference_type

    try:
        match_score = max(0, min(100, int(parsed.get("match_score", fallback.match_score))))
    except (TypeError, ValueError):
        match_score = fallback.match_score

    modules: list[ReusableModule] = []
    for raw_mod in parsed.get("reusable_modules") or []:
        if isinstance(raw_mod, dict) and raw_mod.get("name"):
            modules.append(
                ReusableModule(
                    name=str(raw_mod.get("name", ""))[:80],
                    path_hint=str(raw_mod.get("path_hint", ""))[:120],
                    business_scenario=str(raw_mod.get("business_scenario", ""))[:220],
                    how_to_reference=str(raw_mod.get("how_to_reference", ""))[:260],
                )
            )
    if not modules:
        modules = fallback.reusable_modules

    arch_raw = parsed.get("architecture") if isinstance(parsed.get("architecture"), dict) else {}
    architecture = ArchitectureSummary(
        pattern=str(arch_raw.get("pattern") or fallback.architecture.pattern),
        tech_stack=[str(x) for x in (arch_raw.get("tech_stack") or fallback.architecture.tech_stack)][:12],
        entry_points=[str(x) for x in (arch_raw.get("entry_points") or fallback.architecture.entry_points)][:6],
        key_directories=[str(x) for x in (arch_raw.get("key_directories") or fallback.architecture.key_directories)][:10],
        strengths=[str(x) for x in (arch_raw.get("strengths") or fallback.architecture.strengths)][:5],
        tradeoffs=[str(x) for x in (arch_raw.get("tradeoffs") or fallback.architecture.tradeoffs)][:5],
    )

    return RepoAnalysis(
        analysis_mode="llm",
        match_score=match_score,
        reference_type=ref_type,
        one_liner=_truncate_text(str(parsed.get("one_liner") or fallback.one_liner), 160),
        match_summary=str(parsed.get("match_summary") or fallback.match_summary),
        core_features=[str(x) for x in (parsed.get("core_features") or fallback.core_features)][:8],
        reusable_modules=modules[:6],
        architecture=architecture,
        adoption_risks=[str(x) for x in (parsed.get("adoption_risks") or fallback.adoption_risks)][:6],
        fallback_reason="",
    )
