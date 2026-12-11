from __future__ import annotations

import math
from datetime import datetime, timezone

from app.models import ExternalHealthMetrics, HealthReport, HealthSubScores, RepoMetadata

PERMISSIVE_LICENSES = {
    "MIT",
    "Apache-2.0",
    "BSD-2-Clause",
    "BSD-3-Clause",
    "ISC",
    "Unlicense",
    "CC0-1.0",
    "0BSD",
    "MPL-2.0",
    "Zlib",
}

COPYLEFT_LICENSES = {
    "GPL-2.0",
    "GPL-3.0",
    "AGPL-3.0",
    "LGPL-2.1",
    "LGPL-3.0",
    "SSPL-1.0",
    "BSL-1.1",
}


def _parse_iso(ts: str) -> datetime | None:
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return None


def evaluate_health(
    repo: RepoMetadata,
    external: ExternalHealthMetrics | None = None,
) -> HealthReport:
    now = datetime.now(timezone.utc)
    signals: list[str] = []
    warnings: list[str] = []

    pushed_dt = _parse_iso(repo.pushed_at) or _parse_iso(repo.updated_at)
    created_dt = _parse_iso(repo.created_at)

    days_since_push: int | None = None
    if pushed_dt:
        days_since_push = max(0, (now - pushed_dt).days)

    months_alive = 1.0
    if created_dt:
        months_alive = max(1.0, (now - created_dt).days / 30.0)
    stars_per_month = round(repo.stars / months_alive, 1)

    # 1. Activity score (0-25)
    activity = 0
    if days_since_push is not None:
        if days_since_push <= 14:
            activity += 16
            signals.append(f"近期活跃（{days_since_push} 天前有代码更新）")
        elif days_since_push <= 60:
            activity += 13
            signals.append(f"保持更新（{days_since_push} 天前更新）")
        elif days_since_push <= 180:
            activity += 9
        elif days_since_push <= 365:
            activity += 5
            warnings.append(f"超过 {days_since_push} 天未更新，需确认是否仍在维护")
        else:
            activity += 1
            warnings.append(f"超过 1 年（{days_since_push} 天）未有代码提交")

    if repo.recent_commits_30d >= 10:
        activity += 6
        signals.append(f"近 30 天有 {repo.recent_commits_30d}+ 次提交")
    elif repo.recent_commits_30d >= 3:
        activity += 4
    elif repo.recent_commits_30d >= 1:
        activity += 2

    if repo.releases_count >= 3:
        activity += 3
        if repo.latest_release:
            signals.append(f"有规范发版记录（最新 {repo.latest_release}）")
    elif repo.releases_count >= 1:
        activity += 2

    if repo.is_archived:
        activity = min(activity, 3)
        warnings.append("仓库已被归档（Archived），官方不再维护")

    activity = max(0, min(25, activity))

    # 2. Community traction score (0-25)
    star_score = min(15, int(math.log10(max(repo.stars, 1) + 1) * 4.2))
    fork_score = min(5, int(math.log10(max(repo.forks, 1) + 1) * 2.0))
    velocity_score = 0
    if stars_per_month >= 200:
        velocity_score = 5
        signals.append(f"社区热度增长迅猛（月均约 +{int(stars_per_month)} Stars）")
    elif stars_per_month >= 50:
        velocity_score = 4
    elif stars_per_month >= 15:
        velocity_score = 3
    elif stars_per_month >= 4:
        velocity_score = 2
    elif stars_per_month >= 1:
        velocity_score = 1

    community = star_score + fork_score + velocity_score
    if repo.stars >= 5000:
        signals.append(f"高人气开源项目（{repo.stars:,} Stars / {repo.forks:,} Forks）")

    # 3. Maintenance & engineering signals (0-25)
    maintenance = 12 if not repo.is_archived else 2
    tree_lower = [p.lower() for p in repo.tree_paths]
    has_tests = any(
        "test" in p or "spec" in p or "__tests__" in p or p.endswith("_test.go")
        for p in tree_lower
    )
    has_ci = any(".github/workflows" in p or ".gitlab-ci" in p or "circleci" in p for p in tree_lower)
    has_docker = any("dockerfile" in p or "docker-compose" in p for p in tree_lower)

    if has_tests:
        maintenance += 5
        signals.append("包含自动化测试目录/用例")
    else:
        warnings.append("根目录未明显检测到测试套件")

    if has_ci:
        maintenance += 4
        signals.append("配置了 CI/CD 工作流")

    if has_docker:
        maintenance += 2
        signals.append("支持 Docker 容器化部署")

    if repo.stars >= 100 and repo.open_issues > 0:
        issue_ratio = repo.open_issues / max(repo.stars, 1)
        if issue_ratio <= 0.08:
            maintenance += 2
        elif issue_ratio > 0.25:
            maintenance -= 3
            warnings.append(f"未关闭 Issue 比例偏高（{repo.open_issues} 个）")

    if repo.is_fork:
        maintenance -= 4
        warnings.append("该仓库为 Fork 项目，建议同步确认上游原仓库")

    # 4. Governance, docs & license (0-25)
    governance = 0
    spdx = (repo.license_spdx or "").strip()
    license_label = spdx or repo.license_name or "未声明"
    commercial_friendly: bool | None = None

    if spdx in PERMISSIVE_LICENSES:
        governance += 11
        commercial_friendly = True
        signals.append(f"{spdx} 开源协议，商用与二次开发友好")
    elif spdx in COPYLEFT_LICENSES or "GPL" in spdx.upper():
        governance += 7
        commercial_friendly = False
        warnings.append(f"{license_label} 协议具传染性或限制条款，商用前需合规评估")
    elif spdx and spdx.upper() != "NOASSERTION":
        governance += 8
        commercial_friendly = None
    else:
        governance += 2
        commercial_friendly = False
        warnings.append("未明确声明开源许可证（License），直接复用存在版权风险")

    readme_len = len(repo.readme_excerpt.strip())
    if readme_len >= 1500:
        governance += 8
        signals.append("README 文档较为详尽")
    elif readme_len >= 400:
        governance += 5
    elif readme_len > 0:
        governance += 2
    else:
        warnings.append("缺少 README 文档或内容极少")

    if repo.description:
        governance += 2
    if repo.topics:
        governance += 2
    if repo.homepage:
        governance += 2

    # 5. Zero-quota external authority signals (OpenSSF Scorecard + OpenDigger)
    if external is not None:
        sc = external.scorecard
        if sc is not None:
            if sc.score >= 7.0:
                maintenance += 2
                governance += 1
                signals.append(f"OpenSSF Scorecard 安全评分优秀（{sc.score:.1f}/10）")
            elif sc.score >= 5.5:
                signals.append(f"OpenSSF Scorecard 安全评分 {sc.score:.1f}/10")
            elif sc.score < 4.5:
                maintenance -= 2
                warnings.append(f"OpenSSF Scorecard 安全分偏低（{sc.score:.1f}/10），需核查供应链安全与分支保护")

            check_map = {c.name: c.score for c in sc.checks}
            if check_map.get("Vulnerabilities") == 0:
                warnings.append("OpenSSF 检测到存在未修复的已知安全漏洞（Vulnerabilities=0）")
            if check_map.get("Dangerous-Workflow") == 0:
                warnings.append("OpenSSF 告警：CI 工作流存在高风险脚本模式（Dangerous-Workflow=0）")

        od = external.opendigger
        if od is not None:
            if od.openrank is not None:
                if od.openrank >= 25.0:
                    community += 2
                    signals.append(f"OpenDigger OpenRank 影响力突出（{od.openrank:.1f}）")
                elif od.openrank >= 5.0:
                    community += 1
                    signals.append(f"OpenDigger OpenRank 活跃度 {od.openrank:.1f}")
            if od.bus_factor is not None:
                if od.bus_factor >= 5:
                    maintenance += 2
                    signals.append(f"巴士系数健康（Bus Factor={od.bus_factor}），无单人维护依赖")
                elif od.bus_factor <= 2:
                    maintenance -= 2
                    warnings.append(f"巴士系数偏低（Bus Factor={od.bus_factor}），存在单点维护风险")

    community = max(0, min(25, community))
    maintenance = max(0, min(25, maintenance))
    governance = max(0, min(25, governance))

    total = activity + community + maintenance + governance
    if total >= 80:
        grade = "优秀"
    elif total >= 62:
        grade = "良好"
    elif total >= 45:
        grade = "一般"
    else:
        grade = "需谨慎"

    return HealthReport(
        total_score=total,
        grade=grade,
        sub_scores=HealthSubScores(
            activity=activity,
            community=community,
            maintenance=maintenance,
            governance=governance,
        ),
        days_since_push=days_since_push,
        stars_per_month=stars_per_month,
        license_type=license_label,
        commercial_friendly=commercial_friendly,
        signals=signals[:8],
        warnings=warnings[:6],
        external=external,
    )
