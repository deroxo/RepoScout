from __future__ import annotations

import asyncio
import re
from typing import Any
from urllib.parse import quote

import httpx

from app.database import utc_now_iso
from app.models import (
    ExternalHealthMetrics,
    OpenDiggerPoint,
    OpenDiggerSummary,
    ScorecardCheck,
    ScorecardSummary,
)

SCORECARD_API_BASE = "https://api.securityscorecards.dev/projects/github.com"
SCORECARD_VIEWER_BASE = "https://scorecard.dev/viewer/?uri=github.com"
OPENDIGGER_BASE = "https://oss.open-digger.cn/github"

_MONTH_KEY_RE = re.compile(r"^\d{4}-\d{2}$")

_PRIORITY_SCORECARD_CHECKS = (
    "Maintained",
    "Vulnerabilities",
    "Code-Review",
    "Branch-Protection",
    "Security-Policy",
    "Dependency-Update-Tool",
    "Dangerous-Workflow",
    "Pinned-Dependencies",
    "Token-Permissions",
    "Signed-Releases",
    "License",
)


def parse_scorecard_payload(full_name: str, data: dict[str, Any]) -> ScorecardSummary | None:
    """Parse an OpenSSF Scorecard REST API response payload."""
    if not isinstance(data, dict):
        return None
    raw_score = data.get("score")
    if raw_score is None:
        return None
    try:
        score = round(float(raw_score), 1)
    except (TypeError, ValueError):
        return None
    if score < 0:
        return None

    raw_checks = data.get("checks") or []
    priority_rank = {name: idx for idx, name in enumerate(_PRIORITY_SCORECARD_CHECKS)}
    parsed_checks: list[ScorecardCheck] = []
    for item in raw_checks:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        if not name:
            continue
        try:
            chk_score = int(item.get("score", -1))
        except (TypeError, ValueError):
            continue
        if chk_score < 0:
            continue
        reason = str(item.get("reason") or "").strip()[:140]
        parsed_checks.append(ScorecardCheck(name=name, score=chk_score, reason=reason))

    parsed_checks.sort(key=lambda c: (priority_rank.get(c.name, 99), c.name))

    date_raw = str(data.get("date") or "").strip()
    date_short = date_raw[:10] if len(date_raw) >= 10 else date_raw
    owner, _, repo = full_name.partition("/")
    viewer_url = f"{SCORECARD_VIEWER_BASE}/{quote(owner)}/{quote(repo)}" if repo else ""

    return ScorecardSummary(
        score=score,
        date=date_short,
        checks=parsed_checks[:8],
        source_url=viewer_url,
    )


def _extract_monthly_series(data: Any, *, max_months: int = 6) -> list[OpenDiggerPoint]:
    if not isinstance(data, dict):
        return []
    monthly: list[tuple[str, float]] = []
    for key, val in data.items():
        if not isinstance(key, str) or not _MONTH_KEY_RE.match(key):
            continue
        try:
            num = float(val)
        except (TypeError, ValueError):
            continue
        monthly.append((key, round(num, 2)))
    monthly.sort(key=lambda pair: pair[0])
    return [OpenDiggerPoint(month=m, value=v) for m, v in monthly[-max_months:]]


def parse_opendigger_payloads(
    openrank_data: Any,
    bus_factor_data: Any,
) -> OpenDiggerSummary | None:
    """Parse OpenDigger static openrank.json and bus_factor.json payloads."""
    or_trend = _extract_monthly_series(openrank_data, max_months=6)
    bf_trend = _extract_monthly_series(bus_factor_data, max_months=6)

    if not or_trend and not bf_trend:
        return None

    latest_or = round(or_trend[-1].value, 2) if or_trend else None
    latest_bf = int(round(bf_trend[-1].value)) if bf_trend else None
    latest_month = ""
    if or_trend and bf_trend:
        latest_month = max(or_trend[-1].month, bf_trend[-1].month)
    elif or_trend:
        latest_month = or_trend[-1].month
    elif bf_trend:
        latest_month = bf_trend[-1].month

    return OpenDiggerSummary(
        openrank=latest_or,
        bus_factor=latest_bf,
        latest_month=latest_month,
        openrank_trend=or_trend,
        bus_factor_trend=bf_trend,
    )


async def fetch_external_health_metrics(
    full_name: str,
    *,
    timeout: float = 5.0,
) -> ExternalHealthMetrics | None:
    """Fetch OpenSSF Scorecard and OpenDigger metrics concurrently with zero GitHub API quota cost."""
    parts = [p.strip() for p in full_name.strip("/").split("/") if p.strip()]
    if len(parts) != 2:
        return None
    owner, repo = quote(parts[0], safe=""), quote(parts[1], safe="")

    headers = {"User-Agent": "RepoScout/0.3 (+https://github.com)"}

    async def _get_json(client: httpx.AsyncClient, url: str) -> Any:
        try:
            resp = await client.get(url)
            if resp.status_code != 200:
                return None
            return resp.json()
        except Exception:
            return None

    async with httpx.AsyncClient(headers=headers, timeout=timeout, follow_redirects=True) as client:
        sc_raw, or_raw, bf_raw = await asyncio.gather(
            _get_json(client, f"{SCORECARD_API_BASE}/{owner}/{repo}"),
            _get_json(client, f"{OPENDIGGER_BASE}/{owner}/{repo}/openrank.json"),
            _get_json(client, f"{OPENDIGGER_BASE}/{owner}/{repo}/bus_factor.json"),
        )

    scorecard = parse_scorecard_payload(full_name, sc_raw) if isinstance(sc_raw, dict) else None
    opendigger = parse_opendigger_payloads(or_raw, bf_raw)

    if scorecard is None and opendigger is None:
        return None

    return ExternalHealthMetrics(
        scorecard=scorecard,
        opendigger=opendigger,
        fetched_at=utc_now_iso(),
    )
