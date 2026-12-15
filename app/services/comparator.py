from __future__ import annotations

import csv
import io
import json
import uuid
from typing import Any

from app.database import utc_now_iso
from app.models import AnalyzedRepo, ComparisonReport, ComparisonRow, RuntimeConfig
from app.services.llm_client import (
    LLMClientError,
    chat_completion,
    extract_json_object,
    is_llm_configured,
)


def _sanitize_csv_cell(value: Any) -> Any:
    """Prevent Excel/Sheets CSV formula injection on untrusted repo text."""
    if not isinstance(value, str):
        return value
    if value and value[0] in {"=", "+", "-", "@", "\t", "\r"}:
        # Keep pure negative numbers untouched
        if value[0] == "-" and value[1:].replace(".", "", 1).isdigit():
            return value
        return "'" + value
    return value


def _escape_md_cell(text: str) -> str:
    return text.replace("|", "\\|").replace("\r\n", " ").replace("\n", " ").strip()


def _format_external_cell(r: AnalyzedRepo) -> str:
    ext = r.health.external
    if ext is None:
        return "-"
    parts: list[str] = []
    if ext.scorecard is not None:
        parts.append(f"Scorecard {ext.scorecard.score:.1f}/10")
    if ext.opendigger is not None:
        if ext.opendigger.openrank is not None:
            parts.append(f"OpenRank {ext.opendigger.openrank:.1f}")
        if ext.opendigger.bus_factor is not None:
            parts.append(f"Bus Factor {ext.opendigger.bus_factor}")
    return " · ".join(parts) if parts else "-"


def _build_base_matrix(repos: list[AnalyzedRepo]) -> list[ComparisonRow]:
    rows = [
        ComparisonRow(
            dimension="需求匹配度 & 定位",
            values={
                r.repo.full_name: f"{r.analysis.match_score}/100 · {r.analysis.reference_type}"
                for r in repos
            },
        ),
        ComparisonRow(
            dimension="一句话定位",
            values={r.repo.full_name: r.analysis.one_liner for r in repos},
        ),
        ComparisonRow(
            dimension="核心可复用模块",
            values={
                r.repo.full_name: " / ".join(m.name for m in r.analysis.reusable_modules[:3]) or "见详情"
                for r in repos
            },
        ),
        ComparisonRow(
            dimension="架构模式",
            values={r.repo.full_name: r.analysis.architecture.pattern for r in repos},
        ),
        ComparisonRow(
            dimension="主要技术栈",
            values={
                r.repo.full_name: ", ".join(r.analysis.architecture.tech_stack[:5]) or r.repo.language or "未知"
                for r in repos
            },
        ),
        ComparisonRow(
            dimension="项目健康度",
            values={
                r.repo.full_name: f"{r.health.total_score}/100（{r.health.grade}）"
                for r in repos
            },
        ),
        ComparisonRow(
            dimension="社区规模与活跃度",
            values={
                r.repo.full_name: (
                    f"★ {r.repo.stars:,} · Forks {r.repo.forks:,} · "
                    + (
                        f"{r.health.days_since_push}天前更新"
                        if r.health.days_since_push is not None
                        else "更新时间未知"
                    )
                )
                for r in repos
            },
        ),
        ComparisonRow(
            dimension="开源协议",
            values={
                r.repo.full_name: (
                    f"{r.health.license_type}"
                    + ("（商用友好）" if r.health.commercial_friendly is True else "（需评估）" if r.health.commercial_friendly is False else "")
                )
                for r in repos
            },
        ),
        ComparisonRow(
            dimension="架构优势",
            values={
                r.repo.full_name: "；".join(r.analysis.architecture.strengths[:2]) or "-"
                for r in repos
            },
        ),
        ComparisonRow(
            dimension="主要局限/风险",
            values={
                r.repo.full_name: "；".join(
                    (r.analysis.adoption_risks or r.analysis.architecture.tradeoffs)[:2]
                )
                or "-"
                for r in repos
            },
        ),
    ]
    if any(r.health.external and (r.health.external.scorecard or r.health.external.opendigger) for r in repos):
        rows.insert(
            6,
            ComparisonRow(
                dimension="权威安全与生态指标",
                values={r.repo.full_name: _format_external_cell(r) for r in repos},
            ),
        )
    return rows


def _build_heuristic_synthesis(repos: list[AnalyzedRepo], requirement: str) -> tuple[str, dict[str, str]]:
    by_match = sorted(repos, key=lambda r: (r.analysis.match_score, r.health.total_score), reverse=True)
    by_health = sorted(repos, key=lambda r: (r.health.total_score, r.repo.stars), reverse=True)
    by_stars = sorted(repos, key=lambda r: r.repo.stars, reverse=True)

    best_match = by_match[0]
    best_health = by_health[0]
    most_popular = by_stars[0]

    best_for: dict[str, str] = {}
    for item in repos:
        if item.repo.full_name == best_match.repo.full_name:
            best_for[item.repo.full_name] = f"最贴合当前需求（匹配 {item.analysis.match_score} 分），适合优先作为{item.analysis.reference_type}"
        elif item.repo.full_name == best_health.repo.full_name:
            best_for[item.repo.full_name] = f"工程质量与活跃度领先（健康度 {item.health.total_score} 分），适合参考工程实践"
        elif item.repo.full_name == most_popular.repo.full_name:
            best_for[item.repo.full_name] = f"社区生态最成熟（★ {item.repo.stars:,}），适合调研主流方案与踩坑经验"
        else:
            mod = item.analysis.reusable_modules[0].name if item.analysis.reusable_modules else "局部实现"
            best_for[item.repo.full_name] = f"适合针对性借鉴「{mod}」与{item.analysis.architecture.pattern}"

    req_label = f"针对需求「{requirement}」，" if requirement else ""
    recommendation = (
        f"{req_label}综合对比 {len(repos)} 个候选项目："
        f"优先推荐重点研究 **{best_match.repo.full_name}**（需求匹配度 {best_match.analysis.match_score}/100，定位为{best_match.analysis.reference_type}）；"
        f"若看重长期维护与工程规范，可重点参考 **{best_health.repo.full_name}**（健康度 {best_health.health.total_score}/100，协议 {best_health.health.license_type}）。"
    )
    return recommendation, best_for


async def generate_comparison(
    repos: list[AnalyzedRepo],
    requirement: str,
    config: RuntimeConfig,
) -> ComparisonReport:
    matrix = _build_base_matrix(repos)
    recommendation, best_for = _build_heuristic_synthesis(repos, requirement)
    mode = "heuristic"
    fallback_reason = ""

    if is_llm_configured(config):
        summary_payload = [
            {
                "full_name": r.repo.full_name,
                "stars": r.repo.stars,
                "license": r.health.license_type,
                "health_score": r.health.total_score,
                "match_score": r.analysis.match_score,
                "reference_type": r.analysis.reference_type,
                "one_liner": r.analysis.one_liner,
                "core_features": r.analysis.core_features[:5],
                "reusable_modules": [m.model_dump() for m in r.analysis.reusable_modules[:3]],
                "architecture": r.analysis.architecture.model_dump(),
                "risks": r.analysis.adoption_risks[:3],
            }
            for r in repos
        ]

        system_prompt = """你是一位资深技术架构师，正在为研发团队做开源项目横向选型与参考对比。
请根据多个候选项目的结构化分析结果，给出精炼、可落地的对比结论。
严格返回 JSON：
{
  "recommendation": "3-4句总结性选型建议，指出如果直接落地选谁、如果拆解参考模块选谁、各自核心差异是什么",
  "best_for": {
    "owner/repo1": "一句话说明该项目最适合的场景/借鉴点",
    "owner/repo2": "一句话说明该项目最适合的场景/借鉴点"
  },
  "extra_rows": [
    {
      "dimension": "二次开发/借鉴成本",
      "values": {"owner/repo1": "...", "owner/repo2": "..."}
    },
    {
      "dimension": "差异化亮点",
      "values": {"owner/repo1": "...", "owner/repo2": "..."}
    }
  ]
}"""

        user_prompt = (
            f"用户需求：{requirement or '通用开源技术选型与架构参考'}\n\n"
            f"候选项目分析数据：\n{json.dumps(summary_payload, ensure_ascii=False, indent=2)}"
        )

        try:
            content = await chat_completion(
                config,
                [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
                temperature=0.25,
                timeout=45.0,
                retries=1,
            )
            parsed = extract_json_object(content)
            if isinstance(parsed, dict):
                if parsed.get("recommendation"):
                    recommendation = str(parsed["recommendation"])
                if isinstance(parsed.get("best_for"), dict):
                    for r in repos:
                        if r.repo.full_name in parsed["best_for"]:
                            best_for[r.repo.full_name] = str(parsed["best_for"][r.repo.full_name])
                for row in parsed.get("extra_rows") or []:
                    if isinstance(row, dict) and row.get("dimension") and isinstance(row.get("values"), dict):
                        matrix.append(
                            ComparisonRow(
                                dimension=str(row["dimension"]),
                                values={
                                    r.repo.full_name: str(row["values"].get(r.repo.full_name, "-"))
                                    for r in repos
                                },
                            )
                        )
                mode = "llm"
            else:
                fallback_reason = "LLM 对比返回格式异常，已使用结构化规则对比"
        except LLMClientError as exc:
            if exc.status_code:
                fallback_reason = f"LLM 对比调用失败（HTTP {exc.status_code}），已使用结构化规则对比"
            elif exc.is_timeout:
                fallback_reason = "LLM 对比请求超时，已使用结构化规则对比"
            else:
                fallback_reason = f"LLM 对比连接异常（{exc}），已使用结构化规则对比"

    return ComparisonReport(
        id=uuid.uuid4().hex[:12],
        requirement=requirement,
        repo_full_names=[r.repo.full_name for r in repos],
        recommendation=recommendation,
        best_for=best_for,
        matrix=matrix,
        repos=repos,
        analysis_mode=mode,
        fallback_reason=fallback_reason,
        created_at=utc_now_iso(),
    )


def render_repo_markdown(item: AnalyzedRepo) -> str:
    r = item.repo
    h = item.health
    a = item.analysis
    lines = [
        f"# {r.full_name} — 开源项目调研报告",
        "",
        f"- **仓库地址**: {r.html_url}",
        f"- **调研需求**: {item.requirement or '综合评估'}",
        f"- **需求匹配度**: `{a.match_score}/100`（定位：**{a.reference_type}**）",
        f"- **项目健康度**: `{h.total_score}/100`（{h.grade}）",
        f"- **核心指标**: ★ {r.stars:,} | Forks {r.forks:,} | Open Issues {r.open_issues:,} | License: {h.license_type}",
        f"- **一句话概括**: {a.one_liner}",
        "",
        "## 1. 需求匹配分析",
        a.match_summary,
        "",
        "## 2. 核心功能清单",
        *[f"- {feat}" for feat in a.core_features],
        "",
        "## 3. 可复用业务模块与借鉴建议",
    ]
    for mod in a.reusable_modules:
        path_part = f" (`{mod.path_hint}`)" if mod.path_hint else ""
        lines.append(f"- **{mod.name}**{path_part}")
        lines.append(f"  - 业务场景：{mod.business_scenario}")
        lines.append(f"  - 借鉴方式：{mod.how_to_reference}")

    lines.extend(
        [
            "",
            "## 4. 技术栈与架构设计",
            f"- **架构模式**: {a.architecture.pattern}",
            f"- **技术栈**: {', '.join(a.architecture.tech_stack) or '未知'}",
            f"- **核心目录**: {', '.join(a.architecture.key_directories) or '无'}",
            f"- **关键入口**: {', '.join(a.architecture.entry_points) or '无'}",
            "- **架构亮点**:",
            *[f"  - {s}" for s in a.architecture.strengths],
            "- **架构取舍**:",
            *[f"  - {t}" for t in a.architecture.tradeoffs],
        ]
    )
    if a.architecture.mermaid_diagram:
        lines.extend(
            [
                "",
                "### 系统架构图",
                "```mermaid",
                a.architecture.mermaid_diagram,
                "```",
            ]
        )

    lines.extend(
        [
            "",
            "## 5. 健康度与风险评估",
            f"- 活跃度 `{h.sub_scores.activity}/25` | 社区 `{h.sub_scores.community}/25` | 维护 `{h.sub_scores.maintenance}/25` | 工程治理 `{h.sub_scores.governance}/25`",
        ]
    )
    if h.external is not None:
        if h.external.scorecard is not None:
            sc = h.external.scorecard
            lines.append(f"- **OpenSSF Scorecard**: `{sc.score:.1f}/10`（检测日期：{sc.date or '-'}）")
        if h.external.opendigger is not None:
            od = h.external.opendigger
            od_parts = []
            if od.openrank is not None:
                od_parts.append(f"OpenRank `{od.openrank:.1f}`")
            if od.bus_factor is not None:
                od_parts.append(f"Bus Factor `{od.bus_factor}`")
            if od_parts:
                lines.append(f"- **OpenDigger 生态指标**: {' | '.join(od_parts)}（{od.latest_month or '最新'}）")

    lines.extend(
        [
            *[f"- [优势] {s}" for s in h.signals],
            *[f"- [风险] {w}" for w in a.adoption_risks],
        ]
    )
    if item.user_note or item.user_tags:
        lines.extend(["", "## 6. 个人调研笔记"])
        if item.user_tags:
            lines.append(f"- **标签**: {', '.join(item.user_tags)}")
        if item.user_note:
            lines.append(item.user_note)
    return "\n".join(lines) + "\n"


def render_comparison_markdown(report: ComparisonReport) -> str:
    names = report.repo_full_names
    header = "| 对比维度 | " + " | ".join(_escape_md_cell(n) for n in names) + " |"
    sep = "| --- | " + " | ".join(["---"] * len(names)) + " |"
    rows = []
    for row in report.matrix:
        vals = [_escape_md_cell(row.values.get(name, "-")) for name in names]
        rows.append(f"| **{_escape_md_cell(row.dimension)}** | " + " | ".join(vals) + " |")

    lines = [
        "# 开源项目横向对比报告",
        "",
        f"- **对比需求**: {report.requirement or '多项目综合对比'}",
        f"- **分析模式**: {report.analysis_mode}",
        "",
        "## 综合选型建议",
        report.recommendation,
        "",
        "## 各项目最适用场景",
        *[f"- **{name}**: {desc}" for name, desc in report.best_for.items()],
        "",
        "## 横向对比矩阵",
        header,
        sep,
        *rows,
    ]
    return "\n".join(lines) + "\n"


def render_batch_csv(items: list[AnalyzedRepo]) -> str:
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(
        [
            "仓库",
            "URL",
            "匹配度",
            "推荐定位",
            "健康度",
            "健康等级",
            "OpenSSF Scorecard",
            "OpenDigger Bus Factor",
            "Stars",
            "Forks",
            "主语言",
            "开源协议",
            "架构模式",
            "技术栈",
            "可复用模块",
            "一句话定位",
            "匹配说明",
        ]
    )
    for item in items:
        ext = item.health.external
        scorecard_val = f"{ext.scorecard.score:.1f}/10" if (ext and ext.scorecard is not None) else ""
        bus_factor_val = (
            ext.opendigger.bus_factor
            if (ext and ext.opendigger is not None and ext.opendigger.bus_factor is not None)
            else ""
        )
        row = [
            item.repo.full_name,
            item.repo.html_url,
            item.analysis.match_score,
            item.analysis.reference_type,
            item.health.total_score,
            item.health.grade,
            scorecard_val,
            bus_factor_val,
            item.repo.stars,
            item.repo.forks,
            item.repo.language,
            item.health.license_type,
            item.analysis.architecture.pattern,
            ", ".join(item.analysis.architecture.tech_stack),
            " / ".join(m.name for m in item.analysis.reusable_modules),
            item.analysis.one_liner,
            item.analysis.match_summary,
        ]
        writer.writerow([_sanitize_csv_cell(col) for col in row])
    return buf.getvalue()


def render_batch_markdown(requirement: str, items: list[AnalyzedRepo]) -> str:
    lines = [
        "# GitHub 开源项目调研汇总报告",
        "",
        f"- **调研需求**: {requirement or '多项目调研'}",
        f"- **候选数量**: {len(items)} 个",
        "",
        "| 排名 | 仓库 | 匹配度 | 定位 | 健康度 | 安全与生态 | Stars | 协议 | 架构模式 | 可复用模块 |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for idx, it in enumerate(items, 1):
        mods = _escape_md_cell(" / ".join(m.name for m in it.analysis.reusable_modules[:2]) or "-")
        ext_cell = _escape_md_cell(_format_external_cell(it))
        lines.append(
            f"| {idx} | [{_escape_md_cell(it.repo.full_name)}]({it.repo.html_url}) | {it.analysis.match_score} | "
            f"{_escape_md_cell(it.analysis.reference_type)} | {it.health.total_score} ({_escape_md_cell(it.health.grade)}) | "
            f"{ext_cell} | {it.repo.stars:,} | {_escape_md_cell(it.health.license_type)} | {_escape_md_cell(it.analysis.architecture.pattern)} | {mods} |"
        )
    lines.append("")
    for idx, it in enumerate(items, 1):
        lines.extend(
            [
                f"## {idx}. {it.repo.full_name}",
                f"> {it.analysis.one_liner}",
                "",
                it.analysis.match_summary,
                "",
                "- **可借鉴模块**："
                + "；".join(
                    f"**{m.name}** (`{m.path_hint or '/'}`) — {m.how_to_reference}"
                    for m in it.analysis.reusable_modules
                ),
                "",
            ]
        )
    return "\n".join(lines)
