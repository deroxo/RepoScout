from __future__ import annotations

import asyncio
import base64
import re
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import quote

import httpx

from app.database import utc_now_iso
from app.models import RepoMetadata

GITHUB_API_BASE = "https://api.github.com"
RAW_GITHUB_BASE = "https://raw.githubusercontent.com"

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

README_CANDIDATES = (
    "README.md",
    "readme.md",
    "README.MD",
    "Readme.md",
    "README.rst",
)

NON_ENGINEERING_SUBSTRING_PATTERNS = (
    "awesome-",
    "-awesome",
    "awesome_",
    "cheatsheet",
    "cheat-sheet",
    "curated-list",
    "study-notes",
    "reading-list",
    "interview-questions",
)

NON_ENGINEERING_NAME_TOKENS = {
    "awesome",
    "roadmap",
    "interview",
    "interviews",
    "cheatsheet",
    "books",
    "tutorials",
    "tutorial",
    "papers",
    "resources",
    "collection",
    "collections",
}

NON_ENGINEERING_DESC_PATTERNS = (
    "curated list",
    "awesome list",
    "collection of",
    "list of ",
    "a list of",
    "free programming books",
    "interview questions",
    "study notes",
    "learning path",
    "学习路线",
    "面试题",
    "资源汇总",
    "合集",
    "导航",
)

NON_ENGINEERING_TOPICS = {
    "awesome",
    "awesome-list",
    "curated-list",
    "resources",
    "roadmap",
    "interview-questions",
    "cheatsheet",
    "books",
    "reading-list",
    "tutorials",
}


class GitHubRateLimitError(RuntimeError):
    """Raised when GitHub API rate limit is exhausted."""


def parse_repo_identifier(raw: str) -> str | None:
    """Normalize a GitHub URL, SSH remote, or 'owner/repo' string into 'owner/repo'."""
    text = raw.strip()
    if not text:
        return None
    # Strip query string or fragment before matching
    text = re.split(r"[?#]", text, maxsplit=1)[0].strip()

    ssh_match = re.match(r"^git@github\.com:([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)$", text)
    url_match = re.search(r"github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)", text)
    if ssh_match:
        owner, repo = ssh_match.group(1), ssh_match.group(2)
    elif url_match:
        owner, repo = url_match.group(1), url_match.group(2)
    else:
        parts = text.strip("/").split("/")
        if len(parts) != 2:
            return None
        owner, repo = parts[0], parts[1]

    repo = re.sub(r"\.git$", "", repo)
    if not owner or not repo or owner in {".", ".."} or repo in {".", ".."}:
        return None
    if not re.match(r"^[A-Za-z0-9_.-]+$", owner) or not re.match(r"^[A-Za-z0-9_.-]+$", repo):
        return None
    return f"{owner}/{repo}"


def is_non_engineering_repo(item: dict[str, Any]) -> bool:
    """Detect awesome lists, curated link collections, and doc-only tutorial repositories."""
    name = (item.get("name") or "").lower()
    desc = (item.get("description") or "").lower()
    lang = (item.get("language") or "").strip().lower()
    topics = {str(t).lower() for t in (item.get("topics") or [])}

    if topics & NON_ENGINEERING_TOPICS:
        return True
    if any(pat in name for pat in NON_ENGINEERING_SUBSTRING_PATTERNS):
        return True
    name_tokens = {tok for tok in re.split(r"[-_.\s]+", name) if tok}
    if name_tokens & NON_ENGINEERING_NAME_TOKENS:
        return True
    if any(pat in desc for pat in NON_ENGINEERING_DESC_PATTERNS):
        return True
    if not lang or lang == "markdown":
        return True
    return False


class GitHubCrawler:
    def __init__(self, token: str = "", timeout: float = 20.0) -> None:
        self.token = token.strip()
        self.timeout = timeout
        self._headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "RepoScout/0.3 (+https://github.com)",
        }
        if self.token:
            self._headers["Authorization"] = f"Bearer {self.token}"

        self._api_client: httpx.AsyncClient | None = None
        self._raw_client: httpx.AsyncClient | None = None
        self.core_remaining: int | None = None

    async def __aenter__(self) -> "GitHubCrawler":
        self._api_client = self._make_api_client()
        self._raw_client = self._make_raw_client()
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        if self._api_client is not None:
            await self._api_client.aclose()
            self._api_client = None
        if self._raw_client is not None:
            await self._raw_client.aclose()
            self._raw_client = None

    def _make_api_client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            base_url=GITHUB_API_BASE,
            headers=self._headers,
            timeout=self.timeout,
            follow_redirects=True,
        )

    def _make_raw_client(self) -> httpx.AsyncClient:
        raw_headers = {"User-Agent": "RepoScout/0.3 (+https://github.com)"}
        if self.token:
            raw_headers["Authorization"] = f"Bearer {self.token}"
        return httpx.AsyncClient(
            base_url=RAW_GITHUB_BASE,
            headers=raw_headers,
            timeout=min(self.timeout, 12.0),
            follow_redirects=True,
        )

    def _update_rate_limit(self, resp: httpx.Response) -> None:
        rem = resp.headers.get("X-RateLimit-Remaining")
        if rem is not None and rem.isdigit():
            self.core_remaining = int(rem)

    @staticmethod
    def _is_rate_limited(resp: httpx.Response) -> bool:
        if resp.status_code == 429:
            return True
        if resp.status_code == 403:
            if resp.headers.get("X-RateLimit-Remaining") == "0":
                return True
            if "rate limit" in resp.text.lower():
                return True
        return False

    @property
    def _is_quota_saver(self) -> bool:
        """Skip secondary API calls when unauthenticated or remaining core quota is low."""
        if not self.token:
            return True
        if self.core_remaining is not None and self.core_remaining < 20:
            return True
        return False

    async def get_rate_limit(self) -> dict[str, Any]:
        client = self._api_client or self._make_api_client()
        owns = self._api_client is None
        try:
            resp = await client.get("/rate_limit")
            if resp.status_code != 200:
                return {"core_remaining": None, "core_limit": None, "core_reset": None}
            data = resp.json()
            core = data.get("resources", {}).get("core", {})
            search = data.get("resources", {}).get("search", {})
            if isinstance(core.get("remaining"), int):
                self.core_remaining = core["remaining"]
            return {
                "core_remaining": core.get("remaining"),
                "core_limit": core.get("limit"),
                "core_reset": core.get("reset"),
                "search_remaining": search.get("remaining"),
                "search_limit": search.get("limit"),
            }
        finally:
            if owns:
                await client.aclose()

    async def verify_token(self) -> tuple[bool, str, dict[str, Any]]:
        """Validate GitHub API connectivity and token validity."""
        client = self._api_client or self._make_api_client()
        owns = self._api_client is None
        try:
            rl_resp = await client.get("/rate_limit")
            if rl_resp.status_code == 401:
                return False, "GitHub Token 无效或已过期（HTTP 401）", {}
            if rl_resp.status_code != 200:
                return False, f"GitHub API 返回异常状态码 HTTP {rl_resp.status_code}", {}

            data = rl_resp.json()
            core = data.get("resources", {}).get("core", {})
            search = data.get("resources", {}).get("search", {})
            rl_info = {
                "core_remaining": core.get("remaining"),
                "core_limit": core.get("limit"),
                "search_remaining": search.get("remaining"),
                "search_limit": search.get("limit"),
            }
            if self.token:
                user_resp = await client.get("/user")
                login = user_resp.json().get("login") if user_resp.status_code == 200 else ""
                who = f"（已认证账号 @{login}）" if login else "（已认证 Token）"
                return (
                    True,
                    f"GitHub 连接成功{who}，剩余核心额度 {rl_info['core_remaining']}/{rl_info['core_limit']}",
                    rl_info,
                )
            return (
                True,
                f"GitHub 匿名访问可用，剩余核心额度 {rl_info['core_remaining']}/{rl_info['core_limit']}（建议配置 Token 提升至 5000/h）",
                rl_info,
            )
        except Exception as exc:
            return False, f"连接 GitHub API 失败：{exc}", {}
        finally:
            if owns:
                await client.aclose()

    async def search_repositories(
        self,
        queries: list[str],
        *,
        language: str | None = None,
        min_stars: int = 50,
        limit: int = 8,
        sort_by: str = "best-match",
        include_archived: bool = False,
        exclude_awesome: bool = True,
        updated_within_days: int | None = None,
    ) -> list[dict[str, Any]]:
        """Execute search queries, filter non-engineering noise, and rank via reciprocal rank fusion."""
        seen: dict[str, dict[str, Any]] = {}
        rank_scores: dict[str, float] = {}

        per_query = min(max(limit * 2, 15), 30)
        client = self._api_client or self._make_api_client()
        owns = self._api_client is None
        try:
            pushed_cutoff = ""
            if updated_within_days and updated_within_days > 0:
                cutoff_dt = datetime.now(timezone.utc) - timedelta(days=updated_within_days)
                pushed_cutoff = f"pushed:>={cutoff_dt.strftime('%Y-%m-%d')}"

            for q_idx, raw_q in enumerate(queries):
                parts = [raw_q.strip()]
                if min_stars > 0:
                    parts.append(f"stars:>={min_stars}")
                if language and language.strip():
                    parts.append(f"language:{language.strip()}")
                if not include_archived:
                    parts.append("archived:false")
                if pushed_cutoff:
                    parts.append(pushed_cutoff)
                final_query = " ".join(parts)

                params: dict[str, Any] = {
                    "q": final_query,
                    "per_page": per_query,
                }
                if sort_by == "stars":
                    params["sort"] = "stars"
                    params["order"] = "desc"
                elif sort_by == "updated":
                    params["sort"] = "updated"
                    params["order"] = "desc"

                resp = await client.get("/search/repositories", params=params)
                if self._is_rate_limited(resp):
                    raise GitHubRateLimitError(
                        "GitHub 搜索速率限制已耗尽。请在右上角「接口设置」中添加 GITHUB_TOKEN 后重试。"
                    )
                if resp.status_code != 200:
                    continue

                items = resp.json().get("items", [])
                for pos, item in enumerate(items):
                    full_name = item.get("full_name")
                    if not full_name:
                        continue
                    if exclude_awesome and is_non_engineering_repo(item):
                        continue
                    score = 1.0 / (pos + 1 + q_idx * 0.5)
                    rank_scores[full_name] = rank_scores.get(full_name, 0.0) + score
                    if full_name not in seen:
                        seen[full_name] = item
        finally:
            if owns:
                await client.aclose()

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
        """Crawl metadata, README, tree, languages, releases, commits, and manifests with quota conservation."""
        api_client = self._api_client or self._make_api_client()
        raw_client = self._raw_client or self._make_raw_client()
        owns_api = self._api_client is None
        owns_raw = self._raw_client is None

        try:
            if base_item is None:
                resp = await api_client.get(f"/repos/{full_name}")
                self._update_rate_limit(resp)
                if self._is_rate_limited(resp):
                    raise GitHubRateLimitError(
                        "GitHub API 速率限制已耗尽。请在「接口设置」中添加 GITHUB_TOKEN 后重试。"
                    )
                if resp.status_code == 404:
                    raise ValueError(f"未找到 GitHub 仓库：{full_name}")
                resp.raise_for_status()
                base_item = resp.json()

            default_branch = base_item.get("default_branch") or "main"

            # Always fetch README (raw-first, zero API quota!) and directory tree (1 API call)
            readme_task = self._fetch_readme(api_client, raw_client, full_name, default_branch)
            tree_task = self._fetch_tree(api_client, full_name, default_branch)

            if self._is_quota_saver:
                readme_text, tree_paths = await asyncio.gather(readme_task, tree_task)
                primary_lang = base_item.get("language") or ""
                languages = {primary_lang: 100} if primary_lang else {}
                latest_release, releases_count = "", 0
                commits_30d = 0
            else:
                lang_task = self._fetch_languages(api_client, full_name)
                releases_task = self._fetch_releases(api_client, full_name)
                commits_task = self._fetch_recent_commits_count(api_client, full_name)
                readme_text, tree_paths, languages, (latest_release, releases_count), commits_30d = (
                    await asyncio.gather(
                        readme_task,
                        tree_task,
                        lang_task,
                        releases_task,
                        commits_task,
                    )
                )

            # Fetch manifests via raw.githubusercontent.com first (zero API quota!)
            manifests = await self._fetch_manifests(api_client, raw_client, full_name, default_branch, tree_paths)
        finally:
            if owns_api:
                await api_client.aclose()
            if owns_raw:
                await raw_client.aclose()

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

    async def fetch_file_content(
        self,
        full_name: str,
        branch: str,
        file_path: str,
        *,
        max_chars: int = 18000,
    ) -> tuple[str, bool, str]:
        """Fetch an arbitrary repository file on demand (raw.githubusercontent.com first, REST fallback)."""
        clean_path = file_path.strip().replace("\\", "/").lstrip("/")
        if (
            not clean_path
            or "\x00" in clean_path
            or any(seg in {"", ".", ".."} for seg in clean_path.split("/"))
        ):
            raise ValueError("非法文件路径")

        encoded_path = "/".join(quote(seg, safe="") for seg in clean_path.split("/"))
        encoded_branch_raw = quote(branch, safe="/")
        raw_client = self._raw_client or self._make_raw_client()
        api_client = self._api_client or self._make_api_client()
        owns_raw = self._raw_client is None
        owns_api = self._api_client is None
        try:
            raw_resp = await raw_client.get(f"/{full_name}/{encoded_branch_raw}/{encoded_path}")
            if raw_resp.status_code == 200:
                text = raw_resp.text
                truncated = len(text) > max_chars
                return text[:max_chars], truncated, "raw"

            api_resp = await api_client.get(f"/repos/{full_name}/contents/{encoded_path}", params={"ref": branch})
            self._update_rate_limit(api_resp)
            if api_resp.status_code == 404:
                raise FileNotFoundError(f"未找到文件：{clean_path}")
            if self._is_rate_limited(api_resp):
                raise GitHubRateLimitError("GitHub API 速率限制已耗尽，请配置 GITHUB_TOKEN 后重试。")
            api_resp.raise_for_status()
            data = api_resp.json()
            if isinstance(data, list):
                raise ValueError("目标路径为目录，请选择具体代码文件")
            encoded = data.get("content", "")
            decoded = base64.b64decode(encoded).decode("utf-8", errors="ignore") if encoded else ""
            truncated = len(decoded) > max_chars
            return decoded[:max_chars], truncated, "api"
        finally:
            if owns_raw:
                await raw_client.aclose()
            if owns_api:
                await api_client.aclose()

    async def _fetch_readme(
        self,
        api_client: httpx.AsyncClient,
        raw_client: httpx.AsyncClient,
        full_name: str,
        branch: str,
    ) -> str:
        encoded_branch = quote(branch, safe="/")

        async def _try_raw(fname: str) -> str:
            try:
                resp = await raw_client.get(f"/{full_name}/{encoded_branch}/{fname}")
                if resp.status_code == 200 and resp.text.strip():
                    return resp.text.strip()
            except Exception:
                return ""
            return ""

        # 1. Try canonical README.md first (hits >90% of repos in 1 zero-quota request)
        first_hit = await _try_raw(README_CANDIDATES[0])
        if first_hit:
            return first_hit

        # 2. Concurrently probe alternate casing/extensions on raw.githubusercontent.com (0 API quota)
        fallback_hits = await asyncio.gather(*(_try_raw(fname) for fname in README_CANDIDATES[1:]))
        for hit in fallback_hits:
            if hit:
                return hit

        # 3. Fallback to REST API if custom README filename exists
        try:
            resp = await api_client.get(f"/repos/{full_name}/readme")
            self._update_rate_limit(resp)
            if resp.status_code != 200:
                return ""
            data = resp.json()
            encoded = data.get("content", "")
            if not encoded:
                return ""
            return base64.b64decode(encoded).decode("utf-8", errors="ignore").strip()
        except Exception:
            return ""

    async def _fetch_tree(self, client: httpx.AsyncClient, full_name: str, branch: str) -> list[str]:
        try:
            encoded_branch = quote(branch, safe="")
            resp = await client.get(f"/repos/{full_name}/git/trees/{encoded_branch}", params={"recursive": "1"})
            self._update_rate_limit(resp)
            if resp.status_code != 200:
                return []
            raw_tree = resp.json().get("tree", [])
            selected: list[str] = []
            for entry in raw_tree:
                path = entry.get("path", "")
                if not path:
                    continue
                depth = path.count("/")
                if depth <= 2 or path.startswith(".github/workflows/"):
                    suffix = "/" if entry.get("type") == "tree" else ""
                    selected.append(f"{path}{suffix}")
                if len(selected) >= 180:
                    break
            return selected
        except Exception:
            return []

    async def _fetch_languages(self, client: httpx.AsyncClient, full_name: str) -> dict[str, int]:
        try:
            resp = await client.get(f"/repos/{full_name}/languages")
            self._update_rate_limit(resp)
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
            self._update_rate_limit(resp)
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
            self._update_rate_limit(resp)
            if resp.status_code != 200:
                return 0
            items = resp.json()
            return len(items) if isinstance(items, list) else 0
        except Exception:
            return 0

    async def _fetch_manifests(
        self,
        api_client: httpx.AsyncClient,
        raw_client: httpx.AsyncClient,
        full_name: str,
        branch: str,
        tree_paths: list[str],
    ) -> dict[str, str]:
        root_files = {p for p in tree_paths if "/" not in p}
        targets = [name for name in MANIFEST_CANDIDATES if name in root_files][:3]
        if not targets and tree_paths:
            # Support monorepo / split frontend+backend repos (0 API quota via raw!)
            sub_candidates = [
                p
                for p in tree_paths
                if p.count("/") == 1 and p.split("/", 1)[1] in MANIFEST_CANDIDATES
            ]
            targets = sub_candidates[:3]
        elif not targets and not tree_paths:
            # If tree failed (e.g. rate limit), probe top 3 common manifests via raw (0 quota!)
            targets = ["package.json", "pyproject.toml", "go.mod"]
        if not targets:
            return {}

        encoded_branch = quote(branch, safe="/")

        async def _get_file(filename: str) -> tuple[str, str]:
            encoded_path = "/".join(quote(seg, safe="") for seg in filename.split("/"))
            try:
                raw_resp = await raw_client.get(f"/{full_name}/{encoded_branch}/{encoded_path}")
                if raw_resp.status_code == 200 and raw_resp.text.strip():
                    return filename, raw_resp.text[:3500]
            except Exception:
                pass
            if self._is_quota_saver:
                return filename, ""
            try:
                resp = await api_client.get(f"/repos/{full_name}/contents/{encoded_path}")
                self._update_rate_limit(resp)
                if resp.status_code != 200:
                    return filename, ""
                encoded = resp.json().get("content", "")
                if not encoded:
                    return filename, ""
                decoded = base64.b64decode(encoded).decode("utf-8", errors="ignore")
                return filename, decoded[:3500]
            except Exception:
                return filename, ""

        pairs = await asyncio.gather(*(_get_file(name) for name in targets))
        return {k: v for k, v in pairs if v}
