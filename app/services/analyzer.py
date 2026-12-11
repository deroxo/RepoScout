from __future__ import annotations

import json
import re
from typing import Any

from app.models import (
    ArchitectureSummary,
    CodeGraphSummary,
    HealthReport,
    RepoAnalysis,
    RepoAskResponse,
    RepoMetadata,
    ReusableModule,
    RuntimeConfig,
)
from app.services.llm_client import (
    LLMClientError,
    chat_completion,
    extract_json_object,
    is_llm_configured,
)
from app.services.query_planner import extract_keywords_fallback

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
    "nextjs": "Next.js",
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
    "postgresql": "PostgreSQL",
    "psycopg": "PostgreSQL",
    "mongodb": "MongoDB",
    "elasticsearch": "Elasticsearch",
    "qdrant": "Qdrant",
    "milvus": "Milvus",
    "chromadb": "ChromaDB",
    "sqlite": "SQLite",
    "aiosqlite": "SQLite",
    "docker": "Docker",
    "kubernetes": "Kubernetes",
    "graphql": "GraphQL",
    "grpc": "gRPC",
    "stripe": "Stripe",
    "supabase": "Supabase",
}

DIR_MODULE_HINTS: dict[str, tuple[str, str, str]] = {
    "auth": ("认证与权限模块", "用户登录、鉴权、RBAC 权限控制", "参考其中的中间件、Token 签发与权限校验分层设计"),
    "rbac": ("认证与权限模块", "用户登录、鉴权、RBAC 权限控制", "参考其中的角色策略与细粒度权限校验分层设计"),
    "api": ("API 接口层", "对外 REST/GraphQL 路由与请求参数校验", "参考路由组织、错误码规范与 DTO 校验模式"),
    "services": ("核心业务服务层", "复杂业务编排与领域逻辑解耦", "重点参考业务用例拆分方式，可直接迁移同类流程逻辑"),
    "service": ("核心业务服务层", "复杂业务编排与领域逻辑解耦", "重点参考业务用例拆分方式，可直接迁移同类流程逻辑"),
    "core": ("核心引擎/基础设施层", "配置管理、核心抽象与通用能力封装", "参考其核心抽象接口与插件扩展机制"),
    "plugins": ("插件/扩展体系", "可插拔功能扩展与第三方生态接入", "参考插件注册表、生命周期钩子与配置隔离实现"),
    "plugin": ("插件/扩展体系", "可插拔功能扩展与第三方生态接入", "参考插件注册表、生命周期钩子与配置隔离实现"),
    "workers": ("异步任务/后台队列模块", "耗时任务异步处理、定时调度与失败重试", "参考任务分发、并发控制与状态持久化设计"),
    "worker": ("异步任务/后台队列模块", "耗时任务异步处理、定时调度与失败重试", "参考任务分发、并发控制与状态持久化设计"),
    "scheduler": ("定时调度模块", "周期性任务编排、触发器与状态管理", "参考调度器循环、幂等保证与失败重试策略"),
    "crawler": ("爬虫/数据采集模块", "网页抓取、反爬策略与结构化提取", "参考请求限流、重试与解析器解耦结构"),
    "crawlers": ("爬虫/数据采集模块", "网页抓取、反爬策略与结构化提取", "参考请求限流、重试与解析器解耦结构"),
    "scraper": ("数据抓取模块", "目标站点内容提取与清洗管道", "参考抓取器基类与数据管道抽象"),
    "scrapers": ("数据抓取模块", "目标站点内容提取与清洗管道", "参考抓取器基类与数据管道抽象"),
    "rag": ("检索增强（RAG）模块", "文档切片、向量化检索与上下文召回", "参考切片策略、混合检索与重排流程"),
    "agents": ("AI Agent 编排模块", "工具调用、多步骤规划与记忆管理", "参考工具定义协议、状态机与容错回退"),
    "agent": ("AI Agent 编排模块", "工具调用、多步骤规划与记忆管理", "参考工具定义协议、状态机与容错回退"),
    "workflow": ("工作流引擎模块", "节点编排、条件分支与流程执行", "参考 DAG 调度、节点抽象与执行日志记录"),
    "workflows": ("工作流引擎模块", "节点编排、条件分支与流程执行", "参考 DAG 调度、节点抽象与执行日志记录"),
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


def _has_token_match(text: str, needle: str) -> bool:
    pattern = rf"(?<![a-z0-9_@-]){re.escape(needle)}(?![a-z0-9_-])"
    return bool(re.search(pattern, text))


def _detect_tech_stack(repo: RepoMetadata) -> list[str]:
    stack: list[str] = []
    if repo.language:
        stack.append(repo.language)
    for lang in list(repo.languages.keys())[:3]:
        if lang not in stack:
            stack.append(lang)

    combined = "\n".join(repo.manifests.values()).lower() + "\n" + " ".join(repo.topics).lower()
    for needle, label in KNOWN_FRAMEWORKS.items():
        if label not in stack and _has_token_match(combined, needle):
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


_LAYER_RULES: tuple[tuple[str, tuple[str, ...], str], ...] = (
    ("entry", ("web", "frontend", "client", "ui", "cli", "cmd", "pages", "views"), "前端 / 交互入口"),
    ("api", ("api", "routes", "routers", "controllers", "handlers", "endpoints", "graphql", "mcp"), "API 与路由层"),
    (
        "core",
        (
            "services",
            "service",
            "core",
            "engine",
            "agents",
            "agent",
            "rag",
            "workflow",
            "workflows",
            "plugins",
            "plugin",
            "workers",
            "worker",
            "scheduler",
            "crawler",
            "crawlers",
            "scraper",
            "auth",
            "rbac",
            "domain",
            "usecases",
            "internal",
            "pkg",
            "lib",
            "src",
            "app",
        ),
        "核心业务与引擎层",
    ),
    ("data", ("db", "database", "models", "model", "schemas", "storage", "repositories", "prisma", "migrations"), "数据与模型层"),
    ("infra", ("tests", "test", "__tests__", "docker", "deploy", "k8s", "charts", "scripts", "docs"), "测试与工程支撑"),
)


def _clean_mermaid_label(text: str, max_len: int = 44) -> str:
    cleaned = re.sub(r'["`<>[\]{}\r\n]+', " ", str(text or ""))
    cleaned = " ".join(cleaned.split())
    if len(cleaned) > max_len:
        cleaned = cleaned[: max_len - 1].rstrip() + "…"
    return cleaned or "Module"


def _resolve_tree_path(candidate: str, tree_paths: list[str]) -> str | None:
    clean = candidate.strip().strip("`'\"").lstrip("./")
    if not clean or not tree_paths:
        return None
    if clean in tree_paths:
        return clean
    if f"{clean}/" in tree_paths:
        return f"{clean}/"
    lower_map = {p.lower(): p for p in tree_paths}
    if clean.lower() in lower_map:
        return lower_map[clean.lower()]
    if f"{clean.lower()}/" in lower_map:
        return lower_map[f"{clean.lower()}/"]
    # Prefix match for directory hints
    clean_no_slash = clean.rstrip("/").lower()
    for path in tree_paths:
        if path.rstrip("/").lower() == clean_no_slash:
            return path
    return None


def build_heuristic_mermaid_diagram(
    repo: RepoMetadata,
    tech_stack: list[str],
    entry_points: list[str],
    key_dirs: list[str],
) -> tuple[str, dict[str, str]]:
    """Build a guaranteed-valid, clickable flowchart LR from real repository paths."""
    node_paths: dict[str, str] = {}
    layers: dict[str, list[tuple[str, str, str]]] = {
        "entry": [],
        "api": [],
        "core": [],
        "data": [],
        "infra": [],
    }
    used_paths: set[str] = set()
    node_idx = 0

    def _next_id(prefix: str) -> str:
        nonlocal node_idx
        node_idx += 1
        return f"{prefix}_{node_idx}"

    # 1. Place entry point files first if present
    for ep in entry_points[:2]:
        if ep in used_paths:
            continue
        low = ep.lower()
        if "docker" in low or "makefile" in low:
            continue
        nid = _next_id("N_ENT")
        layers["entry"].append((nid, f"入口 {ep}", ep))
        node_paths[nid] = ep
        used_paths.add(ep)

    # 2. Classify real directories and meaningful files into architectural layers
    dir_paths = [p for p in repo.tree_paths if p.endswith("/") and not p.startswith(".")]
    file_paths = [p for p in repo.tree_paths if not p.endswith("/") and not p.startswith(".")]
    non_core_ancestors = {"docs", "doc", "examples", "example", "samples", "demo", "tests", "test", "__tests__", "benchmarks", "fixtures"}
    doc_extensions = (".md", ".rst", ".txt", ".adoc", ".html", ".png", ".svg")

    def _classify_segment(path: str) -> tuple[str, str] | None:
        parts = [seg.lower() for seg in path.strip("/").split("/") if seg]
        if not parts:
            return None
        leaf = parts[-1]
        leaf_stem = leaf.rsplit(".", 1)[0]
        tokens = set(re.split(r"[-_.\s]+", leaf_stem))
        for layer_key, keywords, _ in _LAYER_RULES:
            if leaf_stem in keywords or (tokens & set(keywords)):
                # Skip subdirectories living under docs/examples/tests for functional layers
                if layer_key != "infra" and (set(parts[:-1]) & non_core_ancestors):
                    return None
                hint = DIR_MODULE_HINTS.get(leaf_stem)
                label = hint[0] if hint else leaf
                return layer_key, label
        return None

    # Prefer depth <= 2 directories for clean architecture overview
    for path in sorted(dir_paths, key=lambda p: (p.count("/"), len(p))):
        if path in used_paths:
            continue
        matched = _classify_segment(path)
        if not matched:
            continue
        layer_key, base_label = matched
        max_per_layer = 3 if layer_key == "core" else 2
        if len(layers[layer_key]) >= max_per_layer:
            continue
        nid = _next_id(f"N_{layer_key[:3].upper()}")
        layers[layer_key].append((nid, f"{base_label} ({path})", path))
        node_paths[nid] = path
        used_paths.add(path)

    # Check key data/model/config source files if data layer is empty
    if not layers["data"]:
        for fp in file_paths:
            if fp in used_paths:
                continue
            low = fp.lower()
            parts = low.split("/")
            if low.endswith(doc_extensions) or (set(parts[:-1]) & non_core_ancestors):
                continue
            if any(kw in low for kw in ("database", "models.", "schema", "store", "db.", "prisma", "sqlite")):
                nid = _next_id("N_DAT")
                layers["data"].append((nid, f"数据模型 ({fp})", fp))
                node_paths[nid] = fp
                used_paths.add(fp)
                if len(layers["data"]) >= 2:
                    break

    # Check infra files (Dockerfile / compose / workflows) if infra layer is empty
    if not layers["infra"]:
        for fp in repo.tree_paths:
            if fp in used_paths:
                continue
            low = fp.lower()
            if "dockerfile" in low or "docker-compose" in low or ".github/workflows" in low:
                nid = _next_id("N_INF")
                layers["infra"].append((nid, f"部署与 CI ({fp})", fp))
                node_paths[nid] = fp
                used_paths.add(fp)
                break

    # Fallback: populate core layer with remaining key_dirs or root source files
    if not layers["core"]:
        for kd in key_dirs[:3]:
            if kd not in used_paths:
                nid = _next_id("N_COR")
                layers["core"].append((nid, f"核心模块 ({kd})", kd))
                node_paths[nid] = kd
                used_paths.add(kd)
    if not any(layers.values()):
        for fp in file_paths[:4]:
            nid = _next_id("N_COR")
            layers["core"].append((nid, fp, fp))
            node_paths[nid] = fp
            used_paths.add(fp)

    lines: list[str] = ["flowchart LR"]
    repo_label = _clean_mermaid_label(repo.name or repo.full_name, 32)
    lines.append(f'  ROOT["{repo_label}"]')

    ordered_non_empty: list[tuple[str, str, list[tuple[str, str, str]]]] = []
    layer_titles = {k: title for k, _, title in _LAYER_RULES}
    for key in ("entry", "api", "core", "data", "infra"):
        nodes = layers[key]
        if nodes:
            ordered_non_empty.append((key, layer_titles[key], nodes))

    for key, title, nodes in ordered_non_empty:
        lines.append(f'  subgraph SG_{key.upper()}["{_clean_mermaid_label(title, 28)}"]')
        for nid, label, _ in nodes:
            lines.append(f'    {nid}["{_clean_mermaid_label(label, 42)}"]')
        lines.append("  end")

    # Connect ROOT -> first layer, then chain layers cleanly (entry -> api -> core -> data)
    flow_layers = [entry for entry in ordered_non_empty if entry[0] != "infra"]
    infra_layer = next((entry for entry in ordered_non_empty if entry[0] == "infra"), None)

    if flow_layers:
        for nid, _, _ in flow_layers[0][2]:
            lines.append(f"  ROOT --> {nid}")
        for idx in range(len(flow_layers) - 1):
            src_nodes = flow_layers[idx][2]
            dst_nodes = flow_layers[idx + 1][2]
            # Keep edge count crisp and readable
            for s_idx, (s_id, _, _) in enumerate(src_nodes):
                if len(src_nodes) == 1:
                    for d_id, _, _ in dst_nodes:
                        lines.append(f"  {s_id} --> {d_id}")
                else:
                    target_id = dst_nodes[min(s_idx, len(dst_nodes) - 1)][0]
                    lines.append(f"  {s_id} --> {target_id}")
        if infra_layer:
            anchor = flow_layers[-1][2][0][0]
            for i_id, _, _ in infra_layer[2]:
                lines.append(f"  {anchor} -.-> {i_id}")
    elif infra_layer:
        for i_id, _, _ in infra_layer[2]:
            lines.append(f"  ROOT --> {i_id}")
    else:
        stack_label = _clean_mermaid_label(", ".join(tech_stack[:3]) or "Source", 36)
        lines.append(f'  STACK["{stack_label}"]')
        lines.append("  ROOT --> STACK")

    return "\n".join(lines), node_paths


def sanitize_mermaid_diagram(
    raw_diagram: Any,
    raw_node_paths: Any,
    tree_paths: list[str],
    fallback_diagram: str,
    fallback_paths: dict[str, str],
) -> tuple[str, dict[str, str]]:
    """Validate and sanitize LLM-generated Mermaid diagram and bind node IDs to real repo paths."""
    if not isinstance(raw_diagram, str) or not raw_diagram.strip():
        return fallback_diagram, fallback_paths

    text = raw_diagram.strip()
    # Strip fenced markdown wrappers if present
    fence_match = re.match(r"^```(?:mermaid)?\s*\n([\s\S]*?)\n?```$", text, re.IGNORECASE)
    if fence_match:
        text = fence_match.group(1).strip()

    first_line = text.splitlines()[0].strip() if text.splitlines() else ""
    if not re.match(r"^(flowchart|graph)\s+(TD|TB|LR|RL|BT)\b", first_line):
        return fallback_diagram, fallback_paths

    if not any(arrow in text for arrow in ("-->", "---", "-.->", "==>")):
        return fallback_diagram, fallback_paths

    # Remove potentially unsafe directives (click/href/javascript)
    safe_lines: list[str] = []
    for line in text.splitlines():
        low = line.strip().lower()
        if low.startswith("click ") or "javascript:" in low or "<script" in low:
            continue
        safe_lines.append(line.rstrip())
    cleaned_diagram = "\n".join(safe_lines).strip()
    if len(safe_lines) < 2 or len(cleaned_diagram) > 3500:
        return fallback_diagram, fallback_paths

    validated_paths: dict[str, str] = {}
    if isinstance(raw_node_paths, dict):
        for raw_id, raw_path in raw_node_paths.items():
            nid = str(raw_id).strip()
            if not re.match(r"^[A-Za-z][A-Za-z0-9_-]{0,40}$", nid):
                continue
            if nid not in cleaned_diagram:
                continue
            resolved = _resolve_tree_path(str(raw_path or ""), tree_paths)
            if resolved:
                validated_paths[nid] = resolved

    return cleaned_diagram, validated_paths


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

    mermaid_diagram, diagram_node_paths = build_heuristic_mermaid_diagram(
        repo,
        tech_stack,
        entry_candidates,
        key_dirs,
    )

    return ArchitectureSummary(
        pattern=pattern,
        tech_stack=tech_stack,
        entry_points=entry_candidates,
        key_directories=key_dirs,
        strengths=strengths[:4],
        tradeoffs=tradeoffs[:4],
        mermaid_diagram=mermaid_diagram,
        diagram_node_paths=diagram_node_paths,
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
    skip_module_ancestors = {
        "tests", "test", "__tests__", "examples", "example", "samples", "demo",
        "docs", "doc", "fixtures", "benchmarks", "vendor", "node_modules",
    }
    for path in repo.tree_paths:
        if not path.endswith("/"):
            continue
        clean = path.rstrip("/")
        parts = [seg.lower() for seg in clean.split("/") if seg]
        if not parts:
            continue
        # Ignore hidden/dot directories (.github/workflows/, .vscode/, etc.)
        if any(seg.startswith(".") for seg in parts):
            continue
        # Ignore subdirectories nested inside docs/examples/tests/fixtures
        if len(parts) > 1 and (set(parts[:-1]) & skip_module_ancestors):
            continue
        segment = parts[-1]
        seg_tokens = {tok for tok in re.split(r"[-_.\s]+", segment) if tok}
        for hint_key, (mod_name, scenario, how_to) in DIR_MODULE_HINTS.items():
            if (segment == hint_key or hint_key in seg_tokens) and mod_name not in seen_names:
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
    if not is_llm_configured(config):
        return None, "未填写 LLM API Key，当前将使用内置本地规则引擎。"

    try:
        reply = await chat_completion(
            config,
            [{"role": "user", "content": "Reply with OK"}],
            temperature=0,
            max_tokens=32,
            timeout=18.0,
            retries=0,
        )
        return True, f"LLM 连接成功（模型 {config.llm_model}，返回：{reply[:24] or 'OK'}）"
    except LLMClientError as exc:
        if exc.status_code == 401:
            return False, "LLM 鉴权失败（HTTP 401），请检查 API Key 是否正确。"
        if exc.status_code == 404:
            return False, f"接口或模型不存在（HTTP 404），请检查 Base URL 与模型名「{config.llm_model}」。"
        if exc.status_code:
            return False, f"LLM 接口报错 {exc}"
        return False, f"无法连接 LLM 接口：{exc}"


def _format_external_health_line(health: HealthReport) -> str:
    ext = health.external
    if ext is None:
        return "无"
    parts: list[str] = []
    if ext.scorecard is not None:
        parts.append(f"OpenSSF Scorecard {ext.scorecard.score:.1f}/10")
    if ext.opendigger is not None:
        if ext.opendigger.openrank is not None:
            parts.append(f"OpenRank {ext.opendigger.openrank:.1f}")
        if ext.opendigger.bus_factor is not None:
            parts.append(f"Bus Factor {ext.opendigger.bus_factor}")
    return " | ".join(parts) if parts else "无"


def _format_code_graph_context(code_graph: CodeGraphSummary | None) -> str:
    if code_graph is None or not code_graph.nodes:
        return ""
    lines = [
        f"【AST 代码依赖图谱（{code_graph.parser_engine}，共解析 {code_graph.file_count} 文件 / {code_graph.symbol_count} 符号 / {code_graph.edge_count} 条依赖边）】",
    ]
    if code_graph.hub_files:
        lines.append("核心枢纽文件：" + "、".join(code_graph.hub_files[:6]))
    if code_graph.communities:
        comm_strs = [
            f"{c.name}({len(c.files)}文件, 独立度{c.cohesion_score}%, 核心符号: {', '.join(c.key_symbols[:4]) or '-'})"
            for c in code_graph.communities[:6]
        ]
        lines.append("模块社区边界：" + "；".join(comm_strs))
    if code_graph.edges:
        edge_strs = [f"{e.source} -> {e.target}" for e in code_graph.edges[:18]]
        lines.append("关键依赖边：\n" + "\n".join(f"  - {s}" for s in edge_strs))
    return "\n".join(lines)


async def analyze_repository(
    repo: RepoMetadata,
    health: HealthReport,
    requirement: str,
    config: RuntimeConfig,
) -> RepoAnalysis:
    """Analyze a repository using an OpenAI-compatible LLM if configured, else heuristic fallback."""
    if not is_llm_configured(config):
        return analyze_repo_heuristic(repo, health, requirement)

    tech_stack_hint = _detect_tech_stack(repo)
    manifests_snippet = "\n\n".join(
        f"### {fname}\n{content[:1200]}" for fname, content in list(repo.manifests.items())[:2]
    )
    tree_snippet = "\n".join(repo.tree_paths[:110])
    ext_line = _format_external_health_line(health)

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
    "tradeoffs": ["局限/取舍1", "局限/取舍2"],
    "mermaid_diagram": "标准 Mermaid flowchart LR 代码（不要包含 markdown 代码块围栏，5-9个节点，节点ID用简洁英文如 N_API，标签用双引号包裹不含HTML标签，不要使用 click 指令）",
    "diagram_node_paths": {
      "N_API": "目录树中真实存在的目录或文件路径（例如 app/api/ 或 app/main.py）"
    }
  },
  "adoption_risks": ["采用或参考时的潜在风险与注意事项，如协议、复杂度、维护状态、安全评分等"]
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
- 外部权威安全与生态指标：{ext_line}

【目录结构（节选）】
{tree_snippet or '无'}

【依赖/配置文件（节选）】
{manifests_snippet or '无'}

【README（节选）】
{repo.readme_excerpt[:6500] or '无'}
"""

    fallback_reason = ""
    try:
        content = await chat_completion(
            config,
            [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            temperature=0.2,
            timeout=45.0,
            retries=1,
        )
        parsed = extract_json_object(content)
        if isinstance(parsed, dict):
            return _coerce_llm_analysis(parsed, repo, health, requirement)
        fallback_reason = "LLM 未返回有效 JSON 结构，已降级为本地规则分析"
    except LLMClientError as exc:
        if exc.status_code:
            fallback_reason = f"LLM 接口返回 HTTP {exc.status_code}，已自动降级为本地规则分析"
        elif exc.is_timeout:
            fallback_reason = "LLM 请求超时，已自动降级为本地规则分析"
        else:
            fallback_reason = f"LLM 调用异常（{exc}），已自动降级为本地规则分析"

    return analyze_repo_heuristic(repo, health, requirement, fallback_reason=fallback_reason)


async def answer_repo_question(
    repo: RepoMetadata,
    health: HealthReport,
    analysis: RepoAnalysis,
    question: str,
    file_snippets: dict[str, str],
    config: RuntimeConfig,
    *,
    code_graph: CodeGraphSummary | None = None,
) -> RepoAskResponse:
    """Answer a deep follow-up question about a repository using metadata, README, code graph, and fetched source files."""
    referenced = list(file_snippets.keys())
    graph_context = _format_code_graph_context(code_graph)

    if is_llm_configured(config):
        files_block = "\n\n".join(
            f"### 源码文件：{path}\n```\n{content[:4500]}\n```"
            for path, content in file_snippets.items()
        )
        system_prompt = (
            "你是一位资深系统架构师，正在帮开发者深入解读一个 GitHub 开源项目以便借鉴其业务模块或做二次开发。"
            "请结合仓库结构、AST 代码依赖图谱、README 以及用户选中的源码文件内容，用清晰、务实的中文直接回答问题。"
            "回答时尽量引用具体的文件路径、类/函数符号、模块边界与依赖关系，避免空泛套话。"
        )
        user_prompt = f"""【目标仓库】{repo.full_name}（{repo.description}）
【技术栈】{', '.join(analysis.architecture.tech_stack)}
【架构模式】{analysis.architecture.pattern}
【健康度】{health.total_score}/100（协议：{health.license_type}）

【目录树（节选）】
{chr(10).join(repo.tree_paths[:100])}

{graph_context}

【README（节选）】
{repo.readme_excerpt[:4000]}

{files_block}

【开发者追问】
{question}
"""
        try:
            answer_text = await chat_completion(
                config,
                [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
                temperature=0.25,
                timeout=45.0,
                retries=1,
            )
            if answer_text:
                return RepoAskResponse(
                    full_name=repo.full_name,
                    question=question,
                    answer=answer_text,
                    referenced_files=referenced,
                    analysis_mode="llm",
                )
            fallback_reason = "LLM 返回内容为空，已切回本地结构化检索回答"
        except LLMClientError as exc:
            if exc.status_code:
                fallback_reason = f"LLM 调用失败（HTTP {exc.status_code}），已切回本地结构化检索回答"
            elif exc.is_timeout:
                fallback_reason = "LLM 追问超时，已切回本地结构化检索回答"
            else:
                fallback_reason = f"LLM 连接异常（{exc}），已切回本地结构化检索回答"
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
    if code_graph is not None and code_graph.nodes:
        matched_nodes = [
            n
            for n in code_graph.nodes
            if any(
                t in n.file_path.lower() or any(t in sym.name.lower() for sym in n.symbols)
                for t in q_terms
            )
        ][:4]
        if matched_nodes:
            graph_hits = []
            for n in matched_nodes:
                syms = ", ".join(s.name for s in n.symbols[:4]) or "无显式符号"
                deps = [e.target for e in code_graph.edges if e.source == n.file_path][:3]
                dep_txt = f"；依赖 {', '.join(f'`{d}`' for d in deps)}" if deps else ""
                graph_hits.append(f"`{n.file_path}`（符号：{syms}{dep_txt}）")
            answer_parts.append("- **代码图谱命中的符号与依赖**：" + "；".join(graph_hits))
        elif code_graph.hub_files:
            answer_parts.append(
                "- **代码图谱识别的核心枢纽文件**：" + "、".join(f"`{f}`" for f in code_graph.hub_files[:4])
            )
    if snippet_hits:
        answer_parts.append("- **选中源码分析**：\n" + "\n".join(snippet_hits))
    else:
        modules_hint = "；".join(
            f"{m.name}（{m.path_hint or '核心目录'}：{m.how_to_reference}）"
            for m in analysis.reusable_modules[:3]
        )
        answer_parts.append(f"- **建议优先阅读的模块**：{modules_hint}")
    answer_parts.append(
        "- **提示**：当前处于本地规则模式。你可以在「技术栈与源码浏览」标签中构建代码图谱、点选核心源码文件并配置 LLM Key，即可获得结合真实代码的深度回答。"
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
    mermaid_diagram, diagram_node_paths = sanitize_mermaid_diagram(
        arch_raw.get("mermaid_diagram"),
        arch_raw.get("diagram_node_paths"),
        repo.tree_paths,
        fallback.architecture.mermaid_diagram,
        fallback.architecture.diagram_node_paths,
    )
    architecture = ArchitectureSummary(
        pattern=str(arch_raw.get("pattern") or fallback.architecture.pattern),
        tech_stack=[str(x) for x in (arch_raw.get("tech_stack") or fallback.architecture.tech_stack)][:12],
        entry_points=[str(x) for x in (arch_raw.get("entry_points") or fallback.architecture.entry_points)][:6],
        key_directories=[str(x) for x in (arch_raw.get("key_directories") or fallback.architecture.key_directories)][:10],
        strengths=[str(x) for x in (arch_raw.get("strengths") or fallback.architecture.strengths)][:5],
        tradeoffs=[str(x) for x in (arch_raw.get("tradeoffs") or fallback.architecture.tradeoffs)][:5],
        mermaid_diagram=mermaid_diagram,
        diagram_node_paths=diagram_node_paths,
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
