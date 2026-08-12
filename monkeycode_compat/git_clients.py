"""Async per-platform Git repository clients (ported from MonkeyCode).

Storage-only compatibility surface: given a stored Git identity's credentials,
list the repositories that credential can access. This is the Python port of
MonkeyCode's ``backend/pkg/git/*`` repository-listing behavior, trimmed to the
one operation the C-side portal needs (``Repositories``); tree/blob/logs/
archive/branches/webhook operations are intentionally out of scope here.

Supported platforms mirror MonkeyCode's ``GitPlatform`` enum: github, gitlab,
gitea, gitee, codeup, cnb, atomgit.

Pagination semantics match upstream exactly:

* github / gitlab — native server-side pagination when ``page > 0`` (keyword on
  GitHub falls back to fetch-all + in-memory filter, since the list API has no
  search term); ``page == 0`` returns the full list with ``page_info = None``.
* gitea / gitee — always fetch the full list, then in-memory paginate/filter
  via :func:`paginate_repos` when ``page > 0``.
* codeup / cnb / atomgit — always return the full list; ``page``/``size``/
  ``keyword`` are ignored and ``page_info`` is ``None`` (upstream parity).

Tokens are used only to authorize the upstream request and are never logged or
returned.
"""
from __future__ import annotations

import base64 as _base64
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote as _urlquote

import aiohttp

# Safety cap on full-list pagination loops: 50 pages * 100/page = 5000 repos,
# matching MonkeyCode's per-platform hard cap.
_MAX_PAGES = 50
_PER_PAGE = 100
_HTTP_TIMEOUT = 30

# File-entry mode codes, matching the frontend FileMode enum
# (user-frontend/src/components/console/project/files.tsx). The tree UI keys
# folder/file/symlink/submodule rendering off these numbers.
_MODE_UNKNOWN = 0
_MODE_REGULAR = 1
_MODE_EXECUTABLE = 2
_MODE_SYMLINK = 3
_MODE_DIRECTORY = 4
_MODE_SUBMODULE = 5


class GitClientError(RuntimeError):
    """Raised when an upstream Git platform request fails."""


@dataclass
class AuthRepository:
    """Unified authorized-repository view (mirrors domain.AuthRepository)."""

    full_name: str
    url: str
    description: str = ""

    def to_dict(self) -> dict:
        return {"full_name": self.full_name, "url": self.url, "description": self.description}


@dataclass
class RepositoryPage:
    """Repository list result. ``page_info`` is None when not paginated."""

    repositories: list[AuthRepository]
    page_info: dict | None = None


def paginate_repos(
    all_repos: list[AuthRepository], keyword: str, page: int, size: int
) -> RepositoryPage:
    """In-memory keyword filter + slice (port of domain.PaginateRepos).

    Filters by case-insensitive substring match on ``full_name``, then slices
    ``[(page-1)*size : ...+size]``. ``total_count`` reflects the post-filter
    count; ``has_next_page`` is ``end < total``.
    """
    repos = all_repos
    if keyword:
        kw = keyword.lower()
        repos = [r for r in all_repos if kw in r.full_name.lower()]
    total = len(repos)
    start = min(max((page - 1) * size, 0), total)
    end = min(start + size, total)
    return RepositoryPage(
        repositories=repos[start:end],
        page_info={"total_count": total, "has_next_page": end < total},
    )


def _normalize_base(input_url: str, fallback_host: str) -> tuple[str, str]:
    """Split a base URL into ``(scheme, host)`` (port of normalizeBase)."""
    scheme, host = "https", fallback_host
    if not input_url:
        return scheme, host
    if input_url.startswith("http://"):
        scheme, host = "http", input_url[len("http://"):]
    elif input_url.startswith("https://"):
        host = input_url[len("https://"):]
    else:
        host = input_url
    return scheme, host.rstrip("/")


def _first_non_empty(*vals: str) -> str:
    for v in vals:
        if v:
            return v
    return ""


async def _get_json(
    url: str, *, headers: dict[str, str], params: dict[str, Any] | None = None
) -> tuple[Any, dict[str, str]]:
    """GET a URL and return ``(parsed_json, response_headers)``.

    Raises :class:`GitClientError` on any non-2xx. The token in ``headers`` is
    never included in the raised message.
    """
    timeout = aiohttp.ClientTimeout(total=_HTTP_TIMEOUT)
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(url, headers=headers, params=params) as resp:
                if resp.status >= 400:
                    raise GitClientError(f"GET {url} returned HTTP {resp.status}")
                body = await resp.json(content_type=None)
                return body, dict(resp.headers)
    except aiohttp.ClientError as exc:  # network/DNS/TLS failures
        raise GitClientError(f"GET {url} failed: {exc}") from exc


async def _post_json(
    url: str, *, headers: dict[str, str], json_body: dict[str, Any] | None = None
) -> Any:
    """POST a JSON body and return the parsed JSON response.

    Raises :class:`GitClientError` on any non-2xx, surfacing upstream's error
    message when available so the caller can show a meaningful cause (e.g.
    "repo already exists"). The token in ``headers`` is never included in the
    raised message.
    """
    timeout = aiohttp.ClientTimeout(total=_HTTP_TIMEOUT)
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(url, headers=headers, json=json_body) as resp:
                text = await resp.text()
                if resp.status >= 400:
                    detail = text[:300]
                    raise GitClientError(
                        f"POST {url} returned HTTP {resp.status}: {detail}"
                    )
                if not text:
                    return {}
                try:
                    return await resp.json(content_type=None)
                except Exception:
                    return {}
    except aiohttp.ClientError as exc:  # network/DNS/TLS failures
        raise GitClientError(f"POST {url} failed: {exc}") from exc


async def _put_json(
    url: str, *, headers: dict[str, str], json_body: dict[str, Any] | None = None
) -> Any:
    """PUT a JSON body and return the parsed JSON response.

    Used by the marketplace module for GitHub Contents API writes (create/update
    file with ``sha``). Mirrors :func:`_post_json`: non-2xx raises
    :class:`GitClientError` with upstream's body prefix; the token in ``headers``
    is never included in the raised message.
    """
    timeout = aiohttp.ClientTimeout(total=_HTTP_TIMEOUT)
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.put(url, headers=headers, json=json_body) as resp:
                text = await resp.text()
                if resp.status >= 400:
                    detail = text[:300]
                    raise GitClientError(
                        f"PUT {url} returned HTTP {resp.status}: {detail}"
                    )
                if not text:
                    return {}
                try:
                    return await resp.json(content_type=None)
                except Exception:
                    return {}
    except aiohttp.ClientError as exc:  # network/DNS/TLS failures
        raise GitClientError(f"PUT {url} failed: {exc}") from exc


# ── GitHub ──────────────────────────────────────────────────────────────────
def _github_headers(token: str) -> dict[str, str]:
    return {
        "Authorization": f"token {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }


def _github_map(repos: list[dict]) -> list[AuthRepository]:
    return [
        AuthRepository(
            full_name=r.get("full_name") or "",
            url=r.get("html_url") or "",
            description=r.get("description") or "",
        )
        for r in repos
    ]


def _parse_link_header(link: str) -> dict[str, str]:
    """Parse an RFC5988 ``Link`` header into ``{rel: url}``."""
    out: dict[str, str] = {}
    for part in link.split(","):
        segs = part.split(";")
        if len(segs) < 2:
            continue
        url = segs[0].strip().lstrip("<").rstrip(">")
        for seg in segs[1:]:
            seg = seg.strip()
            if seg.startswith('rel="') and seg.endswith('"'):
                out[seg[5:-1]] = url
    return out


async def _github_all(token: str) -> list[AuthRepository]:
    all_repos: list[AuthRepository] = []
    page = 1
    while page <= _MAX_PAGES:
        body, _ = await _get_json(
            "https://api.github.com/user/repos",
            headers=_github_headers(token),
            params={"per_page": _PER_PAGE, "page": page, "sort": "updated"},
        )
        repos = body if isinstance(body, list) else []
        all_repos.extend(_github_map(repos))
        if len(repos) < _PER_PAGE:
            break
        page += 1
    return all_repos


async def _github_repositories(opts: "RepositoryOptions") -> RepositoryPage:
    if opts.page <= 0:
        return RepositoryPage(repositories=await _github_all(opts.token))
    if opts.keyword:
        # GitHub's list API has no search term; fetch all + in-memory paginate.
        return paginate_repos(await _github_all(opts.token), opts.keyword, opts.page, opts.size)
    body, resp_headers = await _get_json(
        "https://api.github.com/user/repos",
        headers=_github_headers(opts.token),
        params={"per_page": opts.size, "page": opts.page, "sort": "updated"},
    )
    repos = body if isinstance(body, list) else []
    links = _parse_link_header(resp_headers.get("Link") or resp_headers.get("link") or "")
    has_next = "next" in links
    # TotalCount is approximate (parity with MonkeyCode): derive from the last
    # page when known, else the running count on the final page.
    total = 0
    if not has_next:
        total = (opts.page - 1) * opts.size + len(repos)
    elif "last" in links:
        import urllib.parse as _up

        last_q = _up.parse_qs(_up.urlparse(links["last"]).query)
        last_page = int((last_q.get("page") or ["0"])[0] or 0)
        total = last_page * opts.size
    return RepositoryPage(
        repositories=_github_map(repos),
        page_info={"total_count": total, "has_next_page": has_next},
    )


# ── GitLab ──────────────────────────────────────────────────────────────────
def _gitlab_headers(token: str, is_oauth: bool) -> dict[str, str]:
    # PAT uses PRIVATE-TOKEN; OAuth access tokens use Bearer.
    if is_oauth:
        return {"Authorization": f"Bearer {token}"}
    return {"PRIVATE-TOKEN": token}


def _gitlab_map(projects: list[dict]) -> list[AuthRepository]:
    out: list[AuthRepository] = []
    for p in projects:
        url = p.get("http_url_to_repo") or p.get("ssh_url_to_repo") or ""
        out.append(
            AuthRepository(
                full_name=p.get("path_with_namespace") or "",
                url=url,
                description=p.get("description") or "",
            )
        )
    return out


async def _gitlab_repositories(opts: "RepositoryOptions") -> RepositoryPage:
    scheme, host = _normalize_base(opts.base_url, "gitlab.com")
    api = f"{scheme}://{host}/api/v4/projects"
    headers = _gitlab_headers(opts.token, opts.is_oauth)
    base_params: dict[str, Any] = {
        "membership": "true",
        "order_by": "updated_at",
        "sort": "desc",
    }
    if opts.page <= 0:
        all_repos: list[AuthRepository] = []
        page = 1
        while page <= _MAX_PAGES:
            body, resp_headers = await _get_json(
                api, headers=headers, params={**base_params, "per_page": _PER_PAGE, "page": page}
            )
            projects = body if isinstance(body, list) else []
            all_repos.extend(_gitlab_map(projects))
            if not (resp_headers.get("X-Next-Page") or resp_headers.get("x-next-page")):
                break
            page += 1
        return RepositoryPage(repositories=all_repos)

    params = {**base_params, "per_page": opts.size, "page": opts.page}
    if opts.keyword:
        params["search"] = opts.keyword
    body, resp_headers = await _get_json(api, headers=headers, params=params)
    projects = body if isinstance(body, list) else []
    total_raw = resp_headers.get("X-Total") or resp_headers.get("x-total") or "0"
    next_raw = resp_headers.get("X-Next-Page") or resp_headers.get("x-next-page") or ""
    try:
        total = int(total_raw)
    except ValueError:
        total = len(projects)
    return RepositoryPage(
        repositories=_gitlab_map(projects),
        page_info={"total_count": total, "has_next_page": bool(next_raw)},
    )


# ── Gitea ─────────────────────────────────────────────────────────────────--
async def _gitea_all(base_url: str, token: str) -> list[AuthRepository]:
    base = (base_url or "https://gitea.com").rstrip("/")
    headers = {"Accept": "application/json", "Authorization": f"token {token}"}
    all_repos: list[AuthRepository] = []
    page = 1
    while page <= _MAX_PAGES:
        body, _ = await _get_json(
            f"{base}/api/v1/user/repos",
            headers=headers,
            params={"limit": _PER_PAGE, "page": page},
        )
        repos = body if isinstance(body, list) else []
        if not repos:
            break
        for r in repos:
            all_repos.append(
                AuthRepository(
                    full_name=r.get("full_name") or "",
                    url=r.get("clone_url") or "",
                    description=r.get("description") or "",
                )
            )
        if len(repos) < _PER_PAGE:
            break
        page += 1
    return all_repos


async def _gitea_repositories(opts: "RepositoryOptions") -> RepositoryPage:
    all_repos = await _gitea_all(opts.base_url, opts.token)
    if opts.page > 0:
        return paginate_repos(all_repos, opts.keyword, opts.page, opts.size)
    return RepositoryPage(repositories=all_repos)


# ── Gitee ─────────────────────────────────────────────────────────────────--
async def _gitee_all(base_url: str, token: str) -> list[AuthRepository]:
    base = (base_url or "https://gitee.com").rstrip("/")
    all_repos: list[AuthRepository] = []
    page = 1
    while page <= _MAX_PAGES:
        body, _ = await _get_json(
            f"{base}/api/v5/user/repos",
            headers={"Accept": "application/json"},
            params={"access_token": token, "page": page, "per_page": _PER_PAGE, "sort": "updated"},
        )
        repos = body if isinstance(body, list) else []
        if not repos:
            break
        for r in repos:
            all_repos.append(
                AuthRepository(
                    full_name=r.get("full_name") or "",
                    url=r.get("html_url") or "",
                    description=r.get("description") or "",
                )
            )
        if len(repos) < _PER_PAGE:
            break
        page += 1
    return all_repos


async def _gitee_repositories(opts: "RepositoryOptions") -> RepositoryPage:
    all_repos = await _gitee_all(opts.base_url, opts.token)
    if opts.page > 0:
        return paginate_repos(all_repos, opts.keyword, opts.page, opts.size)
    return RepositoryPage(repositories=all_repos)


# ── Codeup (Aliyun) ──────────────────────────────────────────────────────────
def _ensure_clone_url(web_url: str, http_clone_url: str) -> str:
    if http_clone_url:
        return http_clone_url
    if not web_url:
        return ""
    return web_url if web_url.endswith(".git") else web_url + ".git"


async def _codeup_resolve_org(scheme: str, host: str, token: str) -> str:
    body, _ = await _get_json(
        f"{scheme}://{host}/oapi/v1/platform/organizations",
        headers={"x-yunxiao-token": token},
        params={"perPage": _PER_PAGE},
    )
    orgs = body if isinstance(body, list) else []
    if not orgs:
        raise GitClientError("codeup token has no organization")
    return orgs[0].get("id") or ""


async def _codeup_repositories(opts: "RepositoryOptions") -> RepositoryPage:
    scheme, host = _normalize_base(opts.base_url, "openapi-rdc.aliyuncs.com")
    org_id = opts.organization_id or await _codeup_resolve_org(scheme, host, opts.token)
    result: list[AuthRepository] = []
    page = 1
    while page <= _MAX_PAGES:
        body, _ = await _get_json(
            f"{scheme}://{host}/oapi/v1/codeup/organizations/{org_id}/repositories",
            headers={"x-yunxiao-token": opts.token},
            params={"page": page, "perPage": _PER_PAGE, "orderBy": "last_activity_at", "sort": "desc"},
        )
        repos = body if isinstance(body, list) else []
        if not repos:
            break
        for r in repos:
            result.append(
                AuthRepository(
                    full_name=_first_non_empty(
                        r.get("pathWithNamespace") or "", r.get("nameWithNamespace") or "", r.get("name") or ""
                    ),
                    url=_ensure_clone_url(r.get("webUrl") or "", r.get("httpCloneUrl") or ""),
                    description=r.get("description") or "",
                )
            )
        if len(repos) < _PER_PAGE:
            break
        page += 1
    return RepositoryPage(repositories=result)


# ── CNB (cnb.cool) ───────────────────────────────────────────────────────────
async def _cnb_repositories(opts: "RepositoryOptions") -> RepositoryPage:
    scheme, host = _normalize_base(opts.base_url, "api.cnb.cool")
    headers = {"Authorization": f"Bearer {opts.token}", "Accept": "application/json"}
    result: list[AuthRepository] = []
    page = 1
    while page <= _MAX_PAGES:
        body, _ = await _get_json(
            f"{scheme}://{host}/user/repos",
            headers=headers,
            params={"page": page, "page_size": _PER_PAGE, "order_by": "updated_at", "desc": "true"},
        )
        repos = body if isinstance(body, list) else []
        if not repos:
            break
        for r in repos:
            if not r:
                continue
            web = r.get("web_url") or ""
            path = r.get("path") or ""
            if not web and path:
                web = f"https://cnb.cool/{path}"
            result.append(
                AuthRepository(
                    full_name=_first_non_empty(path, r.get("name") or ""),
                    url=web,
                    description=r.get("description") or "",
                )
            )
        if len(repos) < _PER_PAGE:
            break
        page += 1
    return RepositoryPage(repositories=result)


# ── AtomGit ──────────────────────────────────────────────────────────────────
async def _atomgit_repositories(opts: "RepositoryOptions") -> RepositoryPage:
    scheme, host = _normalize_base(opts.base_url, "api.atomgit.com")
    headers = {"Authorization": f"Bearer {opts.token}", "Accept": "application/json"}
    result: list[AuthRepository] = []
    page = 1
    while page <= _MAX_PAGES:
        body, _ = await _get_json(
            f"{scheme}://{host}/api/v5/user/repos",
            headers=headers,
            params={"page": page, "per_page": _PER_PAGE},
        )
        repos = body if isinstance(body, list) else []
        if not repos:
            break
        for r in repos:
            if not r:
                continue
            full = _first_non_empty(r.get("full_name") or "", r.get("name") or "")
            web = _first_non_empty(r.get("web_url") or "", r.get("http_url_to_repo") or "")
            if not web and full:
                web = f"https://atomgit.com/{full}"
            result.append(
                AuthRepository(full_name=full, url=web, description=r.get("description") or "")
            )
        if len(repos) < _PER_PAGE:
            break
        page += 1
    return RepositoryPage(repositories=result)


# ══════════════════════════════════════════════════════════════════════════════
# Branches / tree / blob
#
# Per-platform read operations backing the project detail page (README + file
# tree + file preview). Same contract as repository listing: authorize with the
# stored token, never log it, and let the caller swallow ``GitClientError`` into
# an empty result so the page degrades to "empty" rather than 500.
# ══════════════════════════════════════════════════════════════════════════════


@dataclass
class Branch:
    """A repository branch (mirrors domain.Branch — only ``name`` is used)."""

    name: str

    def to_dict(self) -> dict:
        return {"name": self.name}


@dataclass
class TreeEntry:
    """One entry in a repository tree (mirrors domain.ProjectTreeEntry).

    ``mode`` uses the frontend FileMode codes (see module-level ``_MODE_*``).
    """

    name: str
    path: str
    mode: int
    sha: str = ""
    size: int | None = None
    last_modified_at: int | None = None

    def to_dict(self) -> dict:
        out: dict[str, Any] = {
            "name": self.name,
            "path": self.path,
            "mode": self.mode,
            "sha": self.sha,
        }
        if self.size is not None:
            out["size"] = self.size
        if self.last_modified_at is not None:
            out["last_modified_at"] = self.last_modified_at
        return out


@dataclass
class Blob:
    """A file blob (mirrors domain.ProjectBlob). ``content`` is base64."""

    content: str
    is_binary: bool = False
    sha: str = ""
    size: int | None = None

    def to_dict(self) -> dict:
        out: dict[str, Any] = {
            "content": self.content,
            "is_binary": self.is_binary,
            "sha": self.sha,
        }
        if self.size is not None:
            out["size"] = self.size
        return out


def _clean_base64(value: str) -> str:
    """Strip embedded whitespace/newlines so the frontend ``atob`` can decode.

    GitHub/Gitea return base64 content wrapped at 60/76 columns with ``\\n``;
    ``atob`` rejects those, so we collapse all whitespace.
    """
    return "".join((value or "").split())


def _contents_type_to_mode(type_value: str) -> int:
    """Map a GitHub/Gitea/Gitee contents ``type`` string to a FileMode code."""
    t = (type_value or "").lower()
    if t == "dir":
        return _MODE_DIRECTORY
    if t == "symlink":
        return _MODE_SYMLINK
    if t == "submodule":
        return _MODE_SUBMODULE
    return _MODE_REGULAR


def _gitlab_mode_to_code(mode_value: str, type_value: str) -> int:
    """Map a GitLab tree entry (``type`` + git ``mode`` string) to a FileMode."""
    t = (type_value or "").lower()
    if t == "tree":
        return _MODE_DIRECTORY
    if t == "commit":  # gitmodule / submodule
        return _MODE_SUBMODULE
    m = (mode_value or "").strip()
    if m == "120000":
        return _MODE_SYMLINK
    if m == "160000":
        return _MODE_SUBMODULE
    if m == "040000":
        return _MODE_DIRECTORY
    if m == "100755":
        return _MODE_EXECUTABLE
    return _MODE_REGULAR


# ── GitHub: branches / tree / blob ────────────────────────────────────────────
async def _github_branches(full_name: str, opts: "RepositoryOptions") -> list[Branch]:
    headers = _github_headers(opts.token)
    out: list[Branch] = []
    page = 1
    while page <= _MAX_PAGES:
        body, _ = await _get_json(
            f"https://api.github.com/repos/{full_name}/branches",
            headers=headers,
            params={"per_page": _PER_PAGE, "page": page},
        )
        rows = body if isinstance(body, list) else []
        for r in rows:
            name = r.get("name") if isinstance(r, dict) else None
            if name:
                out.append(Branch(name=name))
        if len(rows) < _PER_PAGE:
            break
        page += 1
    return out


def _github_contents_entry(r: dict) -> TreeEntry:
    return TreeEntry(
        name=r.get("name") or "",
        path=r.get("path") or "",
        mode=_contents_type_to_mode(r.get("type") or ""),
        sha=r.get("sha") or "",
        size=r.get("size") if isinstance(r.get("size"), int) else None,
    )


async def _github_tree(
    full_name: str, opts: "RepositoryOptions", ref: str, path: str, recursive: bool
) -> list[TreeEntry]:
    headers = _github_headers(opts.token)
    if recursive:
        # Recursive: use the git trees API with a resolved ref (default branch
        # when ref is empty falls back to HEAD via the branch's commit sha).
        params = {"recursive": "1"}
        body, _ = await _get_json(
            f"https://api.github.com/repos/{full_name}/git/trees/{_urlquote(ref or 'HEAD', safe='')}",
            headers=headers,
            params=params,
        )
        raw = body.get("tree") if isinstance(body, dict) else None
        rows = raw if isinstance(raw, list) else []
        out: list[TreeEntry] = []
        for r in rows:
            if not isinstance(r, dict):
                continue
            gtype = (r.get("type") or "").lower()
            mode = _MODE_DIRECTORY if gtype == "tree" else (
                _MODE_SUBMODULE if gtype == "commit" else _MODE_REGULAR
            )
            name = (r.get("path") or "").split("/")[-1]
            out.append(
                TreeEntry(
                    name=name,
                    path=r.get("path") or "",
                    mode=mode,
                    sha=r.get("sha") or "",
                    size=r.get("size") if isinstance(r.get("size"), int) else None,
                )
            )
        return out
    params = {"ref": ref} if ref else None
    body, _ = await _get_json(
        f"https://api.github.com/repos/{full_name}/contents/{_urlquote(path, safe='/')}",
        headers=headers,
        params=params,
    )
    rows = body if isinstance(body, list) else ([body] if isinstance(body, dict) else [])
    return [_github_contents_entry(r) for r in rows if isinstance(r, dict)]


async def _github_blob(
    full_name: str, opts: "RepositoryOptions", path: str, ref: str
) -> Blob | None:
    headers = _github_headers(opts.token)
    params = {"ref": ref} if ref else None
    body, _ = await _get_json(
        f"https://api.github.com/repos/{full_name}/contents/{_urlquote(path, safe='/')}",
        headers=headers,
        params=params,
    )
    if not isinstance(body, dict) or body.get("type") != "file":
        return None
    content = _clean_base64(body.get("content") or "") if body.get("encoding") == "base64" else ""
    return Blob(
        content=content,
        is_binary=False,
        sha=body.get("sha") or "",
        size=body.get("size") if isinstance(body.get("size"), int) else None,
    )


# ── GitLab: branches / tree / blob ────────────────────────────────────────────
def _gitlab_project_id(full_name: str) -> str:
    """GitLab accepts the URL-encoded full path as the project id."""
    return _urlquote(full_name, safe="")


async def _gitlab_branches(full_name: str, opts: "RepositoryOptions") -> list[Branch]:
    scheme, host = _normalize_base(opts.base_url, "gitlab.com")
    headers = _gitlab_headers(opts.token, opts.is_oauth)
    pid = _gitlab_project_id(full_name)
    out: list[Branch] = []
    page = 1
    while page <= _MAX_PAGES:
        body, resp_headers = await _get_json(
            f"{scheme}://{host}/api/v4/projects/{pid}/repository/branches",
            headers=headers,
            params={"per_page": _PER_PAGE, "page": page},
        )
        rows = body if isinstance(body, list) else []
        for r in rows:
            name = r.get("name") if isinstance(r, dict) else None
            if name:
                out.append(Branch(name=name))
        if not (resp_headers.get("X-Next-Page") or resp_headers.get("x-next-page")):
            break
        page += 1
    return out


async def _gitlab_tree(
    full_name: str, opts: "RepositoryOptions", ref: str, path: str, recursive: bool
) -> list[TreeEntry]:
    scheme, host = _normalize_base(opts.base_url, "gitlab.com")
    headers = _gitlab_headers(opts.token, opts.is_oauth)
    pid = _gitlab_project_id(full_name)
    params: dict[str, Any] = {"per_page": _PER_PAGE}
    if ref:
        params["ref"] = ref
    if path:
        params["path"] = path
    if recursive:
        params["recursive"] = "true"
    out: list[TreeEntry] = []
    page = 1
    while page <= _MAX_PAGES:
        params["page"] = page
        body, resp_headers = await _get_json(
            f"{scheme}://{host}/api/v4/projects/{pid}/repository/tree",
            headers=headers,
            params=params,
        )
        rows = body if isinstance(body, list) else []
        for r in rows:
            if not isinstance(r, dict):
                continue
            out.append(
                TreeEntry(
                    name=r.get("name") or "",
                    path=r.get("path") or "",
                    mode=_gitlab_mode_to_code(r.get("mode") or "", r.get("type") or ""),
                    sha=r.get("id") or "",
                    size=None,  # tree listing has no size
                )
            )
        if not (resp_headers.get("X-Next-Page") or resp_headers.get("x-next-page")):
            break
        page += 1
    return out


async def _gitlab_blob(
    full_name: str, opts: "RepositoryOptions", path: str, ref: str
) -> Blob | None:
    scheme, host = _normalize_base(opts.base_url, "gitlab.com")
    headers = _gitlab_headers(opts.token, opts.is_oauth)
    pid = _gitlab_project_id(full_name)
    encoded_path = _urlquote(path, safe="")
    params = {"ref": ref or "HEAD"}
    body, _ = await _get_json(
        f"{scheme}://{host}/api/v4/projects/{pid}/repository/files/{encoded_path}",
        headers=headers,
        params=params,
    )
    if not isinstance(body, dict):
        return None
    content = _clean_base64(body.get("content") or "") if body.get("encoding") == "base64" else ""
    return Blob(
        content=content,
        is_binary=False,
        sha=body.get("blob_id") or body.get("commit_id") or "",
        size=body.get("size") if isinstance(body.get("size"), int) else None,
    )


# ── Gitea / Gitee / AtomGit share a contents-style shape ──────────────────────
def _gitea_base(base_url: str) -> str:
    return (base_url or "https://gitea.com").rstrip("/")


async def _gitea_branches(full_name: str, opts: "RepositoryOptions") -> list[Branch]:
    base = _gitea_base(opts.base_url)
    headers = {"Accept": "application/json", "Authorization": f"token {opts.token}"}
    out: list[Branch] = []
    page = 1
    while page <= _MAX_PAGES:
        body, _ = await _get_json(
            f"{base}/api/v1/repos/{full_name}/branches",
            headers=headers,
            params={"limit": _PER_PAGE, "page": page},
        )
        rows = body if isinstance(body, list) else []
        if not rows:
            break
        for r in rows:
            name = r.get("name") if isinstance(r, dict) else None
            if name:
                out.append(Branch(name=name))
        if len(rows) < _PER_PAGE:
            break
        page += 1
    return out


def _contents_entry(r: dict) -> TreeEntry:
    return TreeEntry(
        name=r.get("name") or "",
        path=r.get("path") or "",
        mode=_contents_type_to_mode(r.get("type") or ""),
        sha=r.get("sha") or "",
        size=r.get("size") if isinstance(r.get("size"), int) else None,
    )


async def _gitea_tree(
    full_name: str, opts: "RepositoryOptions", ref: str, path: str, recursive: bool
) -> list[TreeEntry]:
    base = _gitea_base(opts.base_url)
    headers = {"Accept": "application/json", "Authorization": f"token {opts.token}"}
    params = {"ref": ref} if ref else None
    body, _ = await _get_json(
        f"{base}/api/v1/repos/{full_name}/contents/{_urlquote(path, safe='/')}",
        headers=headers,
        params=params,
    )
    rows = body if isinstance(body, list) else ([body] if isinstance(body, dict) else [])
    return [_contents_entry(r) for r in rows if isinstance(r, dict)]


async def _gitea_blob(
    full_name: str, opts: "RepositoryOptions", path: str, ref: str
) -> Blob | None:
    base = _gitea_base(opts.base_url)
    headers = {"Accept": "application/json", "Authorization": f"token {opts.token}"}
    params = {"ref": ref} if ref else None
    body, _ = await _get_json(
        f"{base}/api/v1/repos/{full_name}/contents/{_urlquote(path, safe='/')}",
        headers=headers,
        params=params,
    )
    if not isinstance(body, dict) or body.get("type") != "file":
        return None
    content = _clean_base64(body.get("content") or "") if body.get("encoding") == "base64" else ""
    return Blob(
        content=content,
        is_binary=False,
        sha=body.get("sha") or "",
        size=body.get("size") if isinstance(body.get("size"), int) else None,
    )


async def _gitee_branches(full_name: str, opts: "RepositoryOptions") -> list[Branch]:
    base = (opts.base_url or "https://gitee.com").rstrip("/")
    body, _ = await _get_json(
        f"{base}/api/v5/repos/{full_name}/branches",
        headers={"Accept": "application/json"},
        params={"access_token": opts.token},
    )
    rows = body if isinstance(body, list) else []
    return [Branch(name=r["name"]) for r in rows if isinstance(r, dict) and r.get("name")]


async def _gitee_tree(
    full_name: str, opts: "RepositoryOptions", ref: str, path: str, recursive: bool
) -> list[TreeEntry]:
    base = (opts.base_url or "https://gitee.com").rstrip("/")
    params: dict[str, Any] = {"access_token": opts.token}
    if ref:
        params["ref"] = ref
    body, _ = await _get_json(
        f"{base}/api/v5/repos/{full_name}/contents/{_urlquote(path, safe='/')}",
        headers={"Accept": "application/json"},
        params=params,
    )
    rows = body if isinstance(body, list) else ([body] if isinstance(body, dict) else [])
    return [_contents_entry(r) for r in rows if isinstance(r, dict)]


async def _gitee_blob(
    full_name: str, opts: "RepositoryOptions", path: str, ref: str
) -> Blob | None:
    base = (opts.base_url or "https://gitee.com").rstrip("/")
    params: dict[str, Any] = {"access_token": opts.token}
    if ref:
        params["ref"] = ref
    body, _ = await _get_json(
        f"{base}/api/v5/repos/{full_name}/contents/{_urlquote(path, safe='/')}",
        headers={"Accept": "application/json"},
        params=params,
    )
    if not isinstance(body, dict) or body.get("type") != "file":
        return None
    content = _clean_base64(body.get("content") or "") if body.get("encoding") == "base64" else ""
    return Blob(
        content=content,
        is_binary=False,
        sha=body.get("sha") or "",
        size=body.get("size") if isinstance(body.get("size"), int) else None,
    )


async def _atomgit_branches(full_name: str, opts: "RepositoryOptions") -> list[Branch]:
    scheme, host = _normalize_base(opts.base_url, "api.atomgit.com")
    headers = {"Authorization": f"Bearer {opts.token}", "Accept": "application/json"}
    body, _ = await _get_json(
        f"{scheme}://{host}/api/v5/repos/{full_name}/branches",
        headers=headers,
        params={"per_page": _PER_PAGE},
    )
    rows = body if isinstance(body, list) else []
    return [Branch(name=r["name"]) for r in rows if isinstance(r, dict) and r.get("name")]


async def _atomgit_tree(
    full_name: str, opts: "RepositoryOptions", ref: str, path: str, recursive: bool
) -> list[TreeEntry]:
    scheme, host = _normalize_base(opts.base_url, "api.atomgit.com")
    headers = {"Authorization": f"Bearer {opts.token}", "Accept": "application/json"}
    params = {"ref": ref} if ref else None
    body, _ = await _get_json(
        f"{scheme}://{host}/api/v5/repos/{full_name}/contents/{_urlquote(path, safe='/')}",
        headers=headers,
        params=params,
    )
    rows = body if isinstance(body, list) else ([body] if isinstance(body, dict) else [])
    return [_contents_entry(r) for r in rows if isinstance(r, dict)]


async def _atomgit_blob(
    full_name: str, opts: "RepositoryOptions", path: str, ref: str
) -> Blob | None:
    scheme, host = _normalize_base(opts.base_url, "api.atomgit.com")
    headers = {"Authorization": f"Bearer {opts.token}", "Accept": "application/json"}
    params = {"ref": ref} if ref else None
    body, _ = await _get_json(
        f"{scheme}://{host}/api/v5/repos/{full_name}/contents/{_urlquote(path, safe='/')}",
        headers=headers,
        params=params,
    )
    if not isinstance(body, dict) or body.get("type") != "file":
        return None
    content = _clean_base64(body.get("content") or "") if body.get("encoding") == "base64" else ""
    return Blob(
        content=content,
        is_binary=False,
        sha=body.get("sha") or "",
        size=body.get("size") if isinstance(body.get("size"), int) else None,
    )


# ── CNB (cnb.cool): branches / tree / blob ────────────────────────────────────
async def _cnb_branches(full_name: str, opts: "RepositoryOptions") -> list[Branch]:
    scheme, host = _normalize_base(opts.base_url, "api.cnb.cool")
    headers = {"Authorization": f"Bearer {opts.token}", "Accept": "application/json"}
    body, _ = await _get_json(
        f"{scheme}://{host}/{full_name}/-/branches",
        headers=headers,
        params={"page": 1, "page_size": _PER_PAGE},
    )
    rows = body if isinstance(body, list) else []
    return [Branch(name=r["name"]) for r in rows if isinstance(r, dict) and r.get("name")]


async def _cnb_tree(
    full_name: str, opts: "RepositoryOptions", ref: str, path: str, recursive: bool
) -> list[TreeEntry]:
    scheme, host = _normalize_base(opts.base_url, "api.cnb.cool")
    headers = {"Authorization": f"Bearer {opts.token}", "Accept": "application/json"}
    params: dict[str, Any] = {}
    if ref:
        params["ref"] = ref
    body, _ = await _get_json(
        f"{scheme}://{host}/{full_name}/-/git/trees/{_urlquote(ref or 'HEAD', safe='')}/{_urlquote(path, safe='/')}",
        headers=headers,
        params=params or None,
    )
    raw = body.get("tree") if isinstance(body, dict) else body
    rows = raw if isinstance(raw, list) else []
    out: list[TreeEntry] = []
    for r in rows:
        if not isinstance(r, dict):
            continue
        gtype = (r.get("type") or "").lower()
        mode = _MODE_DIRECTORY if gtype in ("tree", "dir") else (
            _MODE_SUBMODULE if gtype == "commit" else _MODE_REGULAR
        )
        name = r.get("name") or (r.get("path") or "").split("/")[-1]
        out.append(
            TreeEntry(
                name=name,
                path=r.get("path") or "",
                mode=mode,
                sha=r.get("sha") or r.get("id") or "",
                size=r.get("size") if isinstance(r.get("size"), int) else None,
            )
        )
    return out


async def _cnb_blob(
    full_name: str, opts: "RepositoryOptions", path: str, ref: str
) -> Blob | None:
    scheme, host = _normalize_base(opts.base_url, "api.cnb.cool")
    headers = {"Authorization": f"Bearer {opts.token}", "Accept": "application/json"}
    params = {"ref": ref} if ref else None
    body, _ = await _get_json(
        f"{scheme}://{host}/{full_name}/-/git/blobs/{_urlquote(path, safe='/')}",
        headers=headers,
        params=params,
    )
    if not isinstance(body, dict):
        return None
    content = _clean_base64(body.get("content") or "") if body.get("encoding") == "base64" else ""
    return Blob(
        content=content,
        is_binary=False,
        sha=body.get("sha") or "",
        size=body.get("size") if isinstance(body.get("size"), int) else None,
    )


# ── Codeup (Aliyun yunxiao): branches / tree / blob ───────────────────────────
async def _codeup_branches(full_name: str, opts: "RepositoryOptions") -> list[Branch]:
    scheme, host = _normalize_base(opts.base_url, "openapi-rdc.aliyuncs.com")
    org_id = opts.organization_id or await _codeup_resolve_org(scheme, host, opts.token)
    encoded = _urlquote(full_name, safe="")
    body, _ = await _get_json(
        f"{scheme}://{host}/oapi/v1/codeup/organizations/{org_id}/repositories/{encoded}/branches",
        headers={"x-yunxiao-token": opts.token},
        params={"page": 1, "perPage": _PER_PAGE},
    )
    rows = body if isinstance(body, list) else []
    out: list[Branch] = []
    for r in rows:
        if not isinstance(r, dict):
            continue
        # Codeup returns either ``{name}`` or ``{branch: {name}}`` depending on
        # the openapi version; accept both.
        name = r.get("name")
        if not name and isinstance(r.get("branch"), dict):
            name = r["branch"].get("name")
        if name:
            out.append(Branch(name=name))
    return out


async def _codeup_tree(
    full_name: str, opts: "RepositoryOptions", ref: str, path: str, recursive: bool
) -> list[TreeEntry]:
    scheme, host = _normalize_base(opts.base_url, "openapi-rdc.aliyuncs.com")
    org_id = opts.organization_id or await _codeup_resolve_org(scheme, host, opts.token)
    encoded = _urlquote(full_name, safe="")
    params: dict[str, Any] = {"path": path, "type": "DIRECT"}
    if ref:
        params["ref"] = ref
    body, _ = await _get_json(
        f"{scheme}://{host}/oapi/v1/codeup/organizations/{org_id}/repositories/{encoded}/files/tree",
        headers={"x-yunxiao-token": opts.token},
        params=params,
    )
    rows = body if isinstance(body, list) else []
    out: list[TreeEntry] = []
    for r in rows:
        if not isinstance(r, dict):
            continue
        gtype = (r.get("type") or "").lower()
        mode = _MODE_DIRECTORY if gtype in ("tree", "dir") else _MODE_REGULAR
        out.append(
            TreeEntry(
                name=r.get("name") or "",
                path=r.get("path") or "",
                mode=mode,
                sha=r.get("id") or r.get("sha") or "",
                size=r.get("size") if isinstance(r.get("size"), int) else None,
            )
        )
    return out


async def _codeup_blob(
    full_name: str, opts: "RepositoryOptions", path: str, ref: str
) -> Blob | None:
    scheme, host = _normalize_base(opts.base_url, "openapi-rdc.aliyuncs.com")
    org_id = opts.organization_id or await _codeup_resolve_org(scheme, host, opts.token)
    encoded = _urlquote(full_name, safe="")
    params: dict[str, Any] = {"filePath": path}
    if ref:
        params["ref"] = ref
    body, _ = await _get_json(
        f"{scheme}://{host}/oapi/v1/codeup/organizations/{org_id}/repositories/{encoded}/files/content",
        headers={"x-yunxiao-token": opts.token},
        params=params,
    )
    if not isinstance(body, dict):
        return None
    raw = body.get("content") or ""
    # Codeup may return plain text; base64-encode it ourselves when not already.
    if body.get("encoding") == "base64":
        content = _clean_base64(raw)
    else:
        content = _base64.b64encode(raw.encode("utf-8")).decode("ascii")
    return Blob(
        content=content,
        is_binary=False,
        sha=body.get("commitId") or body.get("sha") or "",
        size=body.get("size") if isinstance(body.get("size"), int) else None,
    )


# ── Repository creation ──────────────────────────────────────────────────────
@dataclass
class CreateRepoOptions:
    """Inputs for creating a repository on a Git platform.

    ``owner`` is the account/org/namespace under which to create the repo:
    - github: the login/org; empty → create under the authenticated user.
    - gitlab: the namespace path; empty → user's personal namespace.
    - gitea: the org name; empty → authenticated user.
    - gitee: the org name; empty → authenticated user.
    ``private`` maps to the platform's visibility flag.
    """

    token: str
    base_url: str = ""
    is_oauth: bool = False
    name: str = ""
    description: str = ""
    private: bool = True
    owner: str = ""


@dataclass
class CreatedRepo:
    """Unified view of a freshly-created repository."""

    full_name: str
    url: str
    description: str = ""
    web_url: str = ""

    def to_dict(self) -> dict:
        return {
            "full_name": self.full_name,
            "url": self.url,
            "description": self.description,
            "web_url": self.web_url,
        }


async def _github_create_repo(opts: CreateRepoOptions) -> CreatedRepo:
    body = await _post_json(
        "https://api.github.com/user/repos",
        headers=_github_headers(opts.token),
        json_body={
            "name": opts.name,
            "description": opts.description,
            "private": opts.private,
            "auto_init": True,
        },
    )
    if not isinstance(body, dict) or not body.get("full_name"):
        raise GitClientError("GitHub did not return the created repository")
    return CreatedRepo(
        full_name=body.get("full_name") or "",
        url=body.get("clone_url") or body.get("html_url") or "",
        description=body.get("description") or "",
        web_url=body.get("html_url") or "",
    )


async def _gitlab_create_repo(opts: CreateRepoOptions) -> CreatedRepo:
    scheme, host = _normalize_base(opts.base_url, "gitlab.com")
    api = f"{scheme}://{host}/api/v4/projects"
    payload: dict[str, Any] = {
        "name": opts.name,
        "description": opts.description,
        # GitLab visibility_level: 0 private / 10 internal / 20 public.
        "visibility": "private" if opts.private else "public",
        "initialize_with_readme": True,
    }
    if opts.owner:
        # Creating under a group: POST /projects with namespace_id. Resolve the
        # namespace path → id first (groups + users share /namespaces).
        ns_body, _ = await _get_json(
            f"{scheme}://{host}/api/v4/namespaces/{_urlquote(opts.owner, safe='')}",
            headers=_gitlab_headers(opts.token, opts.is_oauth),
        )
        ns_id = (ns_body or {}).get("id") if isinstance(ns_body, dict) else None
        if ns_id is None:
            raise GitClientError(f"GitLab namespace '{opts.owner}' not found")
        payload["namespace_id"] = ns_id
    body = await _post_json(
        api,
        headers=_gitlab_headers(opts.token, opts.is_oauth),
        json_body=payload,
    )
    if not isinstance(body, dict) or not body.get("path_with_namespace"):
        raise GitClientError("GitLab did not return the created project")
    return CreatedRepo(
        full_name=body.get("path_with_namespace") or "",
        url=body.get("http_url_to_repo") or body.get("web_url") or "",
        description=body.get("description") or "",
        web_url=body.get("web_url") or "",
    )


async def _gitea_create_repo(opts: CreateRepoOptions) -> CreatedRepo:
    base = (opts.base_url or "https://gitea.com").rstrip("/")
    headers = {"Accept": "application/json", "Authorization": f"token {opts.token}"}
    payload: dict[str, Any] = {
        "name": opts.name,
        "description": opts.description,
        "private": opts.private,
        "auto_init": True,
    }
    url = f"{base}/api/v1/orgs/{_urlquote(opts.owner, safe='')}/repos" if opts.owner else f"{base}/api/v1/user/repos"
    body = await _post_json(url, headers=headers, json_body=payload)
    if not isinstance(body, dict) or not body.get("full_name"):
        raise GitClientError("Gitea did not return the created repository")
    return CreatedRepo(
        full_name=body.get("full_name") or "",
        url=body.get("clone_url") or "",
        description=body.get("description") or "",
        web_url=body.get("html_url") or "",
    )


async def _gitee_create_repo(opts: CreateRepoOptions) -> CreatedRepo:
    base = (opts.base_url or "https://gitee.com").rstrip("/")
    # Gitee v5 takes access_token in the body. Org repos go to /orgs/{org}/repos.
    payload: dict[str, Any] = {
        "access_token": opts.token,
        "name": opts.name,
        "description": opts.description,
        "private": opts.private,
        "auto_init": True,
    }
    url = f"{base}/api/v5/orgs/{_urlquote(opts.owner, safe='')}/repos" if opts.owner else f"{base}/api/v5/user/repos"
    body = await _post_json(
        url,
        headers={"Accept": "application/json", "Content-Type": "application/json"},
        json_body=payload,
    )
    if not isinstance(body, dict) or not body.get("full_name"):
        raise GitClientError("Gitee did not return the created repository")
    return CreatedRepo(
        full_name=body.get("full_name") or "",
        url=body.get("html_url") or "",
        description=body.get("description") or "",
        web_url=body.get("html_url") or "",
    )


_CREATE_DISPATCH = {
    "github": _github_create_repo,
    "gitlab": _gitlab_create_repo,
    "gitea": _gitea_create_repo,
    "gitee": _gitee_create_repo,
}

# Platforms whose repository-creation API is implemented here. Others (codeup /
# cnb / atomgit) raise early so the caller can prompt the user to create the
# repo manually instead of silently storing a non-existent URL.
CREATE_CAPABLE_PLATFORMS = set(_CREATE_DISPATCH.keys())


async def create_repository(platform: str, opts: CreateRepoOptions) -> CreatedRepo:
    """Create a repository on ``platform`` and return the unified view.

    Raises :class:`GitClientError` on unsupported platforms or upstream failures
    (the message includes the upstream status/detail, e.g. a name conflict).
    """
    fn = _CREATE_DISPATCH.get((platform or "").lower())
    if fn is None:
        raise GitClientError(
            f"platform '{platform}' does not support remote repo creation; "
            "create the repository manually and pick it from the list"
        )
    if not opts.name or not opts.name.strip():
        raise GitClientError("repository name is required")
    if not opts.token:
        raise GitClientError("git identity has no access token")
    return await fn(opts)


# ── Dispatch ─────────────────────────────────────────────────────────────────
@dataclass
class RepositoryOptions:
    """Inputs for a repository listing (subset of domain.RepositoryOptions)."""

    token: str
    base_url: str = ""
    organization_id: str = ""
    installation_id: int = 0
    is_oauth: bool = False
    page: int = 0
    size: int = 0
    keyword: str = ""


_DISPATCH = {
    "github": _github_repositories,
    "gitlab": _gitlab_repositories,
    "gitea": _gitea_repositories,
    "gitee": _gitee_repositories,
    "codeup": _codeup_repositories,
    "cnb": _cnb_repositories,
    "atomgit": _atomgit_repositories,
}

# Platforms that support server-side/in-memory pagination (return page_info when
# page > 0). Others always return the full list with page_info = None.
PAGINATED_PLATFORMS = {"github", "gitlab", "gitea", "gitee"}


def supports_platform(platform: str) -> bool:
    return (platform or "").lower() in _DISPATCH


async def fetch_repositories(platform: str, opts: RepositoryOptions) -> RepositoryPage:
    """Fetch repositories for ``platform`` using ``opts``.

    Returns an empty :class:`RepositoryPage` for unsupported platforms (parity
    with MonkeyCode's ``gitClienter`` returning nil). Raises
    :class:`GitClientError` on upstream failures — the caller decides whether to
    swallow it.
    """
    fn = _DISPATCH.get((platform or "").lower())
    if fn is None:
        return RepositoryPage(repositories=[])
    return await fn(opts)


# ── Branches / tree / blob dispatch + public entries ──────────────────────────
_BRANCHES_DISPATCH = {
    "github": _github_branches,
    "gitlab": _gitlab_branches,
    "gitea": _gitea_branches,
    "gitee": _gitee_branches,
    "codeup": _codeup_branches,
    "cnb": _cnb_branches,
    "atomgit": _atomgit_branches,
}

_TREE_DISPATCH = {
    "github": _github_tree,
    "gitlab": _gitlab_tree,
    "gitea": _gitea_tree,
    "gitee": _gitee_tree,
    "codeup": _codeup_tree,
    "cnb": _cnb_tree,
    "atomgit": _atomgit_tree,
}

_BLOB_DISPATCH = {
    "github": _github_blob,
    "gitlab": _gitlab_blob,
    "gitea": _gitea_blob,
    "gitee": _gitee_blob,
    "codeup": _codeup_blob,
    "cnb": _cnb_blob,
    "atomgit": _atomgit_blob,
}


async def fetch_branches(
    platform: str, full_name: str, opts: RepositoryOptions
) -> list[Branch]:
    """List branches for ``full_name``. Empty list for unsupported platforms."""
    fn = _BRANCHES_DISPATCH.get((platform or "").lower())
    if fn is None or not full_name:
        return []
    return await fn(full_name, opts)


async def fetch_tree(
    platform: str,
    full_name: str,
    opts: RepositoryOptions,
    *,
    ref: str = "",
    path: str = "",
    recursive: bool = False,
) -> list[TreeEntry]:
    """List one tree level (or recursive) for ``full_name`` at ``path``/``ref``.

    Empty list for unsupported platforms.
    """
    fn = _TREE_DISPATCH.get((platform or "").lower())
    if fn is None or not full_name:
        return []
    return await fn(full_name, opts, ref, path, recursive)


async def fetch_blob(
    platform: str,
    full_name: str,
    opts: RepositoryOptions,
    *,
    path: str,
    ref: str = "",
) -> Blob | None:
    """Fetch one file blob (base64 content) for ``full_name``.

    Returns ``None`` for unsupported platforms, a missing path, or a non-file
    target (e.g. a directory).
    """
    fn = _BLOB_DISPATCH.get((platform or "").lower())
    if fn is None or not full_name or not path:
        return None
    return await fn(full_name, opts, path, ref)


# ── Webhook management ───────────────────────────────────────────────────────
#
# Register/list/update/delete repository webhooks on the supported platforms so
# the platform can later call us back (e.g. for automatic review). The caller
# supplies the callback URL and a verification secret; these functions never
# store anything — persistence is the service layer's job. Tokens are taken from
# ``RepositoryOptions`` and used only to authorize the upstream call.

@dataclass
class Webhook:
    """Unified view of a platform-side repository webhook."""

    hook_id: str
    url: str
    events: list[str]
    active: bool
    raw: dict = None  # full platform response, for debugging/diagnostics

    def to_dict(self) -> dict:
        return {
            "hook_id": self.hook_id,
            "url": self.url,
            "events": list(self.events),
            "active": self.active,
        }


async def _patch_json(
    url: str, *, headers: dict[str, str], json_body: dict[str, Any] | None = None
) -> Any:
    """PATCH a JSON body; mirrors :func:`_post_json` (no token in errors)."""
    timeout = aiohttp.ClientTimeout(total=_HTTP_TIMEOUT)
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.patch(url, headers=headers, json=json_body) as resp:
                text = await resp.text()
                if resp.status >= 400:
                    raise GitClientError(
                        f"PATCH {url} returned HTTP {resp.status}: {text[:300]}"
                    )
                if not text:
                    return {}
                try:
                    return await resp.json(content_type=None)
                except Exception:
                    return {}
    except aiohttp.ClientError as exc:
        raise GitClientError(f"PATCH {url} failed: {exc}") from exc


async def _delete_json(
    url: str, *, headers: dict[str, str], params: dict[str, Any] | None = None
) -> int:
    """DELETE a resource; returns the HTTP status (204/200 on success).

    Raises :class:`GitClientError` on transport failure; a 404 is surfaced as a
    normal status (caller treats 404 as "already deleted") rather than raised.
    """
    timeout = aiohttp.ClientTimeout(total=_HTTP_TIMEOUT)
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.delete(url, headers=headers, params=params) as resp:
                if resp.status >= 400 and resp.status != 404:
                    text = await resp.text()
                    raise GitClientError(
                        f"DELETE {url} returned HTTP {resp.status}: {text[:300]}"
                    )
                return resp.status
    except aiohttp.ClientError as exc:
        raise GitClientError(f"DELETE {url} failed: {exc}") from exc


# ── GitHub webhooks ──────────────────────────────────────────────────────────
def _github_hook_url(full_name: str) -> str:
    return f"https://api.github.com/repos/{full_name}/hooks"


def _github_hook_from_raw(raw: dict) -> Webhook:
    config = raw.get("config") if isinstance(raw, dict) else None
    url = (config or {}).get("url") or ""
    return Webhook(
        hook_id=str(raw.get("id") or ""),
        url=url,
        events=list(raw.get("events") or []),
        active=bool(raw.get("active")),
        raw=raw if isinstance(raw, dict) else {},
    )


async def _github_list_webhooks(full_name: str, opts: RepositoryOptions) -> list[Webhook]:
    body, _ = await _get_json(
        _github_hook_url(full_name),
        headers=_github_headers(opts.token),
        params={"per_page": _PER_PAGE},
    )
    rows = body if isinstance(body, list) else []
    return [_github_hook_from_raw(r) for r in rows if isinstance(r, dict)]


async def _github_create_webhook(
    full_name: str, opts: RepositoryOptions, *, url: str, secret: str, events: list[str], active: bool
) -> Webhook:
    body = await _post_json(
        _github_hook_url(full_name),
        headers=_github_headers(opts.token),
        json_body={
            "name": "web",
            "active": active,
            "events": events or ["push"],
            "config": {
                "url": url,
                "content_type": "json",
                "secret": secret,
                "insecure_ssl": "0",
            },
        },
    )
    return _github_hook_from_raw(body if isinstance(body, dict) else {})


async def _github_update_webhook(
    full_name: str, opts: RepositoryOptions, *, hook_id: str, url: str, secret: str | None, events: list[str], active: bool
) -> Webhook:
    config: dict[str, Any] = {"url": url, "content_type": "json", "insecure_ssl": "0"}
    if secret:
        config["secret"] = secret
    body = await _patch_json(
        f"{_github_hook_url(full_name)}/{_urlquote(hook_id, safe='')}",
        headers=_github_headers(opts.token),
        json_body={"active": active, "events": events or ["push"], "config": config},
    )
    return _github_hook_from_raw(body if isinstance(body, dict) else {})


async def _github_delete_webhook(
    full_name: str, opts: RepositoryOptions, *, hook_id: str
) -> int:
    return await _delete_json(
        f"{_github_hook_url(full_name)}/{_urlquote(hook_id, safe='')}",
        headers=_github_headers(opts.token),
    )


# ── GitLab webhooks ──────────────────────────────────────────────────────────
def _gitlab_project_path(full_name: str) -> str:
    return _urlquote(full_name, safe="")


def _gitlab_hook_url(full_name: str, base_url: str) -> str:
    scheme, host = _normalize_base(base_url, "gitlab.com")
    return f"{scheme}://{host}/api/v4/projects/{_gitlab_project_path(full_name)}/hooks"


def _gitlab_hook_from_raw(raw: dict) -> Webhook:
    events: list[str] = []
    if isinstance(raw, dict):
        if raw.get("push_events"):
            events.append("push")
        if raw.get("merge_requests_events"):
            events.append("merge_request")
        if raw.get("issues_events"):
            events.append("issue")
    return Webhook(
        hook_id=str(raw.get("id") or ""),
        url=(raw.get("url") or "") if isinstance(raw, dict) else "",
        events=events,
        active=bool(raw.get("active", True)) if isinstance(raw, dict) else False,
        raw=raw if isinstance(raw, dict) else {},
    )


def _gitlab_events_to_flags(events: list[str]) -> dict[str, Any]:
    return {
        "push_events": "push" in events,
        "merge_requests_events": "merge_request" in events,
        "issues_events": "issue" in events,
    }


async def _gitlab_list_webhooks(full_name: str, opts: RepositoryOptions) -> list[Webhook]:
    body, _ = await _get_json(
        _gitlab_hook_url(full_name, opts.base_url),
        headers=_gitlab_headers(opts.token, opts.is_oauth),
        params={"per_page": _PER_PAGE},
    )
    rows = body if isinstance(body, list) else []
    return [_gitlab_hook_from_raw(r) for r in rows if isinstance(r, dict)]


async def _gitlab_create_webhook(
    full_name: str, opts: RepositoryOptions, *, url: str, secret: str, events: list[str], active: bool
) -> Webhook:
    body = await _post_json(
        _gitlab_hook_url(full_name, opts.base_url),
        headers=_gitlab_headers(opts.token, opts.is_oauth),
        json_body={
            "url": url,
            "token": secret,
            "enable_ssl_verification": True,
            "active": active,
            **_gitlab_events_to_flags(events or ["push"]),
        },
    )
    return _gitlab_hook_from_raw(body if isinstance(body, dict) else {})


async def _gitlab_update_webhook(
    full_name: str, opts: RepositoryOptions, *, hook_id: str, url: str, secret: str | None, events: list[str], active: bool
) -> Webhook:
    payload: dict[str, Any] = {
        "url": url,
        "enable_ssl_verification": True,
        "active": active,
        **_gitlab_events_to_flags(events or ["push"]),
    }
    if secret:
        payload["token"] = secret
    body = await _post_json(  # GitLab uses PUT to update a project hook
        f"{_gitlab_hook_url(full_name, opts.base_url)}/{_urlquote(hook_id, safe='')}",
        headers=_gitlab_headers(opts.token, opts.is_oauth),
        json_body=payload,
    )
    return _gitlab_hook_from_raw(body if isinstance(body, dict) else {})


async def _gitlab_delete_webhook(
    full_name: str, opts: RepositoryOptions, *, hook_id: str
) -> int:
    return await _delete_json(
        f"{_gitlab_hook_url(full_name, opts.base_url)}/{_urlquote(hook_id, safe='')}",
        headers=_gitlab_headers(opts.token, opts.is_oauth),
    )


# ── Gitea webhooks ──────────────────────────────────────────────────────────
def _gitea_hook_url(full_name: str, base_url: str) -> str:
    return f"{_gitea_base(base_url)}/api/v1/repos/{full_name}/hooks"


def _gitea_hook_from_raw(raw: dict) -> Webhook:
    config = raw.get("config") if isinstance(raw, dict) else None
    url = (config or {}).get("url") or ""
    return Webhook(
        hook_id=str(raw.get("id") or ""),
        url=url,
        events=list(raw.get("events") or []),
        active=bool(raw.get("active")),
        raw=raw if isinstance(raw, dict) else {},
    )


async def _gitea_list_webhooks(full_name: str, opts: RepositoryOptions) -> list[Webhook]:
    body, _ = await _get_json(
        _gitea_hook_url(full_name, opts.base_url),
        headers={"Accept": "application/json", "Authorization": f"token {opts.token}"},
        params={"limit": _PER_PAGE, "page": 1},
    )
    rows = body if isinstance(body, list) else []
    return [_gitea_hook_from_raw(r) for r in rows if isinstance(r, dict)]


async def _gitea_create_webhook(
    full_name: str, opts: RepositoryOptions, *, url: str, secret: str, events: list[str], active: bool
) -> Webhook:
    body = await _post_json(
        _gitea_hook_url(full_name, opts.base_url),
        headers={"Accept": "application/json", "Authorization": f"token {opts.token}"},
        json_body={
            "type": "gitea",
            "active": active,
            "events": events or ["push"],
            "config": {"url": url, "content_type": "json", "secret": secret},
        },
    )
    return _gitea_hook_from_raw(body if isinstance(body, dict) else {})


async def _gitea_update_webhook(
    full_name: str, opts: RepositoryOptions, *, hook_id: str, url: str, secret: str | None, events: list[str], active: bool
) -> Webhook:
    config: dict[str, Any] = {"url": url, "content_type": "json"}
    if secret:
        config["secret"] = secret
    body = await _patch_json(
        f"{_gitea_hook_url(full_name, opts.base_url)}/{_urlquote(hook_id, safe='')}",
        headers={"Accept": "application/json", "Authorization": f"token {opts.token}"},
        json_body={"active": active, "events": events or ["push"], "config": config},
    )
    return _gitea_hook_from_raw(body if isinstance(body, dict) else {})


async def _gitea_delete_webhook(
    full_name: str, opts: RepositoryOptions, *, hook_id: str
) -> int:
    return await _delete_json(
        f"{_gitea_hook_url(full_name, opts.base_url)}/{_urlquote(hook_id, safe='')}",
        headers={"Accept": "application/json", "Authorization": f"token {opts.token}"},
    )


# ── Gitee webhooks ──────────────────────────────────────────────────────────
def _gitee_hook_url(full_name: str, base_url: str) -> str:
    base = (base_url or "https://gitee.com").rstrip("/")
    return f"{base}/api/v5/repos/{full_name}/hooks"


def _gitee_hook_from_raw(raw: dict) -> Webhook:
    events: list[str] = []
    if isinstance(raw, dict):
        # Gitee returns explicit per-event booleans.
        if raw.get("push_events"):
            events.append("push")
        if raw.get("tag_push_events"):
            events.append("tag_push")
        if raw.get("merge_requests_events"):
            events.append("merge_request")
        if raw.get("issues_events"):
            events.append("issue")
    return Webhook(
        hook_id=str(raw.get("id") or ""),
        url=(raw.get("url") or "") if isinstance(raw, dict) else "",
        events=events,
        active=bool(raw.get("active", True)) if isinstance(raw, dict) else False,
        raw=raw if isinstance(raw, dict) else {},
    )


def _gitee_events_to_flags(events: list[str]) -> dict[str, Any]:
    return {
        "push_events": "push" in events,
        "tag_push_events": "tag_push" in events,
        "merge_requests_events": "merge_request" in events,
        "issues_events": "issue" in events,
    }


async def _gitee_list_webhooks(full_name: str, opts: RepositoryOptions) -> list[Webhook]:
    body, _ = await _get_json(
        _gitee_hook_url(full_name, opts.base_url),
        headers={"Accept": "application/json"},
        params={"access_token": opts.token, "page": 1, "per_page": _PER_PAGE},
    )
    rows = body if isinstance(body, list) else []
    return [_gitee_hook_from_raw(r) for r in rows if isinstance(r, dict)]


async def _gitee_create_webhook(
    full_name: str, opts: RepositoryOptions, *, url: str, secret: str, events: list[str], active: bool
) -> Webhook:
    body = await _post_json(
        _gitee_hook_url(full_name, opts.base_url),
        headers={"Accept": "application/json", "Content-Type": "application/json"},
        json_body={
            "access_token": opts.token,
            "url": url,
            "password": secret,
            "active": active,
            **_gitee_events_to_flags(events or ["push"]),
        },
    )
    return _gitee_hook_from_raw(body if isinstance(body, dict) else {})


async def _gitee_update_webhook(
    full_name: str, opts: RepositoryOptions, *, hook_id: str, url: str, secret: str | None, events: list[str], active: bool
) -> Webhook:
    payload: dict[str, Any] = {
        "access_token": opts.token,
        "url": url,
        "active": active,
        **_gitee_events_to_flags(events or ["push"]),
    }
    if secret:
        payload["password"] = secret
    body = await _patch_json(
        f"{_gitee_hook_url(full_name, opts.base_url)}/{_urlquote(hook_id, safe='')}",
        headers={"Accept": "application/json", "Content-Type": "application/json"},
        json_body=payload,
    )
    return _gitee_hook_from_raw(body if isinstance(body, dict) else {})


async def _gitee_delete_webhook(
    full_name: str, opts: RepositoryOptions, *, hook_id: str
) -> int:
    return await _delete_json(
        f"{_gitee_hook_url(full_name, opts.base_url)}/{_urlquote(hook_id, safe='')}",
        headers={"Accept": "application/json"},
        params={"access_token": opts.token},
    )


_WEBHOOK_LIST_DISPATCH = {
    "github": _github_list_webhooks,
    "gitlab": _gitlab_list_webhooks,
    "gitea": _gitea_list_webhooks,
    "gitee": _gitee_list_webhooks,
}
_WEBHOOK_CREATE_DISPATCH = {
    "github": _github_create_webhook,
    "gitlab": _gitlab_create_webhook,
    "gitea": _gitea_create_webhook,
    "gitee": _gitee_create_webhook,
}
_WEBHOOK_UPDATE_DISPATCH = {
    "github": _github_update_webhook,
    "gitlab": _gitlab_update_webhook,
    "gitea": _gitea_update_webhook,
    "gitee": _gitee_update_webhook,
}
_WEBHOOK_DELETE_DISPATCH = {
    "github": _github_delete_webhook,
    "gitlab": _gitlab_delete_webhook,
    "gitea": _gitea_delete_webhook,
    "gitee": _gitee_delete_webhook,
}

# Platforms whose repository-webhook API is implemented here. Others (codeup /
# cnb / atomgit) raise early so the caller can prompt the user to configure the
# webhook manually.
WEBHOOK_CAPABLE_PLATFORMS = set(_WEBHOOK_LIST_DISPATCH.keys())


async def list_webhooks(
    platform: str, full_name: str, opts: RepositoryOptions
) -> list[Webhook]:
    """List repository webhooks. Raises :class:`GitClientError` on upstream failure."""
    fn = _WEBHOOK_LIST_DISPATCH.get((platform or "").lower())
    if fn is None:
        raise GitClientError(f"platform '{platform}' does not support webhook management")
    return await fn(full_name, opts)


async def create_webhook(
    platform: str,
    full_name: str,
    opts: RepositoryOptions,
    *,
    url: str,
    secret: str,
    events: list[str],
    active: bool = True,
) -> Webhook:
    """Create a repository webhook. Raises :class:`GitClientError` on failure."""
    fn = _WEBHOOK_CREATE_DISPATCH.get((platform or "").lower())
    if fn is None:
        raise GitClientError(f"platform '{platform}' does not support webhook management")
    return await fn(full_name, opts, url=url, secret=secret, events=events, active=active)


async def update_webhook(
    platform: str,
    full_name: str,
    opts: RepositoryOptions,
    *,
    hook_id: str,
    url: str,
    secret: str | None,
    events: list[str],
    active: bool = True,
) -> Webhook:
    """Update a repository webhook. Raises :class:`GitClientError` on failure."""
    fn = _WEBHOOK_UPDATE_DISPATCH.get((platform or "").lower())
    if fn is None:
        raise GitClientError(f"platform '{platform}' does not support webhook management")
    return await fn(full_name, opts, hook_id=hook_id, url=url, secret=secret, events=events, active=active)


async def delete_webhook(
    platform: str, full_name: str, opts: RepositoryOptions, *, hook_id: str
) -> int:
    """Delete a repository webhook. Returns the HTTP status; 404 is treated as
    success (already deleted). Raises :class:`GitClientError` on other failures."""
    fn = _WEBHOOK_DELETE_DISPATCH.get((platform or "").lower())
    if fn is None:
        raise GitClientError(f"platform '{platform}' does not support webhook management")
    return await fn(full_name, opts, hook_id=hook_id)
