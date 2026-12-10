from __future__ import annotations

import asyncio
import base64
import re
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx

from app.database import utc_now_iso
from app.models import RepoMetadata

GITHUB_API_BASE = "https://api.github.com"

MANIFEST_CANDIDATES = (
    "package.json",
    "pyproject.toml",
    "requirements.txt",
    "go.mod",
    "Cargo.toml",
    "pom.xml",
    "build.gradle",
    "composer.json",
    "Gemfile",
    "docker-compose.yml",
    "docker-compose.yaml",
    "Dockerfile",
)


class GitHubRateLimitError(RuntimeError):
    """Raised when GitHub API rate limit is exhausted."""


def parse_repo_identifier(raw: str) -> str | None:
    """Normalize a GitHub URL or 'owner/repo' string into 'owner/repo'."""
    text = raw.strip()
    if not text:
        return None
    url_match = re.search(r"github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)", text)
    if url_match:
        owner, repo = url_match.group(1), url_match.group(2)
    else:
        parts = text.strip("/").split("/")
        if len(parts) != 2:
            return None
        owner, repo = parts[0], parts[1]

    repo = re.sub(r"\.git$", "", repo)
    if not owner or not repo:
        return None
    if not re.match(r"^[A-Za-z0-9_.-]+$", owner) or not re.match(r"^[A-Za-z0-9_.-]+$", repo):
        return None
    return f"{owner}/{repo}"


class GitHubCrawler:
    def __init__(self, token: str = "", timeout: float = 20.0) -> None:
        self.token = token.strip()
        self.timeout = timeout
        self._headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "RepoScout/0.1 (+https://github.com)",
        }
        if self.token:
            self._headers["Authorization"] = f"Bearer {self.token}"

    def _client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            base_url=GITHUB_API_BASE,
            headers=self._headers,
            timeout=self.timeout,
            follow_redirects=True,
        )

    async def get_rate_limit(self) -> dict[str, Any]:
        async with self._client() as client:
            resp = await client.get("/rate_limit")
            if resp.status_code != 200:
                return {"remaining": None, "limit": None, "reset": None}
            data = resp.json()
            core = data.get("resources", {}).get("core", {})
            search = data.get("resources", {}).get("search", {})
            return {
                "core_remaining": core.get("remaining"),
                "core_limit": core.get("limit"),
                "core_reset": core.get("reset"),
                "search_remaining": search.get("remaining"),
                "search_limit": search.get("limit"),
            }

    async def search_repositories(
        self,
        queries: list[str],
        *,
        language: str | None = None,
        min_stars: int = 50,
        limit: int = 8,
        sort_by: str = "best-match",
        include_archived: bool = False,
    ) -> list[dict[str, Any]]:
        """Execute one or more search queries and deduplicate/rank candidate repositories."""
        seen: dict[str, dict[str, Any]] = {}
        rank_scores: dict[str, float] = {}

        per_query = max(limit, 10)
        async with self._client() as client:
            for q_idx, raw_q in enumerate(queries):
                parts = [raw_q.strip()]
                if min_stars > 0:
                    parts.append(f"stars:>={min_stars}")
                if language and language.strip():
                    parts.append(f"language:{language.strip()}")
                if not include_archived:
                    parts.append("archived:false")
                final_query = " ".join(parts)

                params: dict[str, Any] = {
                    "q": final_query,
                    "per_page": min(per_query, 30),
                }
                if sort_by == "stars":
                    params["sort"] = "stars"
                    params["order"] = "desc"
                elif sort_by == "updated":
                    params["sort"] = "updated"
                    params["order"] = "desc"

                resp = await client.get("/search/repositories", params=params)
                if resp.status_code == 403 and resp.headers.get("X-RateLimit-Remaining") == "0":
                    raise GitHubRateLimitError(
                        "GitHub API 速率限制已耗尽。请在右上角设置中配置 GITHUB_TOKEN（可将额度从 60 次/小时提升至 5000 次/小时）。"
                    )
                if resp.status_code != 200:
                    continue

                items = resp.json().get("items", [])
                for pos, item in enumerate(items):
                    full_name = item.get("full_name")
                    if not full_name:
                        continue
                    # Reciprocal rank fusion across multiple queries
                    score = 1.0 / (pos + 1 + q_idx * 0.5)
                    rank_scores[full_name] = rank_scores.get(full_name, 0.0) + score
                    if full_name not in seen:
                        seen[full_name] = item

        ordered = sorted(
            seen.values(),
            key=lambda it: (rank_scores.get(it["full_name"], 0.0), it.get("stargazers_count", 0)),
            reverse=True,
        )
        return ordered[:limit]

    async def fetch_repository_details(
        self,
        full_name: str,
        *,
        base_item: dict[str, Any] | None = None,
    ) -> RepoMetadata:
        """Crawl full metadata, README, directory tree, languages, releases, commits, and manifests."""
        async with self._client() as client:
            if base_item is None:
                resp = await client.get(f"/repos/{full_name}")
                if resp.status_code == 403 and resp.headers.get("X-RateLimit-Remaining") == "0":
                    raise GitHubRateLimitError(
                        "GitHub API 速率限制已耗尽。请配置 GITHUB_TOKEN 后重试。"
                    )
                if resp.status_code == 404:
                    raise ValueError(f"未找到 GitHub 仓库：{full_name}")
                resp.raise_for_status()
                base_item = resp.json()

            default_branch = base_item.get("default_branch") or "main"

            # Fetch supplementary signals concurrently
            readme_task = self._fetch_readme(client, full_name)
            tree_task = self._fetch_tree(client, full_name, default_branch)
            lang_task = self._fetch_languages(client, full_name)
            releases_task = self._fetch_releases(client, full_name)
            commits_task = self._fetch_recent_commits_count(client, full_name)

            readme_text, tree_paths, languages, (latest_release, releases_count), commits_30d = (
                await asyncio.gather(
                    readme_task,
                    tree_task,
                    lang_task,
                    releases_task,
                    commits_task,
                )
            )

            # Fetch up to 3 root manifests discovered in the tree
            manifests = await self._fetch_manifests(client, full_name, tree_paths)

        license_info = base_item.get("license") or {}
        owner_info = base_item.get("owner") or {}

        return RepoMetadata(
            full_name=base_item.get("full_name", full_name),
            name=base_item.get("name", full_name.split("/")[-1]),
            owner=owner_info.get("login", full_name.split("/")[0]),
            html_url=base_item.get("html_url", f"https://github.com/{full_name}"),
            description=(base_item.get("description") or "").strip(),
            homepage=(base_item.get("homepage") or "").strip(),
            language=base_item.get("language") or "",
            languages=languages,
            topics=base_item.get("topics") or [],
            stars=int(base_item.get("stargazers_count") or 0),
            forks=int(base_item.get("forks_count") or 0),
            open_issues=int(base_item.get("open_issues_count") or 0),
            watchers=int(base_item.get("subscribers_count") or base_item.get("watchers_count") or 0),
            default_branch=default_branch,
            license_spdx=license_info.get("spdx_id") or "",
            license_name=license_info.get("name") or "",
            is_archived=bool(base_item.get("archived")),
            is_fork=bool(base_item.get("fork")),
            created_at=base_item.get("created_at") or "",
            updated_at=base_item.get("updated_at") or "",
            pushed_at=base_item.get("pushed_at") or "",
            size_kb=int(base_item.get("size") or 0),
            recent_commits_30d=commits_30d,
            latest_release=latest_release,
            releases_count=releases_count,
            readme_excerpt=readme_text[:12000],
            tree_paths=tree_paths,
            manifests=manifests,
            crawled_at=utc_now_iso(),
        )

    async def _fetch_readme(self, client: httpx.AsyncClient, full_name: str) -> str:
        try:
            resp = await client.get(f"/repos/{full_name}/readme")
            if resp.status_code != 200:
                return ""
            data = resp.json()
            encoded = data.get("content", "")
            if not encoded:
                return ""
            decoded = base64.b64decode(encoded).decode("utf-8", errors="ignore")
            return decoded.strip()
        except Exception:
            return ""

    async def _fetch_tree(self, client: httpx.AsyncClient, full_name: str, branch: str) -> list[str]:
        try:
            resp = await client.get(f"/repos/{full_name}/git/trees/{branch}", params={"recursive": "1"})
            if resp.status_code != 200:
                return []
            raw_tree = resp.json().get("tree", [])
            # Keep depth <= 2 entries first, plus key config/workflow files, capped at 140 paths
            selected: list[str] = []
            for entry in raw_tree:
                path = entry.get("path", "")
                if not path:
                    continue
                depth = path.count("/")
                if depth <= 1 or path.startswith(".github/workflows/"):
                    suffix = "/" if entry.get("type") == "tree" else ""
                    selected.append(f"{path}{suffix}")
                if len(selected) >= 140:
                    break
            return selected
        except Exception:
            return []

    async def _fetch_languages(self, client: httpx.AsyncClient, full_name: str) -> dict[str, int]:
        try:
            resp = await client.get(f"/repos/{full_name}/languages")
            if resp.status_code != 200:
                return {}
            data = resp.json()
            if isinstance(data, dict):
                return {str(k): int(v) for k, v in list(data.items())[:10]}
            return {}
        except Exception:
            return {}

    async def _fetch_releases(self, client: httpx.AsyncClient, full_name: str) -> tuple[str, int]:
        try:
            resp = await client.get(f"/repos/{full_name}/releases", params={"per_page": 5})
            if resp.status_code != 200:
                return "", 0
            items = resp.json()
            if not isinstance(items, list) or not items:
                return "", 0
            latest = items[0].get("tag_name") or items[0].get("name") or ""
            return str(latest), len(items)
        except Exception:
            return "", 0

    async def _fetch_recent_commits_count(self, client: httpx.AsyncClient, full_name: str) -> int:
        try:
            since = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat()
            resp = await client.get(
                f"/repos/{full_name}/commits",
                params={"since": since, "per_page": 20},
            )
            if resp.status_code != 200:
                return 0
            items = resp.json()
            return len(items) if isinstance(items, list) else 0
        except Exception:
            return 0

    async def _fetch_manifests(
        self,
        client: httpx.AsyncClient,
        full_name: str,
        tree_paths: list[str],
    ) -> dict[str, str]:
        root_files = {p for p in tree_paths if "/" not in p}
        targets = [name for name in MANIFEST_CANDIDATES if name in root_files][:3]
        if not targets:
            return {}

        async def _get_file(filename: str) -> tuple[str, str]:
            try:
                resp = await client.get(f"/repos/{full_name}/contents/{filename}")
                if resp.status_code != 200:
                    return filename, ""
                data = resp.json()
                encoded = data.get("content", "")
                if not encoded:
                    return filename, ""
                decoded = base64.b64decode(encoded).decode("utf-8", errors="ignore")
                return filename, decoded[:3500]
            except Exception:
                return filename, ""

        pairs = await asyncio.gather(*(_get_file(name) for name in targets))
        return {k: v for k, v in pairs if v}
