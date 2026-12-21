"""Node orchestration service — bridges agent-compose nodes to team groups.

Two audiences share one service:

* **Admin (global)** — proxies the agent-compose daemon's NodeService control
  plane (list/onboard/approve/revoke) and owns the node↔group bindings that
  grant a group's members access to a node.
* **Team self-service** — a group's members act on the nodes bound to their
  group. The permission is *derived from the bound node's role*, not a separate
  flag: a group bound to a ``management`` node may launch new execution nodes
  through it (those auto-bind back to the group); a group bound to an
  ``execution`` node may only dispatch sessions to it.

The daemon stays the single authority for live node status/ownership. Local
``NodeOwner`` rows record ownership; every list call re-reads live status from
the daemon and joins it onto the local rows so a revoked/offline node is
reflected immediately.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import re
import time
import uuid
from typing import Any
from pathlib import Path

from loguru import logger

from .install_progress import install_progress

from .node_client import NodeServerUnavailable, RPCError, get_local_node_client
from . import config
from .models_team_admin import NodeOwner


# Filenames the node build ships in ``nodes/dist/`` (see ``nodes/build.sh``).
# We only serve these names (basename-only, no path separators) so a client
# cannot walk out of the bin dir. Two roles, each named after its binary:
#
#   node-execution-<os>-<arch>[.exe]
#   agent-compose-node-management-<os>-<arch>[.exe]
#   node-ios-<os>-<arch>[.exe]
#
# The checksums file is included so operators can verify downloads.
_NODE_BIN_NAME_RE = re.compile(
    r"^("
    r"node-execution-(?:linux|darwin|windows)-(?:amd64|arm64)(?:\.exe)?"
    r"|agent-compose-node-management-(?:linux|darwin|windows)-(?:amd64|arm64)(?:\.exe)?"
    r"|node-ios-(?:linux|darwin|windows)-(?:amd64|arm64)(?:\.exe)?"
    r"|node-runtime\.tar\.gz"
    # 模拟器版 WDA runner（Appium 官方预编译 zip 原样镜像）。模拟器认领后
    # SimulatorLink 经此路由下载，sha256 校验后 simctl install——模拟器不校验签名。
    r"|WebDriverAgentRunner-Build-Sim-arm64\.zip"
    r"|WebDriverAgentRunner-Build-Sim-x86_64\.zip"
    r"|checksums-sha256\.txt"
    r")$"
)

# Default tag for the locally-built node image (docker / docker-compose methods).
# The one-click installer builds this on the host from the two role binaries +
# the Dockerfile served at /api/v1/public/nodes/docker/* — no registry push.
# A non-empty ``agent_compose_agent_image`` config overrides it.
_DEFAULT_NODE_IMAGE = "ai-lubricant-node:local"

# Editor CLIs a node can install/upgrade/report versions for. Single source of
# truth for the install/upgrade route guards — keep in sync with the Go side's
# agent.SupportedEditors (nodes/common/agent/editorinfo.go) and the frontend's
# SUPPORTED_EDITORS (pages/manager/platform/nodes/types.ts). Adding an editor
# means touching all three; the route guards reject anything not listed here
# before it ever reaches the node.
SUPPORTED_EDITORS: frozenset[str] = frozenset(
    {"claude", "codex", "gemini", "opencode", "cursor", "dsh", "qoder", "qoderclicn", "qwen", "codebuddy", "pi", "atomcode", "codearts"}
)

# 版本目录名（build.sh/pack-release 的 YYYYMMDD-HHMM）与「节点端支持相对下载
# 地址」的最低版本——两者是同一个 Go 改动（handler.resolveDownloadAgainstServer）
# 的产物。版本串等宽（8 位日期 + 4 位分钟），字典序即时间序。
_VERSION_DIR_RE = re.compile(r"\d{8}-\d{4}(?:-\d+)?\Z")
RELATIVE_DOWNLOAD_MIN_NODE_VERSION = "20261109-1632"


def _node_supports_relative_downloads(caps: dict) -> bool:
    raw = str((caps or {}).get("client_version") or "").strip()
    return bool(raw) and raw >= RELATIVE_DOWNLOAD_MIN_NODE_VERSION


def _default_node_bin_candidates() -> list[Path]:
    """Dev-friendly search paths when no explicit bin dir is configured.

    Order: the ``nodes/dist`` submodule (its ``build.sh`` writes the
    multi-platform builds), then the legacy in-repo ``node-bin``, then a
    sibling standalone clone of the nodes repo.
    """
    # user_platform/ → ai-lubricant/
    ai_lubricant_root = Path(__file__).resolve().parent.parent
    return [
        ai_lubricant_root / "nodes" / "dist",
        ai_lubricant_root / "node-bin",
        ai_lubricant_root.parent / "ai-lubricant-nodes" / "dist",
    ]


def _resolve_node_bin_dir(root: Path) -> Path | None:
    """Resolve a flat bin dir or the newest versioned release subdirectory.

    "Newest" is decided by the version DIRECTORY NAME (YYYYMMDD-HHMM sorts
    lexicographically to time order), not mtime: mtime flips whenever anything
    touches a directory (a re-copy, a backup, an editor scanning it), and
    mtime-based picking served a STALE binary to the self-updater — observed
    2026-11-22 as "checksum mismatch" on an upgrade whose new version dir had
    an older mtime than the previous one.
    """
    if not root.is_dir():
        return None
    if any(entry.is_file() and _NODE_BIN_NAME_RE.match(entry.name) for entry in root.iterdir()):
        return root
    version_dirs = [
        entry
        for entry in root.iterdir()
        if entry.is_dir()
        and any(
            child.is_file() and _NODE_BIN_NAME_RE.match(child.name)
            for child in entry.iterdir()
        )
    ]
    if not version_dirs:
        return None

    def _key(entry: Path) -> tuple[int, str]:
        name = entry.name
        # Versioned names sort by name; anything else (manual dirs) ranks below
        # every dated release so a stray folder can never shadow a real release.
        return (1 if _VERSION_DIR_RE.match(name) else 0, name)

    return max(version_dirs, key=_key)


def resolve_node_bin_dir() -> Path | None:
    """Return the directory that holds node binaries, or ``None`` if missing.

    Prefers the configured ``agent_compose_node_bin_dir``; otherwise walks the
    default candidates and returns the first directory that actually exists.
    Both the historical flat layout and ``nodes/pack-release.sh``'s
    ``dist/<version>/`` layout are supported.
    """
    configured = (config.settings.agent_compose_node_bin_dir or "").strip()
    if configured:
        return _resolve_node_bin_dir(Path(configured).expanduser())
    for cand in _default_node_bin_candidates():
        resolved = _resolve_node_bin_dir(cand)
        if resolved is not None:
            return resolved
    return None


def list_node_binaries() -> list[dict]:
    """Enumerate downloadable node binaries under the resolved bin dir.

    Each entry is ``{name, size, os, arch, url}``. ``url`` is the relative API
    path the frontend should hit; the route layer serves the file. Returns an
    empty list when the bin dir is not configured / missing — the console then
    shows a "未配置节点运行程序" hint rather than 500-ing.
    """
    root = resolve_node_bin_dir()
    if root is None:
        return []
    out: list[dict] = []
    for entry in sorted(root.iterdir(), key=lambda p: p.name):
        if not entry.is_file():
            continue
        name = entry.name
        if not _NODE_BIN_NAME_RE.match(name):
            continue
        os_name, arch = _parse_bin_platform(name)
        out.append(
            {
                "name": name,
                "size": entry.stat().st_size,
                "os": os_name,
                "arch": arch,
                "url": f"/api/v1/admin/nodes/binaries/{name}",
            }
        )
    return out


def resolve_node_binary(name: str) -> Path | None:
    """Resolve a single binary by basename, or ``None`` if not allowed/found."""
    if not name or not _NODE_BIN_NAME_RE.match(name):
        return None
    root = resolve_node_bin_dir()
    if root is None:
        return None
    # basename only — the regex already forbids path separators, but re-check
    # so a future regex slip cannot walk out of the bin dir.
    candidate = (root / Path(name).name).resolve()
    try:
        candidate.relative_to(root.resolve())
    except ValueError:
        return None
    return candidate if candidate.is_file() else None


def latest_node_version() -> str:
    """The version string of the node binaries currently served, or "".

    ``nodes/build.sh`` writes the build version to ``dist/VERSION`` (a single
    line). The console compares a node's self-reported ``client_version`` against
    this to decide whether to offer a self-upgrade. Missing file / bin dir → "".
    For the ``nodes/pack-release.sh`` layout (``dist/<version>/`` with no VERSION
    file) the directory name is the build version stamped into the binaries.
    """
    root = resolve_node_bin_dir()
    if root is None:
        return ""
    version_file = root / "VERSION"
    try:
        return version_file.read_text(encoding="utf-8").strip()
    except OSError:
        pass
    # pack-release.sh lays out dist/<version>/ with no VERSION file; the
    # directory name is the build version (-X main.buildVersion stamped in).
    return root.name if root.name and root.name != "dist" else ""


def node_binary_sha256(name: str) -> str:
    """Look up the sha256 for a binary basename from ``checksums-sha256.txt``.

    The checksums file (``<hash>  <name>`` lines, sha256sum format) ships beside
    the binaries. Returns "" when the file or the entry is missing so the caller
    can skip verification rather than fail the upgrade.
    """
    if not name:
        return ""
    root = resolve_node_bin_dir()
    if root is None:
        return ""
    checksums = root / "checksums-sha256.txt"
    try:
        for line in checksums.read_text(encoding="utf-8").splitlines():
            parts = line.split()
            if len(parts) >= 2 and parts[-1].lstrip("*") == name:
                return parts[0].strip()
    except OSError:
        return ""
    return ""


def binary_name_for(role: str, os_name: str, arch: str) -> str:
    """Build the platform binary basename for a node role × os/arch.

    Mirrors ``nodes/build.sh`` naming: execution → ``node-execution-<os>-<arch>``,
    management (either kind) → ``agent-compose-node-management-<os>-<arch>``, with
    a ``.exe`` suffix on windows. The result is validated against the same
    whitelist the download routes enforce, so a bad os/arch raises rather than
    producing an unservable name.
    """
    from .node_client.constants import (
        NODE_ROLE_MANAGEMENT,
        NODE_ROLE_PASSIVE_MANAGEMENT,
        NODE_ROLE_IOS_HOST,
        normalize_node_role,
    )

    role_norm = normalize_node_role(role)
    if role_norm == NODE_ROLE_IOS_HOST:
        # The iOS host is its own binary; see node_server/binaries.py for why
        # this can't fall through to node-execution (wrong binary on self-upgrade).
        base = "node-ios"
    elif role_norm in (NODE_ROLE_MANAGEMENT, NODE_ROLE_PASSIVE_MANAGEMENT):
        base = "agent-compose-node-management"
    else:
        base = "node-execution"
    ext = ".exe" if os_name == "windows" else ""
    name = f"{base}-{os_name}-{arch}{ext}"
    if not _NODE_BIN_NAME_RE.match(name):
        raise ValueError(f"unsupported node platform: {os_name}/{arch}")
    return name


def _parse_bin_platform(name: str) -> tuple[str, str]:
    """Extract (os, arch) from a node binary filename.

    Accepts all three role prefixes (``node-execution-``,
    ``agent-compose-node-management-`` and ``node-ios-``). Checksums / unknown
    names return empty strings so the UI can still list them without inventing a
    platform label.
    """
    m = re.match(
        r"^(?:node-execution|agent-compose-node-management|node-ios)-(linux|darwin|windows)-(amd64|arm64)(?:\.exe)?$",
        name,
    )
    if not m:
        return "", ""
    return m.group(1), m.group(2)


# ── one-click bootstrap: transient install credentials + self-contained script ──
# The one-click `curl <origin>/api/v1/public/nodes/<node_id>/install.sh | bash`
# must run on a fresh node machine that has NO admin session. We gate that public
# endpoint on the node_id alone, so the install parameters (server/secret/role)
# are stashed in a short-TTL Redis record keyed by node_id at onboard time. The
# secret only ever travels in the rendered script body, never in a URL/log.

_NODE_BOOTSTRAP_PREFIX = "mc:node_bootstrap:"
# 30 minutes: long enough to copy the command to a new machine and run it, short
# enough that a leaked node_id is not a durable credential.
_NODE_BOOTSTRAP_TTL_SECONDS = 30 * 60


def _bootstrap_redis():
    """Shared coredis client (same pool/prefix as the rest of the platform)."""
    from rd import JdbcClient

    if JdbcClient.redis is None:
        raise RuntimeError("redis client not initialized")
    return JdbcClient.redis


async def save_node_bootstrap(
    node_id: str,
    *,
    secret: str,
    server_url: str,
    role: str,
    startup_method: str,
    proxy_config_id: str = "",
) -> None:
    """Stash one-click install params under ``node_id`` with a short TTL.

    Best-effort: a Redis failure must not fail onboarding (the operator can
    still use the manual install command shown in the modal), so callers wrap
    this and swallow errors.

    ``proxy_config_id`` is the node's bound egress-proxy pool entry (empty =
    direct). We stash only the *reference*, not the resolved URL with secrets,
    so an operator editing the pool entry's address/password propagates to the
    next install render instead of freezing the old credentials into the script.
    """
    import json as _json

    payload = _json.dumps(
        {
            "node_id": node_id,
            "secret": secret,
            "server_url": server_url,
            "role": role,
            "startup_method": startup_method,
            "proxy_config_id": (proxy_config_id or "").strip(),
        },
        ensure_ascii=False,
    )
    redis = _bootstrap_redis()
    await redis.set(f"{_NODE_BOOTSTRAP_PREFIX}{node_id}", payload, ex=_NODE_BOOTSTRAP_TTL_SECONDS)


async def get_node_bootstrap(node_id: str) -> dict | None:
    """Fetch the transient install params for ``node_id`` (None if missing/expired)."""
    import json as _json

    if not node_id:
        return None
    try:
        redis = _bootstrap_redis()
        raw = await redis.get(f"{_NODE_BOOTSTRAP_PREFIX}{node_id}")
    except Exception:
        logger.debug("[nodes] bootstrap lookup failed", exc_info=True)
        return None
    if raw is None:
        return None
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8")
    try:
        data = _json.loads(raw)
    except (ValueError, TypeError):
        return None
    return data if isinstance(data, dict) else None


def _sh_squote(value: str) -> str:
    """Single-quote a string for safe embedding in a bash script."""
    return "'" + str(value).replace("'", "'\"'\"'") + "'"


async def _collect_install_assets(
    public_base_url: str = "",
) -> dict[str, dict[tuple[str, str], dict]]:
    """Read the latest release and split assets into per-role maps.

    Each map is ``{(os, arch) -> {version, url, sha256}}``, keyed by the wire
    role: ``execution`` / ``management`` (the two agent-compose node binaries),
    ``ios_host`` (the node-ios binary), ``runtime`` (the agent-compose-runtime
    tarball). The docker installer needs both role binaries (the locally-built
    image carries both); standalone/bat need the node's own role binary **plus**
    the runtime so a freshly-installed node can report ``runtime_version`` on
    first register without depending on a separately-installed
    agent-compose-runtime or a live ``RuntimeUpgrade`` push (which would
    require the node to already be approved — a deadlock). An ios_host node
    never runs the runtime; it only needs its own node-ios binary. A read
    failure or empty catalog degrades to empty maps — the rendered script then
    reports "no version for this platform" at install time.

    URL selection: when ``public_base_url`` is supplied AND the server has
    already cached this exact version under ``nodes/dist/<version>/`` (see
    ``server/node_release_sync``), the download URL is rewritten to THIS host's
    ``{public_base_url}/api/v1/public/nodes/binaries/<name>`` so the node pulls
    from the local mirror (fast, no GitHub/proxy flakiness). When the cache
    lacks the asset — or ``public_base_url`` is empty (no request context, e.g.
    some tests) — the marketplace URL is used as before. The sha256 stays the
    catalog digest either way.

    Returns a dict (not a tuple) so adding a role doesn't churn every caller.
    """
    import node_release_catalog
    from user_platform.marketplace.urls import absolute_download_url

    empty = {"execution": {}, "management": {}, "ios_host": {}, "runtime": {}}
    try:
        latest = await node_release_catalog.get_latest_release()
    except Exception:
        logger.debug("[nodes] install asset lookup failed", exc_info=True)
        return empty
    top_version = str(latest.get("version") or "")

    # 本机缓存目录（nodes/dist/<version>/）。服务器自动下载器把各平台二进制 +
    # runtime 下到这里；命中即改走本机镜像 URL。public_base_url 为空时（无请求
    # 上下文，如单测）退回市场直链，不拼相对路径（curl 拿不到 host）。
    base = (public_base_url or "").rstrip("/")
    local_dir = None
    if top_version and base:
        try:
            from server.node_release_sync import _dist_root

            candidate = _dist_root() / top_version
            if candidate.is_dir():
                local_dir = candidate
        except Exception:  # noqa: BLE001 - 本地缓存探测是尽力而为
            local_dir = None

    def _local_url(name: str) -> str | None:
        """本机缓存里有该文件 → 返回 {base}/api/v1/public/nodes/binaries/{name}。"""
        if local_dir is None:
            return None
        try:
            if (local_dir / name).is_file():
                return f"{base}/api/v1/public/nodes/binaries/{name}"
        except OSError:
            return None
        return None

    out: dict[str, dict[tuple[str, str], dict]] = {}
    for wanted_role in ("execution", "management", "ios_host", "runtime"):
        role_map: dict[tuple[str, str], dict] = {}
        for asset in (latest.get("assets") or []):
            if not isinstance(asset, dict) or asset.get("role") != wanted_role:
                continue
            platform = str(asset.get("platform") or "").strip()
            arch = str(asset.get("arch") or "").strip()
            if not platform or not arch:
                continue
            digest = str(asset.get("digest") or "")
            # 相对 storage relay 路径（非 github 后端）→ 绝对化；github 直链原样。
            url = absolute_download_url(asset, base=base)
            # 本地缓存命中：优先本机镜像 URL。文件名从市场 URL 末段推断，与
            # node_release_sync._asset_filename 同口径（runtime 是通用包名）。
            try:
                from server.node_release_sync import _asset_filename

                cache_name = _asset_filename(asset)
                local = _local_url(cache_name)
                if local:
                    url = local
            except Exception:  # noqa: BLE001
                pass
            entry = {
                "version": str(asset.get("version") or top_version),
                "url": url,
                "sha256": digest.split(":", 1)[1] if ":" in digest else digest,
            }
            if wanted_role == "runtime" and (platform, arch) == ("any", "any"):
                # 通用 runtime 包（node-runtime.tar.gz）：登记到每个 (os, arch) 键下，
                # 下游按平台取值时都能命中同一份，安装脚本照常渲染 RT_* 行。
                for plat in ("linux", "darwin", "windows"):
                    for a in ("amd64", "arm64"):
                        role_map[(plat, a)] = entry
                continue
            role_map[(platform, arch)] = entry
        out[wanted_role] = role_map
    return out


def render_install_script(
    bootstrap: dict,
    *,
    public_base_url: str,
    agent_image: str,
    assets: dict[tuple[str, str], dict] | None = None,
    execution_assets: dict[tuple[str, str], dict] | None = None,
    management_assets: dict[tuple[str, str], dict] | None = None,
    ios_host_assets: dict[tuple[str, str], dict] | None = None,
    runtime_assets: dict[tuple[str, str], dict] | None = None,
    proxy_fields: dict | None = None,
    mirror_fields: dict | None = None,
) -> str:
    """Render a self-contained bash installer for a node from its bootstrap record.

    The script bakes in server/node_id/secret/role, auto-detects the platform,
    downloads the matching build, and installs the node as ONE host-wide daemon.
    Downloads come from ``node-releases/version.json`` GitHub direct links (the
    same source as upgrade): each platform resolves to its own newest published
    version. The script self-detects OS/arch at run time and picks the matching
    URL; if no version covers the detected platform it prints a clear error and
    exits rather than falling back to a server-side mirror.

    ``execution_assets`` / ``management_assets`` are the per-platform
    ``{(os, arch) -> {version, url, sha256}}`` maps for each role's binary.
    The standalone form only needs this node's own role; the docker form needs
    both (the locally-built image carries both binaries). When a map is empty
    the rendered script still runs and reports the missing-platform error at
    install time. ``assets`` is kept as a backward-compatible alias for
    "this node's role" and overrides the role-derived map when provided.

    ``runtime_assets`` is the per-platform map for the agent-compose-runtime
    tarball. The standalone form downloads + extracts it next to the node's
    state dir so a freshly-installed node reports ``runtime_version`` on its
    first register — without this the approve gate deadlocks (runtime can only
    be pushed via ``RuntimeUpgrade`` after approval, but approval requires
    ``runtime_version``). Empty map → the node registers without a runtime
    and the operator must push ``RuntimeUpgrade`` later.
    """
    node_id = str(bootstrap.get("node_id") or "")
    secret = str(bootstrap.get("secret") or "")
    server_url = str(bootstrap.get("server_url") or "")
    role = str(bootstrap.get("role") or "execution") or "execution"
    method = str(bootstrap.get("startup_method") or "standalone") or "standalone"
    base = (public_base_url or "").rstrip("/")
    execution_assets = execution_assets or {}
    management_assets = management_assets or {}
    ios_host_assets = ios_host_assets or {}
    runtime_assets = runtime_assets or {}
    proxy_fields = proxy_fields or {}
    proxy_mode = str(proxy_fields.get("proxy_mode") or "")
    proxy_url = str(proxy_fields.get("proxy_url") or "")
    proxy_url_prefix = str(proxy_fields.get("proxy_url_prefix") or "")
    # 镜像源（MIRROR_MODE=cn 时非空）：docker 形态给 build/run 传参，standalone 给
    # launcher 注 NPM_CONFIG_REGISTRY。海外全空 = 渲染结果与改前逐字节一致。
    mirror_fields = mirror_fields or {}
    m_docker_prefix = str(mirror_fields.get("docker_registry_prefix") or "")
    m_npm_registry = str(mirror_fields.get("npm_registry") or "")
    m_apk_mirror = str(mirror_fields.get("apk_mirror") or "")
    m_alpine_base = f"{m_docker_prefix}alpine:3.22" if m_docker_prefix else ""
    if assets is not None:
        role_assets = assets
    elif role == "management":
        role_assets = management_assets
    elif role == "ios_host":
        role_assets = ios_host_assets
    else:
        role_assets = execution_assets

    # The role-specific binaries are named after their role (see
    # ``nodes/build.sh``); they take no ``--role`` flag. ios_host runs the
    # dedicated node-ios binary — falling through to node-execution would
    # install a binary that never speaks the device-control pairing stack.
    binary_name = (
        "node-ios" if role == "ios_host"
        else "agent-compose-node-management" if role == "management"
        else "node-execution"
    )
    image = (agent_image or "").strip()

    q_node = _sh_squote(node_id)
    q_secret = _sh_squote(secret)
    q_server = _sh_squote(server_url)
    q_role = _sh_squote(role)
    q_base = _sh_squote(base)
    q_image = _sh_squote(image)
    q_pmode = _sh_squote(proxy_mode)
    q_purl = _sh_squote(proxy_url)
    q_pprefix = _sh_squote(proxy_url_prefix)

    def _platform_lines(os_name: str, source: dict, prefix: str = "") -> str:
        """Emit ``<PFX>URL_<OS>_<ARCH>=...; <PFX>SHA_<OS>_<ARCH>=...`` for both arches."""
        lines = []
        for arch in ("amd64", "arm64"):
            entry = source.get((os_name, arch))
            url = entry["url"] if entry else ""
            sha = entry["sha256"] if entry else ""
            up = f"{os_name}_{arch}".upper()
            lines.append(f'{prefix}URL_{up}={_sh_squote(url)}')
            lines.append(f'{prefix}SHA_{up}={_sh_squote(sha)}')
        return "\n".join(lines)

    # standalone: this node's own role binary. docker: both roles (the locally
    # built image carries execution + management), keyed off execution/management
    # maps regardless of which role this node is.
    linux_lines = _platform_lines("linux", role_assets)
    darwin_lines = _platform_lines("darwin", role_assets)
    # runtime 是平台无关的通用包（node-runtime.tar.gz）：所有 (os, arch) 键在
    # _collect_install_assets 里指向同一份，取 linux/amd64 即代表全体；一个 URL
    # 一个 sha 烘焙进脚本，不再按平台分列 RT_URL_*。
    rt_entry = runtime_assets.get(("linux", "amd64")) or runtime_assets.get(("linux", "arm64")) or {}
    q_rt_url = _sh_squote(str(rt_entry.get("url") or ""))
    q_rt_sha = _sh_squote(str(rt_entry.get("sha256") or ""))
    rt_lines = "\n".join([
        f'RT_URL={q_rt_url}',
        f'RT_SHA={q_rt_sha}',
    ])
    docker_exec_lines = _platform_lines("linux", execution_assets)
    docker_mgmt_lines = _platform_lines("linux", management_assets, prefix="MGMT_")

    # 国内镜像源只在 MIRROR_MODE=cn 时非空：把 build-arg 与容器 env 拼成命令片段，
    # 海外（全空）时各片段为空字符串，渲染结果与改前逐字节一致。
    q_m_alpine = _sh_squote(m_alpine_base)
    q_m_apk = _sh_squote(m_apk_mirror)
    q_m_npm = _sh_squote(m_npm_registry)
    docker_build_args = "".join(filter(None, [
        f" --build-arg ALPINE_BASE={q_m_alpine}" if m_alpine_base else "",
        f" --build-arg APK_MIRROR={q_m_apk}" if m_apk_mirror else "",
        f" --build-arg NPM_REGISTRY={q_m_npm}" if m_npm_registry else "",
    ]))
    docker_run_npm_env = f'  -e NPM_CONFIG_REGISTRY="{m_npm_registry}" \\\n' if m_npm_registry else ""
    standalone_npm_env = (
        f"export NPM_CONFIG_REGISTRY={_sh_squote(m_npm_registry)}\n"
        if m_npm_registry else ""
    )
    # Same registry export, but inlined into the macOS admin-prompt command line
    # (osascript does not inherit the launcher's env).
    elevated_npm_env = (
        f" && export NPM_CONFIG_REGISTRY={_sh_squote(m_npm_registry)}"
        if m_npm_registry else ""
    )

    if method in ("docker", "docker-compose"):
        # Container form: the image is built LOCALLY on the host from the two
        # role binaries (execution + management) + the Dockerfile/entrypoint
        # served by this service — nothing is pulled from a public registry.
        # Both binaries' download URLs come from version.json (GitHub direct
        # links, per-platform newest version); the script picks the linux arch
        # of the host. The management binary is needed even for execution nodes
        # so the same local image can host child management nodes / reuse layers.
        return f"""#!/usr/bin/env bash
# agent-compose node one-click installer ({role} · {method}).
set -euo pipefail

# curl | bash inherits the caller's cwd. If that directory was removed during a
# reinstall, bash reports getcwd/cannot-access-parent-directories and later jobs
# inherit the same invalid cwd. Start installation from the user's home instead.
cd "${{HOME:-/}}" 2>/dev/null || cd /

SERVER={q_server}
NODE_ID={q_node}
NODE_SECRET={q_secret}
NODE_ROLE={q_role}
BASE={q_base}
IMAGE={q_image}
PROXY_MODE={q_pmode}
PROXY_URL={q_purl}
PROXY_URL_PREFIX={q_pprefix}
: "${{IMAGE:={_DEFAULT_NODE_IMAGE}}}"

# 入驻排障第一行：这台机器下载走哪条出口路由。network 模式 URL 可能带凭据，
# 打印前抹成「scheme://****@host」。纯 bash 参数展开，不用 sed —— sed 的反向
# 引用写进 Python f-string 会被当成八进制转义吃掉。
case "$PROXY_URL" in
  *://*@*) PROXY_URL_SHOW="${{PROXY_URL%%://*}}://****@${{PROXY_URL#*@}}" ;;
  *)       PROXY_URL_SHOW="$PROXY_URL" ;;
esac
echo "==> egress proxy: mode=${{PROXY_MODE:-direct}} url=$PROXY_URL_SHOW prefix=$PROXY_URL_PREFIX"

# Proxy for GitHub downloads, baked from the server's global node egress proxy.
# Empty PROXY_MODE means direct. network uses curl --proxy; url_prefix prepends
# a mirror/reverse-proxy base to the asset URL. --progress-bar shows a live bar
# for the large binaries; -s is dropped for that reason (keep -f/-L).
download() {{
  local url="$1" dest="$2"
  if [ "$PROXY_MODE" = "url_prefix" ] && [ -n "$PROXY_URL_PREFIX" ]; then
    url="${{PROXY_URL_PREFIX%/}}/${{url#/}}"
  fi
  echo "    download: $url"
  if [ "$PROXY_MODE" = "network" ] && [ -n "$PROXY_URL" ]; then
    curl -fL --progress-bar --proxy "$PROXY_URL" "$url" -o "$dest"
  else
    curl -fL --progress-bar "$url" -o "$dest"
  fi
}}

# Per-platform GitHub download URLs for the two role binaries (from
# node-releases/version.json, same source as upgrade). Empty = no published
# version covers that platform.
{docker_exec_lines}
{docker_mgmt_lines}
# Universal runtime archive is baked into the image on the first build.
RT_URL={q_rt_url}
RT_SHA={q_rt_sha}

if ! command -v docker >/dev/null 2>&1; then
  echo "error: docker is required for the {method} method" >&2
  exit 1
fi

# ── build the node image locally (once per host) ──────────────────────────────
echo "==> [1/3] 准备节点镜像（首次需本地构建）"
if [ "${{AGENT_COMPOSE_NODE_REBUILD:-}}" = "1" ] || ! docker image inspect "$IMAGE" >/dev/null 2>&1; then
  arch="$(uname -m)"
  case "$arch" in
    x86_64|amd64) arch="amd64" ;;
    arm64|aarch64) arch="arm64" ;;
    *) echo "error: unsupported arch '$arch' for the node image" >&2; exit 1 ;;
  esac

  case "$arch" in
    amd64) exec_url="$URL_LINUX_AMD64"; mgmt_url="$MGMT_URL_LINUX_AMD64" ;;
    arm64) exec_url="$URL_LINUX_ARM64"; mgmt_url="$MGMT_URL_LINUX_ARM64" ;;
  esac
  if [ -z "$exec_url" ] || [ -z "$mgmt_url" ]; then
    echo "error: 当前没有支持 linux/$arch 的节点发行版本，请在市场管理页上传该平台版本" >&2
    exit 1
  fi
  if [ -z "$RT_URL" ]; then
    echo "error: 当前没有已发布的 agent-compose runtime，无法构建完整节点镜像" >&2
    exit 1
  fi

  build_dir="$(mktemp -d)"
  trap 'rm -rf "$build_dir"' EXIT

  echo "downloading node binaries (linux/$arch) ..."
  download "$exec_url" "$build_dir/node-execution"
  download "$mgmt_url" "$build_dir/agent-compose-node-management"
  # 镜像 bake runtime：Dockerfile 会把通用 node-runtime.tar.gz 解压进镜像 state 目录并
  # 装齐编辑器 CLI，执行节点首次注册即带 runtime_version/providers，不卡审批门禁。
  # 与二进制同一条 download()（同代理同镜像源），校验失败即中止 build。
  echo "downloading agent-compose runtime (universal) ..."
  download "$RT_URL" "$build_dir/node-runtime.tar.gz"
  if [ -n "$RT_SHA" ]; then
    # docker 形态只在 Linux 宿主机构建，sha256sum 必有（standalone 的 portable
    # sha256() 定义在本分支之后，这里直接用）。
    _rt_actual="$(sha256sum "$build_dir/node-runtime.tar.gz" | awk '{{print $1}}')"
    if [ "$_rt_actual" != "$RT_SHA" ]; then
      echo "error: agent-compose runtime 下载校验失败 ($_rt_actual != $RT_SHA)" >&2
      exit 1
    fi
  fi
  # Dockerfile/entrypoint are served by ai-lubricant (not GitHub release assets),
  # so they deliberately stay direct to BASE; the proxy only routes GitHub.
  curl -fsSL "$BASE/api/v1/public/nodes/docker/Dockerfile" -o "$build_dir/Dockerfile"
  curl -fsSL "$BASE/api/v1/public/nodes/docker/entrypoint.sh" -o "$build_dir/entrypoint.sh"

  echo "building node image $IMAGE (bakes runtime + editor CLIs; first build may take minutes) ..."
  docker build{docker_build_args} -t "$IMAGE" "$build_dir"
  rm -rf "$build_dir"
  trap - EXIT
else
  echo "node image $IMAGE already present; skipping build (AGENT_COMPOSE_NODE_REBUILD=1 to force)"
fi

CONTAINER="agent-compose-node"
echo "==> [2/3] 清理旧容器（若有）"
if docker inspect "$CONTAINER" >/dev/null 2>&1; then
  if [ "${{AGENT_COMPOSE_NODE_REPLACE:-}}" != "1" ]; then
    if [ -r /dev/tty ]; then
      printf "An Agent Compose node container already exists. Replace its local node data? [y/N]: " >/dev/tty
      IFS= read -r answer </dev/tty || true
      case "${{answer:-}}" in y|Y|yes|YES) ;; *) echo "cancelled; existing container was left unchanged"; exit 0 ;; esac
    else
      echo "error: existing node container found; set AGENT_COMPOSE_NODE_REPLACE=1 for an approved non-interactive replacement" >&2
      exit 1
    fi
  fi
  docker rm -f "$CONTAINER" >/dev/null
fi
echo "==> [3/3] 启动节点容器"
docker run -d \\
  --name "$CONTAINER" \\
  --restart always \\
  -v /var/run/docker.sock:/var/run/docker.sock \\
  -e AGENT_COMPOSE_SERVER="$SERVER" \\
  -e AGENT_COMPOSE_NODE_ID="$NODE_ID" \\
  -e AGENT_COMPOSE_NODE_SECRET="$NODE_SECRET" \\
  -e AGENT_COMPOSE_NODE_ROLE="$NODE_ROLE" \\
  -e AGENT_COMPOSE_AGENT_IMAGE="$IMAGE" \\
{docker_run_npm_env}  "$IMAGE"
echo "agent-compose node container '$CONTAINER' started (docker logs -f $CONTAINER)"
"""

    # Standalone form: download the matching binary, persist credentials with
    # --install --install-only, then install one host-wide daemon and start it.
    return f"""#!/usr/bin/env bash
# agent-compose node one-click installer ({role} · standalone).
set -euo pipefail

# curl | bash inherits the caller's cwd. If that directory was removed during a
# reinstall, bash reports getcwd/cannot-access-parent-directories and later jobs
# inherit the same invalid cwd. Start installation from the user's home instead.
cd "${{HOME:-/}}" 2>/dev/null || cd /

# 现代一键安装：脚本只负责「下载本机平台的节点程序 + runtime、落 PATH、写
# 固定 launcher」，**不再烘服务端地址、也不再落节点凭证**。安装完由操作者在这台
# 机器上运行 `agent-compose-node setup`（交互式录入 server URL / node id / secret）
# 再 `agent-compose-node start` 拉起。这样一个二进制可连任意服务端、可换服务端，
# 不绑定入驻那一刻的地址。
PROXY_MODE={q_pmode}
PROXY_URL={q_purl}
PROXY_URL_PREFIX={q_pprefix}

# 入驻排障第一行：这台机器下载走哪条出口路由。network 模式 URL 可能带凭据，
# 打印前抹成「scheme://****@host」。纯 bash 参数展开，不用 sed —— sed 的反向
# 引用写进 Python f-string 会被当成八进制转义吃掉。
case "$PROXY_URL" in
  *://*@*) PROXY_URL_SHOW="${{PROXY_URL%%://*}}://****@${{PROXY_URL#*@}}" ;;
  *)       PROXY_URL_SHOW="$PROXY_URL" ;;
esac
echo "==> egress proxy: mode=${{PROXY_MODE:-direct}} url=$PROXY_URL_SHOW prefix=$PROXY_URL_PREFIX"

# --progress-bar 给大文件（node 程序 ~15MB、runtime ~55MB）一条实时进度条；去掉
# -s（-s 会连进度表一起静默），保留 -f（HTTP 错误即失败）/ -L（跟随重定向）。
download() {{
  local url="$1" dest="$2"
  if [ "$PROXY_MODE" = "url_prefix" ] && [ -n "$PROXY_URL_PREFIX" ]; then
    url="${{PROXY_URL_PREFIX%/}}/${{url#/}}"
  fi
  echo "    download: $url"
  if [ "$PROXY_MODE" = "network" ] && [ -n "$PROXY_URL" ]; then
    curl -fL --progress-bar --proxy "$PROXY_URL" "$url" -o "$dest"
  else
    curl -fL --progress-bar "$url" -o "$dest"
  fi
}}

# 入驻进度：每个阶段前打印 ``==> [n/总] 说明``，让 ``curl | bash`` 的用户一眼看到
# 当前走到第几步、还剩几步。总步数固定（见下面 step 调用），失败即中止不影响计数。
STEP_TOTAL=4
STEP_NO=0
step() {{
  STEP_NO=$((STEP_NO + 1))
  printf '\n==> [%d/%d] %s\n' "$STEP_NO" "$STEP_TOTAL" "$1"
}}
# node-releases/version.json, same source as upgrade).
{linux_lines}
{darwin_lines}
# Universal agent-compose runtime archive (node-runtime.tar.gz, platform-
# independent — the node runs it with the host's Node.js). Downloaded at install
# time so the node reports runtime_version on first register — otherwise the
# approve gate deadlocks (runtime can only be pushed after approval, but
# approval requires runtime_version). Empty URL = no published runtime.
{rt_lines}

os="$(uname -s | tr '[:upper:]' '[:lower:]')"
arch="$(uname -m)"
case "$os" in
  linux) os="linux" ;;
  darwin) os="darwin" ;;
  *) echo "error: unsupported OS '$os'; use the Docker method or install manually" >&2; exit 1 ;;
esac
case "$arch" in
  x86_64|amd64) arch="amd64" ;;
  arm64|aarch64) arch="arm64" ;;
  *) echo "error: unsupported arch '$arch'" >&2; exit 1 ;;
esac

# url/sha 必须先初始化：set -u 下若 case 落空（理论不可能，os/arch 已归一化为四组合），
# 引用未赋值变量会直接把脚本打死在 unbound variable，而不是走到下面的友好报错。
url=""; sha=""
case "$os/$arch" in
  linux/amd64)   url="$URL_LINUX_AMD64";   sha="$SHA_LINUX_AMD64" ;;
  linux/arm64)   url="$URL_LINUX_ARM64";   sha="$SHA_LINUX_ARM64" ;;
  darwin/amd64)  url="$URL_DARWIN_AMD64";  sha="$SHA_DARWIN_AMD64" ;;
  darwin/arm64)  url="$URL_DARWIN_ARM64";  sha="$SHA_DARWIN_ARM64" ;;
esac
rt_url="$RT_URL"
rt_sha="$RT_SHA"
if [ -z "$url" ]; then
  echo "error: 当前没有支持 $os/$arch 的节点发行版本。请联系服务器管理员到「资源管理 → 市场拉取代理」配置代理，让服务器自动下载节点包" >&2
  exit 1
fi

step "检测系统架构：${{os}}/${{arch}}"

# Portable SHA-256: macOS 没有 sha256sum（自带 shasum -a 256）；两个都没有就报错。
# 之前直接调 sha256sum，在 Mac 上 `set -e` + `$(sha256sum …)` 命令替换直接把脚本
# 跪在「line 77: sha256sum: command not found」，下载校验这步整段走不下去。
sha256() {{
  if command -v sha256sum >/dev/null 2>&1; then sha256sum "$1" | awk '{{print $1}}';
  elif command -v shasum >/dev/null 2>&1; then shasum -a 256 "$1" | awk '{{print $1}}';
  else echo "error: 无 sha256 工具（sha256sum/shasum 都没有）" >&2; return 1; fi
}}

# 安装目录：默认 $HOME/.agent-compose（bin/ state/ work/ 三个子目录都落在它下面）。
# 有 tty 时交互提示，回车=用默认；无 tty（curl|bash 管道、ssh -c、cron 等无控制
# 终端的自动化场景）走默认。AGENT_COMPOSE_NODE_HOME 环境变量可绕过提示（自动化用），
# 优先级：env > 输入 > 默认。docker / docker-compose 形态不走本分支，只 standalone 提示。
default_root="$HOME/.agent-compose"
if [ -n "${{AGENT_COMPOSE_NODE_HOME:-}}" ]; then
  root="${{AGENT_COMPOSE_NODE_HOME%/}}"
else
  root="$default_root"
  # 同时检查可读可写 + 用 read 自身成败兜底：有的环境 -r /dev/tty 为真但实际无控制
  # 终端（如本仓库的 bash 工具沙箱），printf/read 会失败——此时不要卡住，落回默认。
  if [ -r /dev/tty ] && [ -w /dev/tty ]; then
    printf "安装目录（回车用默认 %s）: " "$default_root" >/dev/tty 2>/dev/null || true
    _answer=""
    IFS= read -r _answer </dev/tty 2>/dev/null || _answer=""
    [ -n "$_answer" ] && root="${{_answer%/}}"
  fi
fi
[ -n "$root" ] || root="$default_root"
bindir="${{AGENT_COMPOSE_NODE_BIN_DIR:-$root/bin}}"
state_dir="${{AGENT_COMPOSE_NODE_STATE_DIR:-$root/state}}"
work_root="${{AGENT_COMPOSE_NODE_WORK_ROOT:-$root/work}}"
mkdir -p "$bindir" "$state_dir" "$work_root"
binary="$bindir/{binary_name}"

step "下载节点程序 {binary_name} (${{os}}/${{arch}})"
download "$url" "$binary"
chmod +x "$binary"
if [ -n "$sha" ]; then
  actual="$(sha256 "$binary")"
  if [ "$actual" != "$sha" ]; then
    echo "error: 下载校验失败 ($actual != $sha)" >&2
    exit 1
  fi
  echo "    校验通过 (sha256 $sha)"
fi

# Install the universal agent-compose-runtime archive (node-runtime.tar.gz,
# platform-independent) before the first register. pack-release.sh creates a
# tar.gz whose top-level directory is exactly ``runtime/``; extract it into the
# install root's state/ subdir so RuntimeDir() (= stateDir/runtime) sees
# runtime/dist/cli.js. stateDir 由 launcher 导出的 AGENT_COMPOSE_NODE_STATE_DIR
# 指向 $root/state，与这里解压位置一致。
if [ -z "$rt_url" ]; then
  echo "error: 当前没有已发布的 agent-compose runtime（node-runtime.tar.gz）。请联系服务器管理员到「资源管理 → 市场拉取代理」配置代理，让服务器自动下载" >&2
  exit 1
fi
mkdir -p "$state_dir"
rt_archive="$state_dir/runtime.tar.gz.new"
rt_stage="$state_dir/runtime-stage.new"
rm -f "$rt_archive"
rm -rf "$rt_stage"
step "下载并解压 agent-compose runtime（通用包）"
download "$rt_url" "$rt_archive"
if [ -n "$rt_sha" ]; then
  actual="$(sha256 "$rt_archive")"
  if [ "$actual" != "$rt_sha" ]; then
    echo "error: agent-compose runtime 下载校验失败 ($actual != $rt_sha)" >&2
    rm -f "$rt_archive"
    exit 1
  fi
  echo "    校验通过 (sha256 $rt_sha)"
fi
mkdir -p "$rt_stage"
if ! tar -xzf "$rt_archive" -C "$rt_stage"; then
  echo "error: agent-compose runtime 解压失败" >&2
  rm -f "$rt_archive"
  rm -rf "$rt_stage"
  exit 1
fi
if [ ! -f "$rt_stage/runtime/dist/cli.js" ]; then
  echo "error: agent-compose runtime 归档缺少 runtime/dist/cli.js" >&2
  rm -f "$rt_archive"
  rm -rf "$rt_stage"
  exit 1
fi
rm -rf "$state_dir/runtime"
mv "$rt_stage/runtime" "$state_dir/runtime"
rm -f "$rt_archive"
rm -rf "$rt_stage"

# 不在这里杀旧节点：node 二进制的 setup/rebind 自带优雅换绑（AcquireInstance
# replace=true）——读 owner.json 校验后给旧进程发 SIGTERM，等它 drain 会话、清
# owner.json 并释放 flock，最多等 10s。之前这里直接按名字杀进程，旧节点来不及清
# owner.json，新二进制 trustedOwner 校验到 PID 已死直接报
# 「another node holds the host lock but its process could not be verified」，
# 表现为重新入驻提示「节点被锁」。残留锁的手工清理：rm state 目录下 owner.json。

# 节点凭证与身份（server/node_id/secret）由操作者随后在这台机器上用
# `agent-compose-node setup` 交互式录入（脚本本身不携带任何地址/凭证）。这里只
# 写固定 launcher：它读 AGENT_COMPOSE_NODE_STATE_DIR 指向的 config.json，setup
# 写好之后 launcher 才有东西可读。
step "写入启动脚本与开机自启"
cat > "$root/start-node.sh" <<'LAUNCHER'
#!/usr/bin/env bash
set -euo pipefail
# A startup shell may inherit a cwd that the installer just replaced/removed. Bash
# emits `getcwd: cannot access parent directories` before the node can log anything.
# Move to a durable, known-existing directory before resolving launcher-relative paths.
cd "$(dirname "$0")"
# Fixed Agent Compose node launcher. Credentials are read from the saved config.
export AGENT_COMPOSE_NODE_STATE_DIR="__STATE_DIR__"
{standalone_npm_env}echo "[$(date '+%Y-%m-%d %H:%M:%S')] starting node: cwd=$PWD state=$AGENT_COMPOSE_NODE_STATE_DIR config=$AGENT_COMPOSE_NODE_STATE_DIR/config.json" >&2
if [ ! -f "$AGENT_COMPOSE_NODE_STATE_DIR/config.json" ]; then
  echo "node launcher: config missing (run: agent-compose-node setup): $AGENT_COMPOSE_NODE_STATE_DIR/config.json" >&2
  exit 2
fi
# macOS: the iOS 17.0–17.3 kernel tunnel needs root, so a manual start must run
# elevated too — otherwise the node comes up non-root and those iPhones can never
# get a tunnel. When not already root, re-exec through the macOS admin prompt
# (osascript) and detach; the elevated instance installs the root LaunchDaemon
# on startup, so subsequent boots need no prompt. Under launchd (root daemon) or
# sudo this branch is skipped entirely.
if [ "$(uname -s)" = "Darwin" ] && [ "$(id -u)" != "0" ]; then
  echo "node launcher: macOS 需要管理员权限启动节点（iOS 17.0–17.3 内核隧道要求 root），即将弹出系统授权框…" >&2
  _log="$AGENT_COMPOSE_NODE_STATE_DIR/logs/launcher-elevated.log"
  mkdir -p "$(dirname "$_log")"
  exec /usr/bin/osascript -e "do shell script \"cd '$PWD' && export AGENT_COMPOSE_NODE_STATE_DIR='$AGENT_COMPOSE_NODE_STATE_DIR' && export AGENT_COMPOSE_ELEVATED_USER_HOME='$HOME'{elevated_npm_env} && nohup ./bin/{binary_name} >>'$_log' 2>&1 &\" with administrator privileges"
fi
exec "./bin/{binary_name}"
LAUNCHER
sed -i.bak "s#__STATE_DIR__#$state_dir#g" "$root/start-node.sh"
rm -f "$root/start-node.sh.bak"
chmod +x "$root/start-node.sh"

step "注册开机自启（节点尚未配置前不会真正拉起）"
if command -v systemctl >/dev/null 2>&1 && systemctl --user show >/dev/null 2>&1; then
  mkdir -p "$HOME/.config/systemd/user"
  cat > "$HOME/.config/systemd/user/agent-compose-node.service" <<'UNIT'
[Unit]
Description=Agent Compose node
After=network-online.target

[Service]
Type=simple
ExecStart=__ROOT__/start-node.sh
Restart=on-failure
RestartSec=5

[Install]
WantedBy=default.target
UNIT
  sed -i.bak "s#__ROOT__#$root#g" "$HOME/.config/systemd/user/agent-compose-node.service"
  rm -f "$HOME/.config/systemd/user/agent-compose-node.service.bak"
  systemctl --user daemon-reload
  # 只 enable（登录自启），不 --now：此刻 config.json 还不存在（凭证由 setup 录入），
  # 立即启动只会让 launcher 报「config missing」退出。setup 完成后再 start。
  systemctl --user enable agent-compose-node.service >/dev/null 2>&1 || true
  echo "installed the agent-compose-node systemd user service (enabled for login)."
  echo "  unit: $HOME/.config/systemd/user/agent-compose-node.service"
  echo "  logs: systemctl --user status agent-compose-node.service"
else
  # No usable systemd user session (macOS, or a systemd-less linux): the node
  # binary manages its own launchd/autostart entry on first interactive start.
  # Do NOT start it here — config.json does not exist until `setup` runs.
  echo "autostart: not configured yet — run `agent-compose-node setup` then `agent-compose-node start`"
fi

echo ""
echo "==> [$STEP_NO/$STEP_TOTAL] install complete"
echo "agent-compose node program installed to: $root"
echo "  binary : $bindir/{binary_name}"
echo "  runtime: $state_dir/runtime/dist/cli.js"
echo ""
echo "Next steps (no server address or credential is baked into this installer):"
echo "  1. In the console, add a node to get its node id + secret."
echo "  2. Run:  agent-compose-node setup    (paste server URL, node id, secret)"
echo "  3. Run:  agent-compose-node start    (start the node in the background)"
echo "Manage later with: agent-compose-node start|stop|restart|status"
"""


def render_install_bat(
    bootstrap: dict,
    *,
    public_base_url: str,
    assets: dict[tuple[str, str], dict] | None = None,
    runtime_assets: dict[tuple[str, str], dict] | None = None,
    proxy_fields: dict | None = None,
    mirror_fields: dict | None = None,
) -> str:
    """Render a Windows batch installer for a credentialed node.

    The script downloads the Windows binary for the host's architecture and the
    one platform-independent ``node-runtime.tar.gz`` shared by all node roles
    that run agent sessions (execution/management). ``ios_host`` only needs its
    dedicated node-ios binary and does not install the runtime.

    Downloads come from ``node-releases/version.json`` direct links (the same
    source as upgrade). ``assets`` is the per-platform
    ``{(os, arch) -> {version, url, sha256}}`` map for this role's binary; the
    script picks the Windows amd64 or arm64 URL based on
    ``PROCESSOR_ARCHITECTURE`` and errors out when no published version covers
    the detected arch (no server-side mirror fallback). ``runtime_assets`` maps
    every platform key to the same universal runtime entry (see
    ``_collect_install_assets``); one ``RT_URL``/``RT_SHA`` covers all arches.
    """
    node_id = str(bootstrap.get("node_id") or "")
    secret = str(bootstrap.get("secret") or "")
    server_url = str(bootstrap.get("server_url") or "")
    role = str(bootstrap.get("role") or "execution") or "execution"
    base = (public_base_url or "").rstrip("/")
    assets = assets or {}
    runtime_assets = runtime_assets or {}

    # The role-specific binaries are named after their role (see
    # ``nodes/build.sh``); they take no ``--role`` flag. ios_host runs the
    # dedicated node-ios binary — falling through to node-execution would
    # install a binary that never speaks the device-control pairing stack.
    binary_name = (
        "node-ios" if role == "ios_host"
        else "agent-compose-node-management" if role == "management"
        else "node-execution"
    )

    amd64 = assets.get(("windows", "amd64"), {})
    arm64 = assets.get(("windows", "arm64"), {})
    url_amd64 = str(amd64.get("url") or "")
    sha_amd64 = str(amd64.get("sha256") or "")
    url_arm64 = str(arm64.get("url") or "")
    sha_arm64 = str(arm64.get("sha256") or "")
    # node-runtime.tar.gz 是平台无关的通用包，所有 Windows 架构共用同一个 URL/SHA。
    rt_entry = runtime_assets.get(("windows", "amd64")) or runtime_assets.get(("linux", "amd64")) or {}
    rt_url = str(rt_entry.get("url") or "")
    rt_sha = str(rt_entry.get("sha256") or "")
    proxy_fields = proxy_fields or {}
    proxy_mode = str(proxy_fields.get("proxy_mode") or "")
    proxy_url = str(proxy_fields.get("proxy_url") or "")
    proxy_url_prefix = str(proxy_fields.get("proxy_url_prefix") or "")
    # 镜像源（MIRROR_MODE=cn 时非空）：Windows 节点不 docker build，只给固定 runner
    # 注 NPM_CONFIG_REGISTRY（运行时装/升级编辑器 CLI 走国内 npm 源）。海外为空 =
    # 渲染结果与改前逐字节一致。
    mirror_fields = mirror_fields or {}
    m_npm_registry = str(mirror_fields.get("npm_registry") or "")
    # 写进固定 runner 的 set 行：runner 是重启后由计划任务拉起的进程环境，镜像源必须
    # 持久化在那里，不能只在安装进程里 set。
    win_npm_runner_line = (
        f'>>"%RUNNER%" echo set "NPM_CONFIG_REGISTRY={m_npm_registry}"\n' if m_npm_registry else ""
    )

    # Values are generated from UUID/base32/HTTP inputs. Keep them in `set "..."`
    # assignments so spaces in a deployment URL do not split the command.

    # Put %LOCALAPPDATA%\agent-compose\bin on the user PATH and write an
    # agent-compose-node.cmd shim there, so the operator can run the node's
    # command-line entry points (setup / start / stop / restart) by name instead
    # of hunting for the .exe. The PATH update + shim write run as a PowerShell
    # Base64 payload (UTF-16LE): PowerShell single-quoted strings take %* and
    # %~dp0 literally, which is exactly what a generated .cmd needs. Doing the
    # shim with `>>file echo ... %%*` instead fails under cmd (measured).
    # Prepending to the *user* PATH (idempotent, case-insensitive) rather than
    # `setx` avoids setx's 1024-char truncation and machine-PATH merge. Both
    # steps are best-effort: they only matter for fresh shells and must never
    # fail an otherwise-good install.
    ps_path_script = (
        "$ErrorActionPreference='SilentlyContinue';"
        "$bin=[Environment]::GetFolderPath('LocalApplicationData')+'\\agent-compose\\bin';"
        "$cur=[Environment]::GetEnvironmentVariable('Path','User');"
        "if($null -eq $cur){$cur=''};"
        "$parts=@($cur -split ';' | Where-Object {$_ -ne ''});"
        "$hit=$false; foreach($p in $parts){ if($p.TrimEnd('\\') -ieq $bin){ $hit=$true } };"
        "if(-not $hit){"
        "[Environment]::SetEnvironmentVariable('Path',((@($bin)+$parts) -join ';'),'User')"
        "};"
        # Shims are ASCII with CRLF (Set-Content array form) so cmd parses them
        # cleanly. %~dp0 = the bin dir the shim lives in; %* forwards args.
        "$shim=Join-Path $bin 'agent-compose-node.cmd';"
        "$lines=@('@echo off',"
        "'rem Agent Compose node entry point. Credentials come from the saved config.',"
        f"'\"%~dp0{binary_name}.exe\" %*');"
        "Set-Content -Path $shim -Value $lines -Encoding ASCII"
    )
    ps_path_b64 = base64.b64encode(ps_path_script.encode("utf-16-le")).decode("ascii")
    ps_path_cmd = (
        f"powershell.exe -NoProfile -ExecutionPolicy Bypass -EncodedCommand {ps_path_b64}"
        " >nul 2>&1\r\n"
        "if errorlevel 1 echo warning: could not add the node bin dir to the user PATH >&2"
    )

    return f"""@echo off
setlocal EnableExtensions DisableDelayedExpansion
rem Agent Compose node Windows installer ({role}).
rem Installs ONE host-wide node program + runtime, one launcher and one logon
rem task. It bakes NO server address and NO credentials: after this finishes the
rem operator runs `agent-compose-node setup` to paste the server URL, node id and
rem secret from the console. Migrates any older per-node tasks to the fixed task.
rem
rem Progress markers are ASCII only: cmd.exe parses .bat with the OEM codepage,
rem so Chinese in the source would mangle.
set "BASE={base}"
set "ROOT=%LOCALAPPDATA%\\agent-compose"
set "BINDIR=%ROOT%\\bin"
set "RUNNER=%ROOT%\\start-node.cmd"
set "BINARY=%BINDIR%\\{binary_name}.exe"
set "URL_AMD64={url_amd64}"
set "SHA_AMD64={sha_amd64}"
set "URL_ARM64={url_arm64}"
set "SHA_ARM64={sha_arm64}"
set "RT_URL={rt_url}"
set "RT_SHA={rt_sha}"
set "PROXY_MODE={proxy_mode}"
set "PROXY_URL={proxy_url}"
set "PROXY_URL_PREFIX={proxy_url_prefix}"
set "TASK=agent-compose-node"
set "CONFIG=%APPDATA%\\agent-compose\\node\\config.json"
set "STATE_DIR=%APPDATA%\\agent-compose\\node"
set "RT_DIR=%STATE_DIR%\\runtime"

rem First troubleshooting line: print the egress route the downloads below use.
rem proxy_url is already in plain text in this .bat (the operator's own proxy,
rem baked server-side); echoing it back to this operator's console leaks nothing.
echo ==^> egress proxy: mode=%PROXY_MODE% url=%PROXY_URL% prefix=%PROXY_URL_PREFIX%

if not exist "%ROOT%" mkdir "%ROOT%"
if not exist "%BINDIR%" mkdir "%BINDIR%"
where curl.exe >nul 2>&1
if errorlevel 1 (
  echo error: curl.exe is required on Windows 10/11 >&2
  exit /b 1
)
where tar.exe >nul 2>&1
if errorlevel 1 (
  echo error: tar.exe is required on Windows 10/11 to install agent-compose runtime >&2
  echo Install a current Windows 10/11 tar tool, then rerun this installer. >&2
  exit /b 1
)

rem Pick the download URL for this machine's arch from version.json (direct link
rem or the local server mirror). An empty URL means no published version covers
rem that arch - fail loudly so the operator can upload it.
rem The runtime (node-runtime.tar.gz) is platform-independent: one URL for all.
echo.
echo ==^> [1/4] detect system arch
set "URL="
set "SHA="
if /I "%PROCESSOR_ARCHITECTURE%"=="AMD64" (
  set "URL=%URL_AMD64%"
  set "SHA=%SHA_AMD64%"
) else if /I "%PROCESSOR_ARCHITECTURE%"=="ARM64" (
  set "URL=%URL_ARM64%"
  set "SHA=%SHA_ARM64%"
)
if not defined URL (
  echo error: unrecognized Windows arch "%PROCESSOR_ARCHITECTURE%" >&2
  exit /b 1
)
if "%URL%"=="" (
  echo error: no published node release covers Windows %PROCESSOR_ARCHITECTURE% >&2
  echo Ask the server administrator to configure a marketplace pull proxy under >&2
  echo "Resource Management -^> Marketplace pull proxy" so the server can download it. >&2
  exit /b 1
)
if "%RT_URL%"=="" (
  echo error: no published agent-compose runtime archive >&2
  echo Ask the server administrator to configure a marketplace pull proxy under >&2
  echo "Resource Management -^> Marketplace pull proxy" so the server can download it. >&2
  exit /b 1
)

echo.
echo This installer installs the Agent Compose node program on this computer.
echo Old local node data, legacy scheduled tasks and node processes under
echo %BINDIR% will be replaced. Server-side node records are NOT deleted.
echo.
set "NEEDS_CONFIRM=0"
if exist "%CONFIG%" set "NEEDS_CONFIRM=1"
schtasks.exe /Query /TN "%TASK%" >nul 2>&1 && set "NEEDS_CONFIRM=1"
schtasks.exe /Query /FO CSV /NH 2>nul | findstr /I /C:"agent-compose-node-node-" >nul 2>&1 && set "NEEDS_CONFIRM=1"
if not "%NEEDS_CONFIRM%"=="1" goto :confirmed
set "ANSWER=N"
set /p "ANSWER=Replace old local node data with a fresh install? [y/N]: "
if /I "%ANSWER%"=="y" goto :confirmed
if /I "%ANSWER%"=="yes" goto :confirmed
echo Cancelled. Existing node data was not changed.
exit /b 0
:confirmed

rem We do NOT force-kill the old node here: the node binary's own takeover
rem (AcquireInstance replace=true) reads owner.json, verifies, then taskkill
rem /PID (no /F, i.e. WM_CLOSE) and waits for the old node to drain sessions,
rem clear owner.json and release its lock (10s max). A hard kill here left
rem owner.json pointing at a dead PID, so the new binary's trustedOwner check
rem failed with a spurious "node locked" on reinstall.

echo migrating old startup tasks...
schtasks.exe /Delete /F /TN "%TASK%" >nul 2>&1
for /f "tokens=1 delims=," %%T in ('schtasks.exe /Query /FO CSV /NH 2^>nul ^| findstr /I /C:"agent-compose-node-node-"') do schtasks.exe /Delete /F /TN %%~T >nul 2>&1
del /q "%ROOT%\\run-node-*.bat" >nul 2>&1

echo ==^> [2/4] download node program
echo downloading {binary_name}...
set "DL_URL=%URL%"
set "DL_PROXY="
if /I "%PROXY_MODE%"=="url_prefix" if not "%PROXY_URL_PREFIX%"=="" (
  set "DL_URL=%PROXY_URL_PREFIX%/%URL%"
)
if /I "%PROXY_MODE%"=="network" if not "%PROXY_URL%"=="" set "DL_PROXY=--proxy %PROXY_URL%"
echo     download: %DL_URL%
rem GitHub release downloads can fail transiently (curl exit 52 "Empty reply
rem from server", 55/56 resets). Retry up to 3 times with a 3s gap before failing
rem the whole install; each attempt rewrites the .new from scratch so a
rem half-written file never reaches the checksum step.
set "ATTEMPT=0"
:nx_bin_retry
set /a ATTEMPT+=1
del /q "%BINARY%.new" >nul 2>&1
curl.exe -fL --progress-bar --connect-timeout 30 --max-time 1800 %DL_PROXY% "%DL_URL%" -o "%BINARY%.new"
if not errorlevel 1 goto :nx_bin_done
echo warning: node program download failed, retry... >&2
if %ATTEMPT% GEQ 3 goto :nx_bin_giveup
ping -n 4 127.0.0.1 >nul
goto :nx_bin_retry
:nx_bin_giveup
del /q "%BINARY%.new" >nul 2>&1
echo error: failed to download the node program >&2
exit /b 1
:nx_bin_done
if not "%SHA%"=="" (
  rem certutil prints line1=header, line2=hash, line3=completed message.
  rem The hash check runs inside a parenthesized block, so plain %ACTUAL%
  rem expands at parse time before the for-loop sets it and would always
  rem read empty. Enable delayed expansion for this block and use !ACTUAL! so
  rem the value set by the for-loop is read at run time.
  setlocal EnableDelayedExpansion
  set "ACTUAL="
  for /f "skip=1 tokens=* delims=" %%H in ('certutil.exe -hashfile "%BINARY%.new" SHA256') do if not defined ACTUAL set "ACTUAL=%%H"
  set "ACTUAL=!ACTUAL: =!"
  if /I not "!ACTUAL!"=="%SHA%" goto :bin_mismatch
  endlocal
  goto :bin_ok
)
goto :bin_ok
:bin_mismatch
del /q "%BINARY%.new" >nul 2>&1
echo error: node program checksum mismatch >&2
echo   expected %SHA% >&2
echo   actual !ACTUAL! >&2
endlocal
exit /b 1
:bin_ok
move /y "%BINARY%.new" "%BINARY%" >nul
if errorlevel 1 (
  echo error: failed to install the node program >&2
  exit /b 1
)

rem Install the matching agent-compose-runtime archive before the first register.
rem pack-release.sh produces a tar.gz whose top-level directory is exactly
rem "runtime/" - extract it into Go's stateDir so RuntimeDir sees
rem runtime/dist/cli.js and the node reports runtime_version on its first
rem register. Without this the approve gate deadlocks: runtime can only be
rem pushed after approval, but approval requires runtime_version.
echo ==^> [3/4] download + extract agent-compose runtime
echo downloading agent-compose runtime...
set "RT_DL_URL=%RT_URL%"
set "RT_ARCHIVE=%STATE_DIR%\\runtime.tar.gz.new"
set "RT_STAGE=%STATE_DIR%\\runtime-stage.new"
set "RT_DL_PROXY="
if not exist "%STATE_DIR%" mkdir "%STATE_DIR%"
del /q "%RT_ARCHIVE%" >nul 2>&1
rmdir /s /q "%RT_STAGE%" >nul 2>&1
rem Resolve the download URL + proxy the same way the binary download does:
rem url_prefix rewrites the URL in place; network sets a --proxy flag. curl is
rem then run ONCE outside any if-block so its errorlevel is reliable (cmd's
rem "if A if B (X) else (Y)" binds the else to the inner if, silently skipping
rem the download when the outer condition is false).
if /I "%PROXY_MODE%"=="url_prefix" if not "%PROXY_URL_PREFIX%"=="" set "RT_DL_URL=%PROXY_URL_PREFIX%/%RT_URL%"
if /I "%PROXY_MODE%"=="network" if not "%PROXY_URL%"=="" set "RT_DL_PROXY=--proxy %PROXY_URL%"
echo     download: %RT_DL_URL%
rem Same transient-failure retry as the node program download above.
set "ATTEMPT=0"
:nx_rt_retry
set /a ATTEMPT+=1
del /q "%RT_ARCHIVE%" >nul 2>&1
curl.exe -fL --progress-bar --connect-timeout 30 --max-time 1800 %RT_DL_PROXY% "%RT_DL_URL%" -o "%RT_ARCHIVE%"
if not errorlevel 1 goto :nx_rt_done
echo warning: agent-compose runtime download failed, retry... >&2
if %ATTEMPT% GEQ 3 goto :nx_rt_giveup
ping -n 4 127.0.0.1 >nul
goto :nx_rt_retry
:nx_rt_giveup
del /q "%RT_ARCHIVE%" >nul 2>&1
echo error: failed to download the agent-compose runtime >&2
exit /b 1
:nx_rt_done
if not "%RT_SHA%"=="" (
  rem certutil prints line1=header, line2=hash, line3=completed message.
  rem The hash check runs inside a parenthesized block, so plain %ACTUAL%
  rem expands at parse time before the for-loop sets it. Enable delayed
  rem expansion and use !ACTUAL! so the for-loop value is read at run time.
  setlocal EnableDelayedExpansion
  set "ACTUAL="
  for /f "skip=1 tokens=* delims=" %%H in ('certutil.exe -hashfile "%RT_ARCHIVE%" SHA256') do if not defined ACTUAL set "ACTUAL=%%H"
  set "ACTUAL=!ACTUAL: =!"
  if /I not "!ACTUAL!"=="%RT_SHA%" goto :rt_mismatch
  endlocal
  goto :rt_extract
)
goto :rt_extract
:rt_mismatch
del /q "%RT_ARCHIVE%" >nul 2>&1
echo error: agent-compose runtime checksum mismatch >&2
echo   expect: %RT_SHA% >&2
echo   actual: !ACTUAL! >&2
endlocal
exit /b 1
:rt_extract
mkdir "%RT_STAGE%" 2>nul
rem Windows bsdtar treats a "C:\\path" archive argument as a host:path remote
rem spec because of the drive-letter colon, and --force-local double-escapes the
rem backslashes (surfaces as "Cannot open: C\\:\\Users..."). Pushd into the state
rem dir and use relative archive + -C paths so no drive colon reaches tar.
pushd "%STATE_DIR%"
tar.exe -xzf "runtime.tar.gz.new" -C "runtime-stage.new"
set "RT_TAR_EXIT=%errorlevel%"
popd
if not "%RT_TAR_EXIT%"=="0" (
  del /q "%RT_ARCHIVE%" >nul 2>&1
  rmdir /s /q "%RT_STAGE%" >nul 2>&1
  echo error: failed to extract the agent-compose runtime archive >&2
  exit /b 1
)
if not exist "%RT_STAGE%\\runtime\\dist\\cli.js" (
  del /q "%RT_ARCHIVE%" >nul 2>&1
  rmdir /s /q "%RT_STAGE%" >nul 2>&1
  echo error: agent-compose runtime archive is missing runtime\\dist\\cli.js >&2
  exit /b 1
)
rmdir /s /q "%RT_DIR%" >nul 2>&1
move /y "%RT_STAGE%\\runtime" "%RT_DIR%" >nul
del /q "%RT_ARCHIVE%" >nul 2>&1
rmdir /s /q "%RT_STAGE%" >nul 2>&1

rem The node binary owns the persisted credential write + host-wide single-
rem instance lock, and reads them from the user's saved config. This installer
rem deliberately bakes NEITHER a server address NOR a credential: the operator
rem runs `agent-compose-node setup` after this finishes to enter them. The
rem runtime was already extracted to the state dir above.
echo ==^> [4/4] register autostart + put the command on PATH

rem One fixed, secret-free launcher. Reinstalling with a different role overwrites
rem it so the single logon task always starts the current node.
>"%RUNNER%" echo @echo off
>>"%RUNNER%" echo rem Fixed Agent Compose node launcher. Credentials are read from the saved config.
{win_npm_runner_line}>>"%RUNNER%" echo "%BINARY%"

rem Replace every old per-node task with one stable per-user login task.
schtasks.exe /Create /F /SC ONLOGON /RL LIMITED /TN "%TASK%" /TR "cmd.exe /d /c call \\\"%RUNNER%\\\"" >nul
if errorlevel 1 (
  echo error: failed to register the node in Task Scheduler >&2
  exit /b 1
)

rem A stable on-PATH command: the PowerShell step writes agent-compose-node.cmd
rem into BINDIR (forwarding to the role binary with arg passthrough) and prepends
rem BINDIR to the user PATH, so `agent-compose-node setup|start|stop|restart`
rem works from any fresh shell. No desktop shortcut is created.
{ps_path_cmd}

echo.
echo ==^> install complete
echo Agent Compose node program installed.
echo   task:     %TASK% ^(logon autostart^)
echo   launcher: %RUNNER%
echo   binary:   %BINARY%
echo   command:  agent-compose-node ^(in a NEW terminal; %BINDIR% was added to the user PATH^)
echo.
echo Next steps (run in a NEW terminal):
echo   1. Generate the node id + secret in the console (the "add node" dialog).
echo   2. agent-compose-node setup    ^(paste the server URL, node id, secret^)
echo   3. agent-compose-node start     ^(start the node in the background^)
echo Manage later with: agent-compose-node start ^| stop ^| restart ^| status
endlocal
"""


class NodesServiceError(RuntimeError):
    """Domain error with a stable ``reason`` for the route layer to map."""

    def __init__(self, reason: str, message: str = "") -> None:
        super().__init__(message or reason)
        self.reason = reason


def _maybe_uuid(value: str | None) -> uuid.UUID | None:
    if not value:
        return None
    try:
        return uuid.UUID(str(value))
    except (ValueError, AttributeError, TypeError):
        return None


class NodesService:
    """Storage-side node↔group bindings + agent-compose control-plane proxy."""

    def __init__(self) -> None:
        # 异步编辑器安装任务强引用（asyncio 不持有运行中 task 的引用，
        # 不保存会被 GC 掉——任务半路消失的经典坑）。
        self._install_tasks: dict[tuple[str, str], asyncio.Task] = {}

    # ── admin: node control plane (in-process NodeService) ──────────────────

    async def list_nodes(self, status: str | None = None) -> dict:
        """List all known nodes (optionally filtered by status)."""
        client = get_local_node_client()
        nodes = await client.list_nodes(status)
        return {"nodes": nodes}

    async def list_all_machines(self) -> dict:
        """设置页「运维 → 机器」：全平台机器的扁平列表（跨项目/跨用户）。

        「机器」不是节点管理页那张管理节点树——它就是一台机器一行的扁平台账：
        台账里有什么列什么，再补运营视角的归属列（agent_count=该机器上的环境数
        即智能体数、creator_id=创建者、editor_occupancy=编辑器占用）。纯只读。
        """
        live_map, control_plane_online = await self._live_node_map_ex()
        await self._attach_editor_occupancy(live_map)
        machines = [dict(info) for info in live_map.values()]
        await self._attach_agent_counts(machines)
        machines.sort(key=lambda n: str(n.get("node_name") or n.get("node_id") or ""))
        return {"machines": machines, "control_plane_online": control_plane_online}

    async def get_node_if_exists(self, node_id: str) -> dict | None:
        """Look up one node in the authoritative control-plane ledger."""
        client = get_local_node_client()
        nodes = await client.list_nodes()
        wanted = (node_id or "").strip()
        return next((node for node in nodes if node.get("node_id") == wanted), None)

    async def get_node_detail(self, node_id: str) -> dict:
        """单节点详情 + 服务端算好的版本判定（节点程序 / runtime 两条线 + 编辑器）。

        节点详情弹框打开、升级/装编辑器后回调都调这个接口，拿到该节点最新快照以及
        runtime 与节点程序各自的 current/latest/needs_upgrade。前端不再自己拿全局
        version.json 错误地把节点程序版本当 runtime 版本比——判定统一在服务端完成。
        ``editors`` 块同理由服务端算好：节点上报的 ``editor_version_*`` 对比 npm
        dist-tags 目录（editor_release_catalog 定时刷新），机器详情页据此显示
        「能否升级」与最新版本号。节点不存在返回 NodesServiceError(not_found)。
        """
        wanted = (node_id or "").strip()
        node = await self.get_node_if_exists(wanted)
        if node is None:
            raise NodesServiceError("not_found", f"节点 {wanted} 不存在")
        caps = node.get("capabilities") or {}
        os_name = str(caps.get("os") or "").strip()
        arch = str(caps.get("arch") or "").strip()
        node_role = str(node.get("role") or node.get("node_role") or "").strip()

        import node_release_catalog as nrc
        from . import editor_release_catalog as erc

        latest = await nrc.get_latest_release()
        if os_name and arch:
            upgrade = nrc.node_upgrade_status(
                latest,
                node_role=node_role,
                os_name=os_name,
                arch=arch,
                current_node_version=str(caps.get("client_version") or ""),
                current_runtime_version=str(caps.get("runtime_version") or ""),
            )
        else:
            # 节点尚未上报 os/arch：无法选平台资产，给出空判定（消费侧据此不显示升级）。
            upgrade = {
                "stale": bool(latest.get("stale")),
                "node_program": {"current": "", "latest": "", "installed": False, "needs_upgrade": False},
                "runtime": {"current": "", "latest": "", "installed": False, "needs_upgrade": False},
                "can_upgrade": False,
            }
        # 编辑器最新版本判定（npm dist-tags 目录是内存快照，这里零 IO）。
        editors = erc.editor_upgrade_status_for(caps)
        return {"node": node, "upgrade": upgrade, "editors": editors}

    async def onboard_node(
        self,
        role: str = "execution",
        startup_method: str = "standalone",
        node_name: str | None = None,
        manager_node_id: str | None = None,
        labels: dict[str, str] | None = None,
        proxy_config_id: str = "",
    ) -> dict:
        """Pre-create a pending node and mint its one-time TOTP secret + install command."""
        client = get_local_node_client()
        return await client.onboard_node(
            role=role,
            startup_method=startup_method,
            node_name=node_name,
            manager_node_id=manager_node_id,
            labels=labels,
            proxy_config_id=proxy_config_id,
        )

    async def approve_node(self, node_id: str) -> dict:
        client = get_local_node_client()
        result = await client.approve_node(node_id)
        # 内置运行时默认安装：审批通过即后台部署（装托管 Python → 传服务 →
        # venv → pip → 启动 → healthz）。best-effort——部署失败只落日志与
        # 进度快照，绝不影响审批结果；节点页仍可手动重试。
        await self._maybe_auto_deploy_lubricant(node_id, result)
        return result

    async def _maybe_auto_deploy_lubricant(self, node_id: str, approved: dict) -> None:
        if not config.settings.ai_lubricant_auto_deploy:
            return
        try:
            node = await self.get_node_if_exists(node_id)
        except Exception:  # noqa: BLE001 - 审批已成功，自动部署的预检失败不影响
            node = None
        if not node or not node.get("connected"):
            logger.info("[nodes] auto-deploy lubricant skipped: node {} offline", node_id)
            return
        if str(node.get("role") or "") != "execution":
            return
        try:
            await self.start_editor_install(node_id, "lubricant")
            logger.info("[nodes] auto-deploy lubricant started for node {}", node_id)
        except NodesServiceError as exc:
            # 已在跑（幂等受理）/端口占用等：照常落进度快照，审批不受影响。
            logger.info("[nodes] auto-deploy lubricant not started for {}: {}", node_id, exc.message)
        except Exception:  # noqa: BLE001
            logger.warning("[nodes] auto-deploy lubricant failed to start: {}", node_id, exc_info=True)

    async def revoke_node(self, node_id: str) -> dict:
        client = get_local_node_client()
        return await client.revoke_node(node_id)

    async def reset_node_credential(self, node_id: str, server_url: str = "") -> dict:
        """为同一节点轮换密钥（置新 secret + 踢线），并把新凭证落进 bootstrap。

        为什么复用保存 bootstrap：重置后节点多半要在机器上重跑一次安装/配置
        （``install.bat`` / ``install.sh`` 按 node_id 渲染），把新 secret 写进
        短期 Redis 记录，能让「重置 → 在该机器贴安装命令」这条路径继续可用，
        与入驻同口径。到期的旧 bootstrap 会被覆盖；Redis 失败只告警，不影响
        已完成的轮换（控制面此时已落新密钥）。
        """
        client = get_local_node_client()
        result = await client.reset_node_credential(node_id)
        if result.get("secret"):
            try:
                row = await self.get_node_if_exists(node_id)
                await save_node_bootstrap(
                    node_id,
                    secret=result["secret"],
                    server_url=server_url,
                    role=str((row or {}).get("role") or "execution"),
                    startup_method=str((row or {}).get("startup_method") or "standalone"),
                    proxy_config_id=str((row or {}).get("proxy_config_id") or ""),
                )
            except Exception:  # noqa: BLE001 — bootstrap 是便利件，失败不影响轮换
                logger.warning("[nodes] failed to save bootstrap after credential reset for {}", node_id, exc_info=True)
        return result

    async def _delete_bindings_for_node(self, node_id: str) -> int:
        """Delete the local ownership row for a control-plane node that is gone.

        2026-11 分组退役：旧 GroupNode 授权表已删除，这里只剩 NodeOwner 归属行。
        残留归属行会让 my-nodes 列出「点进去 404」的幽灵机器，可见性与权限必须同源。
        """
        nid = (node_id or "").strip()
        try:
            deleted = await NodeOwner.filter(node_id=nid).delete()
        except Exception as exc:  # noqa: BLE001 - control-plane mutation already committed
            logger.warning("[nodes] cleanup owner for {} failed: {}", node_id, exc)
            return 0
        if deleted:
            logger.info("[nodes] removed {} owner row(s) for deleted node {}", deleted, node_id)
        return int(deleted or 0)

    async def delete_node(self, node_id: str) -> dict:
        """Hard-delete a node and remove every local group binding to it."""
        client = get_local_node_client()
        result = await client.delete_node(node_id)
        if result.get("deleted"):
            await self._delete_bindings_for_node(node_id)
            try:
                from .shell_approval_service import clear_node_policy

                await clear_node_policy(node_id)
            except Exception as exc:  # noqa: BLE001 - control-plane mutation already committed
                logger.warning("[nodes] cleanup shell approval for {} failed: {}", node_id, exc)
        return result

    async def revoke_onboard_node(self, node_id: str) -> dict:
        client = get_local_node_client()
        result = await client.revoke_onboard_node(node_id)
        # Unregistered onboard rows are physically deleted; registered rows are
        # merely revoked and must stay bound so users can see the revoked state.
        if result.get("deleted"):
            await self._delete_bindings_for_node(node_id)
        return result

    async def move_node(self, node_id: str, manager_node_id: str) -> dict:
        """把执行节点挪到另一个管理节点下。返回归一化节点信息。"""
        client = get_local_node_client()
        return await client.move_node(node_id, manager_node_id)

    async def rename_node(self, node_id: str, node_name: str) -> dict:
        """改机器显示名（node_server 台账权威值）。返回归一化节点信息。"""
        client = get_local_node_client()
        return await client.rename_node(node_id, node_name)

    async def get_public_ip_lookup_config(self) -> dict:
        client = get_local_node_client()
        return await client.get_public_ip_lookup_config()

    async def update_public_ip_lookup_config(
        self, ipv4_urls: list[str], ipv6_urls: list[str]
    ) -> dict:
        client = get_local_node_client()
        return await client.update_public_ip_lookup_config(ipv4_urls, ipv6_urls)

    async def get_node_proxy_config(self, node_id: str) -> dict:
        """读取节点绑定的出口代理（proxy_config_id + 解析后的三字段）。"""
        client = get_local_node_client()
        return await client.get_node_proxy_config(node_id)

    async def update_node_proxy_config(self, node_id: str, proxy_config_id: str = "") -> dict:
        """设置节点绑定的出口代理并推送给该在线节点；空 id 即直连。

        离线节点下次连上时由 NodeConnect 的 node_proxy_config_frame 补发。
        """
        client = get_local_node_client()
        return await client.update_node_proxy_config(node_id, proxy_config_id)

    async def resolved_proxy_fields_for(self, proxy_config_id: str) -> dict:
        """安装脚本烘焙代理用：解析单个 proxy_config_id，返回 network/url_prefix 三字段。

        安装阶段节点尚未连接，无法接收推送的代理；服务端把该节点绑定的
        ``proxy_config_id`` 解析后烘焙进 install 脚本。只存 id 引用而非解析
        后的带密 URL，代理池条目改了密码/地址下一次 install 自动生效。

        空/未知/解析失败都退化为空字典（直连），安装永不因代理问题 500。
        ``node`` 隧道模式对节点自身下载无意义，resolve_proxy 会拒绝，这里
        同样降级为直连——onboard 时应已校验拦截，这里是兜底。
        """
        from node_upgrade_targets import UpgradeTargetError, resolve_proxy

        try:
            return await resolve_proxy(proxy_config_id)
        except UpgradeTargetError:
            logger.debug("[nodes] install proxy resolve failed", exc_info=True)
            return {}

    async def set_node_capacity(self, node_id: str, capacity: dict | None) -> dict:
        """Set a node's operator-configured capacity limits (count/CPU/memory)."""
        client = get_local_node_client()
        return await client.set_node_capacity(node_id, capacity)

    async def manage_editor(self, node_id: str, editor: str, action: str) -> dict:
        """在某个在线节点上安装/升级/卸载一个编辑器 CLI（见 SUPPORTED_EDITORS）。

        ``editor == "lubricant"`` 是内置运行时（不是可安装的 CLI）：install/upgrade
        走 :func:`lubricant_runtime_deploy.deploy_lubricant_runtime` 的幂等部署编排
        （装托管 Python → 推服务文件 → venv → 拉起 → 健康确认），uninstall 走
        :func:`lubricant_runtime_deploy.uninstall_lubricant_runtime`（停服 → 删服务
        目录 → 清台账）。管理端安装路由没有 SUPPORTED_EDITORS 白名单，这里不接住的
        话请求会穿透到 Go 节点，editorRegistry 没有这一行，错误被映射成 404——
        用户看到的是页面 404 而不是原因。install 与 upgrade 同义：部署本身幂等，
        healthz 已 200 就直接返回「已在运行」。
        """
        if (editor or "").strip().lower() == "lubricant":
            from .lubricant_runtime_deploy import deploy_lubricant_runtime, uninstall_lubricant_runtime

            verb = (action or "").strip().lower()
            if verb == "uninstall":
                return await uninstall_lubricant_runtime(node_id)
            # install 幂等短路（healthz 200 = 已在运行）；upgrade 是「重部署」：
            # force 跳过短路，停旧进程 → 重推服务文件 → 重启 → 健康确认。
            # 服务端代码更新后，节点上跑的是部署副本——只有 upgrade 能收敛它。
            return await deploy_lubricant_runtime(
                node_id, force=verb == "upgrade"
            )
        # 国内部署时下发 npmmirror 源：节点装 claude/codex 等 CLI 的 npm 命令
        # 显式带 --registry，不再依赖节点安装时烘焙进环境的 NPM_CONFIG_REGISTRY
        # （旧节点/手动安装的节点可能没有）。海外 mirror_settings() 为空 → 不注入。
        registry = str(config.settings.mirror_settings().get("npm_registry") or "")
        client = get_local_node_client()
        return await client.manage_editor(node_id, editor, action, registry=registry)

    async def uninstall_editor(self, node_id: str, editor: str) -> dict:
        """卸载节点上的一个编辑器 CLI 或内置运行时（uninstall 语义的总入口）。

        与安装不同，卸载多一道**占用守卫**：该节点上还有绑定同 provider 的编辑器
        实例（editors 表 node_id 指向它、未删除）时拒绝——CLI 没了那些编辑器会话
        全部起不来，必须先把编辑器迁走/删除。内置运行时（lubricant）同样受守卫
        （它在 providers 里以 ``lubricant`` 声明、编辑器表 provider 不用这个键，
        所以守卫实际只对 CLI 编辑器生效）。

        卸载是同步长请求（npm rm -g 秒级~分钟级，lubricant 停服+删目录也快），
        不像安装那样需要受理+轮询；但 lubrincat 编排多步，仍复用 install_progress
        快照让前端有据可读。
        """
        node_id = (node_id or "").strip()
        editor = (editor or "").strip().lower()
        if not node_id:
            raise NodesServiceError("invalid_argument", "node_id 必填")
        if not editor:
            raise NodesServiceError("invalid_argument", "editor 必填")
        if editor != "lubricant" and editor not in SUPPORTED_EDITORS:
            raise NodesServiceError("invalid_argument", f"不支持该编辑器：{editor}")
        node = await self.get_node_if_exists(node_id)
        if node is None:
            raise NodesServiceError("not_found", f"节点 {node_id} 不存在")
        if not node.get("connected"):
            raise NodesServiceError("failed_precondition", "节点离线，无法远程卸载")
        await self._assert_editor_not_bound(node_id, editor)

        if editor == "lubricant":
            from .lubricant_runtime_deploy import uninstall_lubricant_runtime

            install_progress.start(node_id, editor, action="uninstall")
            try:
                result = await uninstall_lubricant_runtime(node_id)
                install_progress.complete(node_id, editor, message="内置运行时已卸载")
                return result
            except Exception as exc:  # noqa: BLE001 - 失败折进快照再抛
                install_progress.fail(node_id, editor, str(exc) or type(exc).__name__)
                raise
        return await self.manage_editor(node_id, editor, "uninstall")

    async def _assert_editor_not_bound(self, node_id: str, editor: str) -> None:
        """卸载守卫：该节点上仍有绑定同 provider 的编辑器实例时抛 failed_precondition。

        editors 表的 provider 键与 CLI 的 provider 键同源（claude/codex/opencode/cursor）；
        lubricant 不是编辑器 provider（内置运行时），守卫对它恒放行。
        """
        if editor == "lubricant":
            return
        from db import PostgresClient

        counts = await PostgresClient.count_editors_by_node([node_id])
        if int(counts.get(node_id, 0) or 0) <= 0:
            return
        bound = await PostgresClient.list_editors_on_node(node_id)
        same_provider = [row for row in bound if str(row.get("provider") or "").strip().lower() == editor]
        if same_provider:
            names = "、".join(str(row.get("name") or row.get("id")) for row in same_provider[:5])
            raise NodesServiceError(
                "failed_precondition",
                f"该机器上还有 {len(same_provider)} 个绑定 {editor} 的编辑器（{names}），"
                "请先删除或迁移这些编辑器，再卸载 CLI",
            )

    # ── 异步编辑器安装（进度可轮询）──────────────────────────────────────────

    async def start_editor_install(self, node_id: str, editor: str) -> dict:
        """受理一次编辑器/内置运行时安装，立即返回；真实安装跑后台任务。

        历史痛点：安装是同步长请求——npm 装 claude 数分钟、lubricant 部署
        15 分钟，网关 600s 直接 504，用户看到「一直无法成功」而节点侧其实
        还在跑。现在 POST 只返回受理，进度经 :meth:`editor_install_status`
        轮询（快照在 :mod:`install_progress`，与升级进度同口径：内存态、
        重启即失；终态后保留供前端读到结果）。
        """
        node_id = (node_id or "").strip()
        editor = (editor or "").strip().lower()
        if not node_id:
            raise NodesServiceError("invalid_argument", "node_id 必填")
        if not editor:
            raise NodesServiceError("invalid_argument", "editor 必填")
        node = await self.get_node_if_exists(node_id)
        if node is None:
            raise NodesServiceError("not_found", f"节点 {node_id} 不存在")
        if not node.get("connected"):
            raise NodesServiceError("failed_precondition", "节点离线，无法远程安装")
        if install_progress.running(node_id, editor):
            # 幂等受理：已经在跑就复用同一个任务，不重复下发。
            return {"node_id": node_id, "editor": editor, "accepted": True, "already_running": True}

        install_progress.start(node_id, editor)
        self._install_tasks[node_id, editor] = asyncio.create_task(
            self._run_editor_install(node_id, editor),
            name=f"editor-install:{node_id}:{editor}",
        )
        return {"node_id": node_id, "editor": editor, "accepted": True}

    async def _run_editor_install(self, node_id: str, editor: str) -> None:
        """后台安装任务：推进进度快照，失败把节点端真实原因折进快照。"""
        try:
            if editor == "lubricant":
                from .lubricant_runtime_deploy import deploy_lubricant_runtime

                def on_stage(stage: str, message: str, percent: int) -> None:
                    install_progress.advance(node_id, editor, stage, message, percent=percent)

                result = await deploy_lubricant_runtime(node_id, on_stage=on_stage)
                install_progress.complete(
                    node_id,
                    editor,
                    version=str((result or {}).get("version") or ""),
                    message="内置运行时已部署并健康（/healthz 200）",
                )
                return
            install_progress.advance(
                node_id, editor, "installing", f"节点执行 {editor} 安装命令（npm/官方命令）", percent=-1
            )
            result = await self.manage_editor(node_id, editor, "install")
            version = str((result or {}).get("version") or "")
            install_progress.advance(node_id, editor, "verifying", "探测安装后的版本", percent=-1)
            install_progress.complete(node_id, editor, version=version)
        except Exception as exc:  # noqa: BLE001 - 后台任务必须把失败折进快照
            logger.warning("[nodes] editor install failed node={} editor={}: {}", node_id, editor, exc)
            install_progress.fail(node_id, editor, str(exc) or f"{type(exc).__name__}")
        finally:
            self._install_tasks.pop((node_id, editor), None)

    async def editor_install_status(self, node_id: str, editor: str) -> dict:
        """轮询安装进度；从未受理过 → not_found（前端静默当「暂无进度」）。"""
        snap = install_progress.get(node_id, (editor or "").strip().lower())
        if snap is None:
            raise NodesServiceError("not_found", f"节点 {node_id} 没有 {editor} 的安装进度记录")
        return snap

    # ── 异步宿主工具安装（Node.js / Python，进度可轮询）──────────────────────

    async def start_host_tool_install(
        self, node_id: str, tool: str, *, proxy_config_id: str = ""
    ) -> dict:
        """受理一次宿主工具安装，立即返回；下载/解压/校验跑后台任务。

        历史痛点：宿主工具安装是同步长请求——归档 ~60MB，节点直连源站超时时
        一次会挂 ~690s 再回 500（2026-11-09 实测 python-build-standalone 超时
        690s），响应里只有一句 internal，前端既没进度也看不到原因。现在受理
        即返回，阶段与失败原因都落在 :mod:`install_progress` 快照里。
        """
        node_id = (node_id or "").strip()
        tool = (tool or "").strip().lower()
        if not node_id:
            raise NodesServiceError("invalid_argument", "node_id 必填")
        if tool not in ("nodejs", "python", "adb"):
            raise NodesServiceError("invalid_argument", "不支持该宿主工具")
        node = await self.get_node_if_exists(node_id)
        if node is None:
            raise NodesServiceError("not_found", f"节点 {node_id} 不存在")
        if not node.get("connected"):
            raise NodesServiceError("failed_precondition", "节点离线，无法远程安装")
        if install_progress.running(node_id, tool):
            return {"node_id": node_id, "tool": tool, "accepted": True, "already_running": True}

        install_progress.start(node_id, tool, action="install_host_tool")
        self._install_tasks[node_id, tool] = asyncio.create_task(
            self._run_host_tool_install(node_id, tool, proxy_config_id=proxy_config_id),
            name=f"host-tool-install:{node_id}:{tool}",
        )
        return {"node_id": node_id, "tool": tool, "accepted": True}

    async def _run_host_tool_install(
        self, node_id: str, tool: str, *, proxy_config_id: str = ""
    ) -> None:
        try:
            target = {"nodejs": "Node.js（含 npm）", "python": "托管 Python", "adb": "Android 平台工具（adb）"}.get(tool, tool)
            install_progress.advance(
                node_id, tool, "downloading",
                f"节点下载并安装{target}归档（下载+解压约 1-5 分钟，源站慢时更久）",
                percent=-1,
            )
            result = await self.install_host_tool(node_id, tool, proxy_config_id=proxy_config_id)
            version = str(
                (result or {}).get("node_version")
                or (result or {}).get("python_version")
                or ""
            )
            install_progress.complete(node_id, tool, version=version, message=f"{target} 已安装")
        except Exception as exc:  # noqa: BLE001 - 后台任务必须把失败折进快照
            logger.warning("[nodes] host tool install failed node={} tool={}: {}", node_id, tool, exc)
            install_progress.fail(node_id, tool, str(exc) or f"{type(exc).__name__}")
        finally:
            self._install_tasks.pop((node_id, tool), None)

    async def host_tool_install_status(self, node_id: str, tool: str) -> dict:
        """轮询宿主工具安装进度；从未受理过 → not_found。"""
        snap = install_progress.get(node_id, (tool or "").strip().lower())
        if snap is None:
            raise NodesServiceError("not_found", f"节点 {node_id} 没有 {tool} 的安装进度记录")
        return snap

    async def refresh_node_labels(self, node_id: str) -> dict:
        """让在线节点重新探测全部能力标签（无需重启节点进程）。

        控制台节点详情「刷新标签」按钮走这里：运维者在节点主机上装/卸了
        编辑器、host tool 或改了 --labels 后，点一下即可让注册口径的能力
        快照即时更新。节点回复与注册时同构的 NodeCapabilities，控制面合并
        进存量 capabilities（保留 role/hostname/server_seen_address 等服务端
        簿记）。
        """
        client = get_local_node_client()
        return await client.refresh_node_labels(node_id)

    async def install_host_tool(
        self, node_id: str, tool: str, *, proxy_config_id: str = ""
    ) -> dict:
        """让在线节点安装宿主级运行依赖（nodejs 归档安装 / xcode 检测引导）。

        环境面板 / 审批弹窗的「安装」按钮走这里。nodejs：节点进程无需 root，
        装 nodejs.org 官方归档并前置 PATH（节点端 InstallHostTool 帧处理），
        审批硬门禁缺 node/npm 时也能点——控制面守卫与 manage_editor 同口径
        （在线即可，不卡审批）。xcode 是**检测型**工具：Xcode 为 App Store
        专供（~7GB、Apple ID、交互式许可），节点无法自动下载——下发后节点只
        做 xcodebuild 探测，已装则 ok，未装则 ack 带上「为什么不能自动装 + 手动
        步骤」的原因，前端原样展示。

        nodejs 的下载地址不再凭命名规则拼接（Go 的 GOARCH 是 amd64，Node 官方
        归档叫 x64，拼出来必 404），而是调镜像真实清单解析：拉
        ``{mirror}/v{version}/SHASUMS256.txt``（nodejs.org/npmmirror 布局一致
        的权威文件列表），按节点 os/arch 挑出确实存在的归档名并取 sha256
        （节点端就不再抓 SHASUMS 兜底）。解析经节点将使用的同一条代理路线。

        "python" 分支同理：python-build-standalone latest release 的
        ``sha256sums`` 清单按节点 os/arch 解析 install_only 归档直链 + sha256
        （内置运行时部署的前置依赖；节点端 Go 安装器解压后回 ack，随后
        refresh_node_labels 会出现 managed_python_path / python_version 标签）。
        """
        node = await self.get_node_if_exists(node_id)
        if node is None:
            raise NodesServiceError("not_found", f"节点 {node_id} 不存在")
        caps = node.get("capabilities") or {}
        os_name = str(caps.get("os") or "").strip()
        arch = str(caps.get("arch") or "").strip()
        if not os_name or not arch:
            raise NodesServiceError("invalid_argument", "节点尚未上报 os/arch，无法选择安装方式")

        if tool == "xcode":
            # 异步任务模式（2026-09 定稿）：解析 xcodereleases 目录 → .xip 直链
            # → 下发 HostToolJob 帧，节点后台下载/解压/激活，进度经事件帧轮询。
            # 旧的同步 InstallHostTool 检测仍可用，但不再是主入口。
            if os_name != "darwin":
                raise NodesServiceError("invalid_argument", "Xcode 仅可安装在 macOS 节点上")
            return await self.start_xcode_install_job(node_id, proxy_config_id=proxy_config_id)

        # 没显式传代理就用节点常驻绑定；再空才直连（与 upgrade_node 同规则）。
        # 显式直连哨兵 __direct__ 非空，会原样进 resolve_proxy，由其兜底为
        # {"proxy_mode": "direct"}（见 node_upgrade_targets.resolve_proxy）。
        chosen_proxy_id = (proxy_config_id or "").strip() or str(node.get("proxy_config_id") or "")
        from node_upgrade_targets import UpgradeTargetError, resolve_nodejs_asset, resolve_proxy

        try:
            proxy_fields = await resolve_proxy(chosen_proxy_id)
        except Exception as exc:
            raise NodesServiceError("invalid_argument", str(exc)) from exc

        if tool == "python":
            return await self._install_python_host_tool(
                node_id, version="", os_name=os_name, arch=arch,
                proxy_fields=proxy_fields, proxy_config_id=chosen_proxy_id,
            )

        if tool == "adb":
            # Android platform-tools：dl.google.com 只有 latest 直链（无版本清单、
            # 无 SHA256 清单），节点端走 TLS + zip CRC；url_prefix 代理照例重写。
            from node_upgrade_targets import resolve_adb_asset

            try:
                asset = resolve_adb_asset(os_name, proxy_fields)
            except UpgradeTargetError as exc:
                raise NodesServiceError("invalid_argument", str(exc)) from exc
            client = get_local_node_client()
            result = await client.install_host_tool(node_id, "adb", target={
                "target_version": asset.get("target_version") or "latest",
                "download_url": asset["download_url"],
                "sha256": asset.get("sha256") or "",
                **proxy_fields,
            })
            # ack 后立刻重探标签：adb_version 落地即「Android 自动认领」对该节点
            # 自动生效（自动认领循环以这个标签做门禁）。
            try:
                await self.refresh_node_labels(node_id)
            except Exception as exc:  # noqa: BLE001 — 标签重探失败不影响安装结果
                logger.warning(
                    "[nodes] refresh labels after adb install failed node={}: {}", node_id, exc
                )
            return result

        version = (config.settings.agent_compose_nodejs_version or "").strip()
        mirror = (config.settings.agent_compose_nodejs_mirror or "https://nodejs.org/dist").rstrip("/")
        if not version or not mirror:
            raise NodesServiceError("failed_precondition", "服务端未配置 Node.js 版本/镜像")
        try:
            asset = await resolve_nodejs_asset(mirror, version, os_name, arch, proxy_fields)
        except UpgradeTargetError as exc:
            raise NodesServiceError("invalid_argument", str(exc)) from exc
        target = {
            "target_version": version,
            "download_url": asset["download_url"],
            "sha256": asset["sha256"],
            **proxy_fields,
        }
        client = get_local_node_client()
        return await client.install_host_tool(node_id, tool, target=target)

    async def _install_python_host_tool(
        self,
        node_id: str,
        *,
        version: str = "",
        os_name: str,
        arch: str,
        proxy_fields: dict,
        proxy_config_id: str = "",
    ) -> dict:
        """托管 Python 安装（内置运行时部署的第 2 步；也可从 host-tools 路由直达）。

        清单解析失败/节点平台不支持按 invalid_argument 报（与 nodejs 资产解析
        同口径）。ack 成功后立刻 refresh_node_labels——managed_python_path/
        python_version 两个标签是后续 venv/启动编排的输入，必须当次请求可见，
        不能等节点 10 分钟的周期性能力上报。
        """
        from .lubricant_runtime_deploy import LubricantAssetError, resolve_python_asset

        wanted = (
            str(version or "").strip()
            or (config.settings.ai_lubricant_python_version or "").strip()
            or "3.12"
        )
        mirror = (
            config.settings.ai_lubricant_python_mirror or ""
        ).strip() or "https://github.com/astral-sh/python-build-standalone"
        try:
            asset = await resolve_python_asset(mirror, wanted, os_name, arch, proxy_fields)
        except LubricantAssetError as exc:
            raise NodesServiceError("invalid_argument", str(exc)) from exc
        # mirror 已是加速前缀时，download_url 已经是节点可直接 GET 的地址；
        # 把 url_prefix 从帧里剔掉，否则节点端会再叠一层前缀（双重前缀必 404）。
        # network（真 http 代理）对任何 URL 都成立，保留。
        frame_proxy = dict(proxy_fields)
        if not mirror.startswith("https://github.com/") and frame_proxy.get("proxy_mode") == "url_prefix":
            frame_proxy.pop("proxy_url_prefix", None)
            frame_proxy.pop("proxy_mode", None)
        target = {
            "target_version": wanted,
            "download_url": asset["download_url"],
            "sha256": asset["sha256"],
            **frame_proxy,
        }
        client = get_local_node_client()
        result = await client.install_host_tool(node_id, "python", target=target)
        try:
            labels = (await self.refresh_node_labels(node_id)).get("labels") or {}
        except RPCError:
            # 刷新失败不推翻安装事实：标签最迟随节点周期性能力上报补齐。
            logger.warning("[nodes] python installed but label refresh failed: {}", node_id)
            labels = {}
        return {
            **result,
            "python_path": str(labels.get("managed_python_path") or "").strip(),
            "python_version": str(labels.get("python_version") or "").strip(),
        }

    # ── 异步 Xcode 安装任务（xcodereleases 目录解析 + HostToolJob 帧下发） ──────

    async def start_xcode_install_job(
        self, node_id: str, *, target_version: str = "", proxy_config_id: str = ""
    ) -> dict:
        """启动一次 Xcode 自动安装任务（异步任务模式，立即返回 job_id）。

        版本与 .xip 直链在服务端解析（xcodereleases.com 目录，TTL 缓存）：
        target_version 为空时取配置默认（XCODE_TARGET_VERSION，默认 latest =
        最新非 beta 且兼容节点 macOS 的版本）。下载一律直连：.xip 最终 302
        到 Apple 官方 CDN，节点直连即可，且 12GB 归档过代理易被截断/改写
        （「archive is damaged」的实测根因）。proxy_config_id 仅保留 API 兼容，
        实际被忽略——目录直连拉取，任务帧显式 proxy_mode="direct" 覆盖节点
        端残留的代理快照。job_id 由数据侧铸造（前缀 htj-），节点受理 ack 后
        立刻返回，进度/结果走事件与 result 帧，前端用 get_xcode_install_job
        轮询、cancel_xcode_install_job 取消。
        """
        node = await self.get_node_if_exists(node_id)
        if node is None:
            raise NodesServiceError("not_found", f"节点 {node_id} 不存在")
        caps = node.get("capabilities") or {}
        if str(caps.get("os") or "").strip().lower() != "darwin":
            raise NodesServiceError("invalid_argument", "Xcode 仅可安装在 macOS 节点上")

        # Xcode 的 .xip 最终 302 到 Apple 官方 CDN，节点直连下载——不经任何
        # 出口代理（12GB 大文件过代理被截断/改写是「archive is damaged」的
        # 头号成因，且该链路已实测可直连）。proxy_config_id 仍接受（API 兼容）
        # 但被忽略：目录直连拉取，任务帧显式带 proxy_mode="direct"，覆盖节点
        # 端可能残留的代理快照回退。
        proxy_fields: dict = {"proxy_mode": "direct"}
        desired = (target_version or "").strip() or str(
            config.settings.xcode_target_version or "latest"
        )
        from . import xcode_releases

        try:
            target = await xcode_releases.resolve(desired, proxy_fields=proxy_fields)
        except xcode_releases.XcodeReleasesError as exc:
            raise NodesServiceError("invalid_argument", str(exc)) from exc

        job_id = f"htj-{uuid.uuid4().hex[:12]}"
        client = get_local_node_client()
        result = await client.start_host_tool_job(
            node_id,
            job_id,
            tool="xcode",
            target_version=target["target_version"],
            download_url=target["download_url"],
            download_size_bytes=int(target.get("download_size_bytes") or 0),
            sha256="",
            timeout_seconds=0,
            **proxy_fields,
        )
        return {
            "node_id": node_id,
            "job_id": job_id,
            "status": result.get("status") or "accepted",
            "target_version": target["target_version"],
            "download_url": target["download_url"],
            "download_size_bytes": target.get("download_size_bytes") or 0,
            "requires_macos": target.get("requires_macos") or "",
            "beta": bool(target.get("beta")),
            "stale": bool(target.get("stale")),
        }

    async def get_xcode_install_job(self, node_id: str, job_id: str) -> dict:
        """轮询 Xcode 安装任务快照（控制面内存快照，转发）。"""
        client = get_local_node_client()
        return await client.get_host_tool_job_status(node_id, job_id)

    async def cancel_xcode_install_job(self, node_id: str, job_id: str) -> dict:
        """请求取消运行中的 Xcode 安装任务（节点在阶段边界协作取消）。"""
        client = get_local_node_client()
        return await client.cancel_host_tool_job(node_id, job_id)

    # ── 共享环境：node_server 只做「下发 + 回报磁盘事实」，不持台账 ──────────────
    # 用户级台账（哪些环境、各自的资源集）在 environment_service，这里只把
    # create/remove/sync/inspect 透传给 node-server 控制面。
    async def manage_environment(
        self, node_id: str, env_id: str, action: str, git: dict | None = None,
        target_path: str = "", repos: list[dict] | None = None, repo_name: str = "",
    ) -> dict:
        """在节点上创建/删除一个共享环境目录（create 幂等；remove 回收磁盘；
        remove_repo 只删一个仓库子目录——多 git 配置删除的同步动作）。

        ``git`` 给 create 时节点顺手把仓库 clone 好（分钟级），第一个任务只做
        `git worktree add`。``target_path``：空 = clone 进环境共享检出（worktree
        模式）；非空 = clone 进该绝对路径（fresh 模式，用户选定的 external_path）。
        导入（external）模式 git/target_path 都不带——目录本就存在。

        ``repos``（多 git 配置的追加仓，主仓约定第一且同时填 ``git``——旧节点只
        认 ``git``）：每条 ``{name, git: {url, branch…}}``，节点 clone 进
        ``repos/<name>/``。
        """
        client = get_local_node_client()
        return await client.manage_environment(
            node_id, env_id, action, git=git, target_path=target_path,
            repos=repos, repo_name=repo_name,
        )

    async def sync_environment(
        self, node_id: str, env_id: str, skills: list[dict], plugins: list[dict]
    ) -> dict:
        """把环境的期望 skill/plugin 集安装进节点上该环境的 HOME（真安装/卸载）。"""
        client = get_local_node_client()
        return await client.sync_environment(node_id, env_id, skills, plugins)

    async def inspect_environment(self, node_id: str, env_id: str) -> dict:
        """回报节点上该环境 HOME 里物理装了哪些 skill/plugin，供服务端做差异。"""
        client = get_local_node_client()
        return await client.inspect_environment(node_id, env_id)

    async def list_environment_sessions(
        self, node_id: str, env_id: str, provider: str, workdir: str = "", days: int = 7
    ) -> list[dict]:
        """读节点上该环境里编辑器的真实会话记录（只读，节点不写任何东西）。

        会话历史是编辑器自己的事——它写就写、不写就不写。这里做的是去读它留下的
        记录（跟「列项目」同一套来源），不新增 proto 帧、不要求节点持久化状态。

        三条范围限制，都是「不要全量」来的：
          * 按 **workdir** 筛 —— 一个 HOME 下可能有该编辑器跑过的所有项目，不筛
            就会把操作者别的项目历史当成这个环境的会话（不隔离环境尤其明显）；
          * 只要近 **days** 天 —— 更久的会话不扫；
          * 只推元信息 —— 消息内容不入库，点开时才拉。标题是唯一的例外：它是从
            记录里派生的一行文字（最近一次提问），随元信息一起推，页面列表直接用。

        ``workdir`` 为空时不筛（不隔离环境没绑目录时的兜底）。
        """
        from .routes_nodes_files import (
            _editor_session_command,
            _parse_editor_sessions,
        )

        provider = str(provider or "").strip().lower()
        if not provider:
            return []
        days = max(1, min(int(days or 7), 90))
        since = int(time.time()) - days * 86400

        home = await self.environment_home_path(node_id, env_id)
        is_windows = await self.node_is_windows(node_id)
        if not home:
            # 拿不到环境目录（不隔离环境本来就以操作者 HOME 为 HOME，或节点没报
            # work_root）——退回操作者 HOME。
            home = await self.node_user_home(node_id, is_windows)

        client = get_local_node_client()
        command = _editor_session_command(
            provider, is_windows=is_windows, home=home, workdir=workdir, since=since
        )
        if command is None:
            return []
        try:
            result = await client.host_exec(
                node_id, command, cwd="", timeout_ms=60_000, max_output_bytes=1_000_000
            )
        except Exception as exc:  # noqa: BLE001
            raise NodesServiceError(f"节点扫描会话失败：{exc}") from exc
        # 退出码在这里没有意义（grep 找不到东西就退 1），只看 stdout。
        return _parse_editor_sessions(str(result.get("stdout") or ""), workdir)

    async def environment_home_path(self, node_id: str, env_id: str) -> str:
        """节点上某个环境的 HOME 目录。**只对隔离环境成立**，其余一律空串。

        隔离环境（shared/worktree/fresh）的编辑器就住在 ``<work_root>/envs/<env_id>``
        —— ``work_root`` 是节点上报的 capability（见 nodes/common/agent/client.go 的
        capabilityLabels），``envs/<env_id>`` 是节点的内部布局。

        不隔离环境（external，目录是操作者自己的 checkout）用的本来就是操作者的
        全局配置，编辑器跑在他的真实 HOME 下，**没有「环境目录」这回事**——返回空串，
        调用方回退操作者 HOME。这个判断必须跟派发时算 env_mode 用同一个真相源
        （``resolve_isolated``，task_service 那边是
        ``"shared" if resolve_isolated(mode) else "system"``）：external 在节点上是
        ``system`` 档、HOME 就是 ``os.UserHomeDir()``。两边各判各的就会错位——实测
        踩过：节点升上来开始上报 ``work_root`` 之后，external 环境的会话扫描被打到
        ``envs/<env_id>``（编辑器从没在那儿写过任何记录），列表恒空。

        隔离环境也只在节点报了 ``work_root`` 时才给路径；拿不到就空串回退，不猜。
        """
        env_key = str(env_id or "").strip()
        if not env_key:
            return ""
        if any(part in ("", ".", "..") for part in env_key.replace("\\", "/").split("/")):
            return ""

        from .models_environment import TaskEnvironment, resolve_isolated

        try:
            env_pk = uuid.UUID(env_key)
        except ValueError:
            return ""  # 不是合法环境 id，谈不上环境目录
        row = await TaskEnvironment.get_or_none(id=env_pk)
        if row is None or str(row.node_id or "") != str(node_id or ""):
            # 环境不存在、或压根不在这个节点上——别把 A 节点的目录当 B 节点的用。
            return ""
        if not resolve_isolated(str(row.workspace_mode or "")):
            return ""  # external：编辑器用的是操作者 HOME，见上。

        node = await self.get_node_if_exists(node_id)
        caps = (node.get("capabilities") or {}) if isinstance(node, dict) else {}
        work_root = str(caps.get("work_root") or "").strip()
        if not work_root:
            return ""
        return f"{work_root.rstrip('/\\')}/envs/{env_key}"

    async def node_is_windows(self, node_id: str) -> bool:
        """该节点是不是 Windows 宿主（决定下发 POSIX 还是 PowerShell 命令）。"""
        node = await self.get_node_if_exists(node_id)
        caps = (node.get("capabilities") or {}) if isinstance(node, dict) else {}
        return str(caps.get("os") or "").strip().lower() == "windows"

    async def node_user_home(self, node_id: str, is_windows: bool) -> str:
        """节点上的用户目录。拿不到返回空串（调用方据此跳过扫描，不猜路径）。

        PowerShell 片段必须经 ``_powershell_command`` 包一层：host_exec 默认走节点
        的本地 shell（Windows 上是 cmd.exe），裸发 ``[Console]::Out.Write(...)``
        会被 cmd 当成路径解析，回一句 "The filename, directory name, or volume
        label syntax is incorrect."、stdout 是空——而这里又把异常和空输出都吞成
        空串，于是「节点没有 HOME」和「命令根本没跑对」看起来一模一样。实测踩过：
        不隔离环境的会话扫描拿不到兜底 HOME，列表恒空。
        """
        from .routes_nodes_files import _powershell_command

        client = get_local_node_client()
        try:
            result = await client.host_exec(
                node_id,
                _powershell_command("[Console]::Out.Write($env:USERPROFILE)")
                if is_windows
                else "printf '%s' \"$HOME\"",
                cwd="",
                max_output_bytes=8192,
            )
        except Exception:  # noqa: BLE001
            return ""
        return str(result.get("stdout") or "").strip()

    # ── 系统内置环境（节点操作者的真实 HOME）────────────────────────────────
    # 与上面共用环境的三个方法平行，但不带 env_id：一个节点只有一个操作者 HOME，
    # node_id 本身就是地址。语义差别见 node_server/service.py 里的注释——共用环境
    # 是精确集合同步，系统环境只能增量、且只能删平台自己装的。

    async def inspect_system_env(self, node_id: str, provider: str = "") -> dict:
        """回报操作者 HOME 里各 provider 实际会发现的 skill/plugin/MCP（只读）。"""
        client = get_local_node_client()
        return await client.inspect_system_env(node_id, provider)

    async def sync_system_env(
        self,
        node_id: str,
        skills: list[dict],
        plugins: list[dict],
        overwrite: bool = False,
        remove: list[str] | None = None,
    ) -> dict:
        """把平台资源增量装进操作者 HOME / 删平台装过的（绝不 prune 操作者自有）。"""
        client = get_local_node_client()
        return await client.sync_system_env(node_id, skills, plugins, overwrite, remove)

    async def archive_system_env_resource(
        self, node_id: str, kind: str, name: str, upload_url: str, upload_token: str
    ) -> dict:
        """让节点把操作者 HOME 里的某个资源打包上传，用于归档进平台资源库。"""
        client = get_local_node_client()
        return await client.archive_system_env_resource(
            node_id, kind, name, upload_url, upload_token
        )

    async def upgrade_node(
        self, node_id: str, *, proxy_config_id: str = "", request_base_url: str = ""
    ) -> dict:
        """统一升级节点：先 Runtime，再节点程序，两个步骤共用一个代理。

        代理选择优先级：
        1. 调用方显式传 ``DIRECT_PROXY_ID`` 哨兵 → 强制直连，忽略节点常驻绑定；
        2. 传代理 id → 用该条目；
        3. 传空 → 回退到节点记录上的常驻绑定 ``proxy_config_id``，
           再空才直连——升级默认沿用节点自己的代理。
        成功后才把这次用的 proxy_config_id 落到节点的 ``last_proxy_config_id``，
        供下次升级弹窗预选；失败不落，语义=「上次成功升级」。

        历史遗留的「下发前服务端探测资产可达性」已删除（2026-11-09）：探测跑
        在服务端、下载跑在节点，两套网络两条出口，服务端探不通不代表节点下不
        动——反而把能成的升级全拦死；可达性失败由节点下载器的进度快照如实
        呈现（upgrade-status 轮询 + NodeUpgradeEvent）。
        """
        node = await self.get_node_if_exists(node_id)
        if node is None:
            raise NodesServiceError("not_found", f"节点 {node_id} 不存在")
        caps = node.get("capabilities") or {}
        os_name = str(caps.get("os") or "").strip()
        arch = str(caps.get("arch") or "").strip()
        if not os_name or not arch:
            raise NodesServiceError("invalid_argument", "节点尚未上报 os/arch，无法选择升级资产")

        import node_release_catalog
        from node_upgrade_targets import (
            DIRECT_PROXY_ID,
            resolve_proxy,
        )
        from user_platform.marketplace.urls import absolute_download_url

        requested = (proxy_config_id or "").strip()
        # 显式直连哨兵不回落绑定；空串才回落。
        chosen_proxy_id = requested if requested == DIRECT_PROXY_ID else (
            requested or str(node.get("proxy_config_id") or "")
        )

        latest = await node_release_catalog.get_latest_release()
        selected = node_release_catalog.select_upgrade_assets(
            latest,
            node_role=str(node.get("role") or node.get("node_role") or ""),
            os_name=os_name,
            arch=arch,
        )
        if not selected.get("version"):
            raise NodesServiceError("failed_precondition", "当前没有可用的节点发行版本")
        runtime_asset = selected.get("runtime")
        node_asset = selected.get("node")
        if runtime_asset is None and node_asset is None:
            raise NodesServiceError(
                "failed_precondition",
                f"版本 {selected['version']} 没有匹配节点 {os_name}/{arch} 的升级资产",
            )

        # ── 按线判定：两条版本线**独立升级** ──────────────────────────────────
        # runtime（纯 JS，平台无关）与节点程序（Go 二进制）各自演进：市场发新
        # 套件时 runtime 常被原样携带（版本停在 20261102-0914），两者没有声明
        # 过的强兼容绑定。所以一次「升级」只下发**确实落后**的线：
        # - runtime 已最新 → 不再重复下载 56MB、不再热切换；
        # - 节点程序已最新 → 不触发断连重启；
        # - 两条都最新 → 直接返回 already_current，什么都下发。
        # 判定复用 node_upgrade_status（含「runtime 缺失=需要」「存量 semver
        # 跟随节点线」两条既定规则），与前端展示同一口径。
        caps = node.get("capabilities") or {}
        line_status = node_release_catalog.node_upgrade_status(
            latest,
            node_role=str(node.get("role") or node.get("node_role") or ""),
            os_name=os_name,
            arch=arch,
            current_node_version=str(caps.get("client_version") or ""),
            current_runtime_version=str(caps.get("runtime_version") or ""),
        )
        dispatch_runtime = bool(runtime_asset) and bool(line_status["runtime"]["needs_upgrade"])
        dispatch_node = bool(node_asset) and bool(line_status["node_program"]["needs_upgrade"])
        if not dispatch_runtime and not dispatch_node:
            logger.info(
                "[nodes] upgrade skip: node {} 两条线均已最新（node={} runtime={}）",
                node_id, line_status["node_program"]["current"], line_status["runtime"]["current"],
            )
            return {
                "node_id": node_id,
                "action": "upgrade",
                "already_current": True,
                "node_program": line_status["node_program"],
                "runtime": line_status["runtime"],
                "message": "节点程序与 runtime 均已是最新，无需升级",
            }
        # 下发前不做服务端可达性探测（2026-11-09 定案删除）：探测跑在服务端、
        # 下载跑在节点，两套网络两条出口——服务端探不通不代表节点下不动，实测
        # 把能成的升级全拦死（400「探测下载地址失败」）；且 aiohttp 超时的
        # str() 是空串，用户看到的错误连原因都没有。可达性的真相在节点下载器
        # 的进度快照里（upgrade-status 轮询 + NodeUpgradeEvent），失败在那里
        # 如实呈现。
        if chosen_proxy_id == DIRECT_PROXY_ID:
            # 帧里显式带 proxy_mode="direct"，而不是三字段全空——节点端把
            # 「全空」当作「帧没带代理」并回落到常驻出口代理快照；显式
            # direct 才能压住那次回落（与 start_xcode_install_job 同手法）。
            proxy_fields: dict = {"proxy_mode": "direct"}
        else:
            proxy_fields = await resolve_proxy(chosen_proxy_id)

        def target(asset: dict | None) -> dict | None:
            if asset is None:
                return None
            digest = str(asset.get("digest") or "")
            # version.json 按 (role,platform,arch) 各自取最新合并，runtime 与 node
            # 两条资产可能来自不同版本；target_version 用该资产自带的 version（回退
            # 到顶层 version），而不是全局单一 version。
            asset_version = str(asset.get("version") or selected["version"] or "")

            # 本地已有副本优先：服务端 node-bin 目录里就有该发行文件时，下发
            # **相对路径**（/api/v1/public/nodes/binaries/<name>）——节点端把它按
            # 自己配置的服务端 origin 绝对化，从它本来就拨得通的控制面下载。
            # GitHub 直链在节点侧经常 504（国内网络），2026-11 实测升级全卡在这；
            # sha256 取磁盘文件实算，与 manifest 的 digest 无关（同版本重编译也
            # 不至于校验不过）。runtime 归档（node-runtime.tar.gz）不在二进制
            # 白名单里，仍然走 manifest 的地址。
            local = self._local_binary_target(asset, caps)
            if local is not None:
                if not request_base_url:
                    logger.warning(
                        "[nodes] upgrade: local binary {} exists but no request base URL, "
                        "falling back to manifest URL", asset.get("filename"),
                    )
                else:
                    logger.info(
                        "[nodes] upgrade: serving {} from local binaries route", asset.get("filename"),
                    )
                    return {
                        "target_version": asset_version,
                        "download_url": local["download_url"],
                        "sha256": local["sha256"],
                        **proxy_fields,
                    }

            return {
                "target_version": asset_version,
                # 非 github 后端（storage relay 相对路径）→ 绝对化后再进升级帧：
                # 远程节点拿相对路径拼不到 origin，必挂。github 直链原样。
                "download_url": absolute_download_url(asset, base=request_base_url),
                "sha256": digest.split(":", 1)[1] if ":" in digest else digest,
                **proxy_fields,
            }

        client = get_local_node_client()
        result = await client.upgrade_node(
            node_id,
            runtime_target=target(runtime_asset) if dispatch_runtime else None,
            node_target=target(node_asset) if dispatch_node else None,
        )
        # 升级排空（2026-11-21，缺陷 4 定案）：节点程序升级会换装重启进程——
        # 上面所有在途轮次必死（TASK-018 实证：sleep 中的轮次被杀、重试预算被
        # 第二次升级烧光）。下发成功后主动把绑定该节点的在途任务挂起：盖
        # node_wait_until（240s，覆盖观测到的下载+校验+换装 ~2.2min）让
        # recover worker 在升级窗口内不派发不探测，并落系统评论让用户看到
        # 「挂起等待升级完成」而不是一个再跑但有问题的东西。节点回来后
        # worker 的 stale 探测 + 在途消息重投自动续跑，全程无需人工。
        if dispatch_node:
            try:
                from .models_task import Task as _Task

                waiting = await _Task.filter(
                    node_id=node_id, status__in=["pending", "processing"],
                    deleted_at__isnull=True,
                )
                wait_until = (
                    __import__("datetime").datetime.now(
                        __import__("datetime").timezone.utc
                    )
                    + __import__("datetime").timedelta(seconds=240)
                ).isoformat()
                for t in waiting:
                    snap = dict(t.config_snapshot or {}) if isinstance(t.config_snapshot, dict) else {}
                    # 不覆盖更长的既有等待戳（可能已在离线等待中）。
                    prev = snap.get("node_wait_until")
                    try:
                        if prev and __import__("datetime").datetime.fromisoformat(str(prev)) > (
                            __import__("datetime").datetime.now(__import__("datetime").timezone.utc)
                        ):
                            continue
                    except ValueError:
                        pass
                    snap["node_wait_until"] = wait_until
                    await _Task.filter(id=t.id).update(config_snapshot=snap)
                    # 2026-11-23：改落 activity + key 用会话绑定的 issue_id（任务
                    # id）。旧代码把会话 id 当 task_id 写评论，任务动态流查不到。
                    _issue_id = getattr(t, "issue_id", None)
                    if _issue_id:
                        from .models_collab import TaskActivity as _WA
                        from .service_task_activity import record_activity as _record_activity

                        recent = await _WA.filter(
                            task_id=_issue_id, action="node_wait"
                        ).order_by("-created_at").first()
                        if recent is None:
                            await _record_activity(
                                task_id=_issue_id,
                                action="node_wait",
                                actor_type="system",
                                actor_id="task-node-wait",
                                details={"reason": "节点升级中，任务已挂起等待升级完成后自动恢复"},
                            )
                if waiting:
                    logger.info(
                        "[nodes] upgrade drain: {} task(s) on {} suspended for node restart",
                        len(waiting), node_id,
                    )
            except Exception:  # noqa: BLE001 — 排空是增值保护，不阻断升级本身
                logger.exception("[nodes] upgrade drain for {} failed", node_id)
        # 升级 RPC 成功才落「上次成功升级用的代理」；失败不落。哨兵本身不是
        # 代理池 id，落成空串——upgrade-defaults 的口径就是「空=直连」。
        try:
            remembered = "" if chosen_proxy_id == DIRECT_PROXY_ID else chosen_proxy_id
            await client.set_node_last_proxy(node_id, remembered)
        except Exception:  # noqa: BLE001 - 记忆默认值绝不能让一次成功升级失败
            logger.debug("[nodes] set last_proxy for {} failed", node_id, exc_info=True)
        return {**result, "dispatched": {"runtime": dispatch_runtime, "node": dispatch_node}}

    def _local_binary_target(self, asset: dict, caps: dict) -> dict | None:
        """若本机 node-bin 缓存里已有该发行文件，返回相对下载地址 + 磁盘 sha256。

        覆盖 node-bin 白名单内的所有文件（节点程序二进制 + node-runtime.tar.gz）。

        三个防护：
        - **digest 定案**：本地副本的 sha256 必须与市场 manifest 的 digest 一致
          才下发——runtime 归档会被新版本套件原样携带（runtime 资产版本 0914
          常驻在 202611xx 套件目录里），按「版本目录名」找必然落空（2026-11-10
          实测：Mac 升级 runtime 仍直连 GitHub 超时）。digest 匹配是唯一可靠的
          「是不是同一个文件」的判据。
        - **旧节点兼容**：相对地址是 20261109-1632 才支持的节点能力（Go 端
          ``resolveDownloadAgainstServer``）；旧节点收到相对地址会直接下载失败，
          所以旧版本节点继续走 manifest 的绝对地址（GitHub/代理）。
        - **白名单**：文件名必须过 ``_NODE_BIN_NAME_RE``，杜绝任意文件读。
        """
        filename = str((asset or {}).get("filename") or "").strip()
        version = str((asset or {}).get("version") or "").strip()
        want_digest = str((asset or {}).get("digest") or "").strip()
        if not filename or not version or not _NODE_BIN_NAME_RE.match(filename):
            return None
        if not _node_supports_relative_downloads(caps):
            return None
        resolved = resolve_node_bin_dir()
        if resolved is None:
            return None
        want_hex = want_digest.split(":", 1)[1] if ":" in want_digest else want_digest

        candidates: list[Path] = []
        if _VERSION_DIR_RE.match(resolved.name):
            candidates.append(resolved.parent / version / filename)
            # runtime 归档常驻在【套件版本】目录里（资产版本 ≠ 套件版本）：
            # 扫全部版本目录，digest 定案。
            candidates.extend(sorted(resolved.parent.glob(f"*/{filename}"), reverse=True))
        candidates.append(resolved / version / filename)
        candidates.append(resolved / filename)
        seen: set[Path] = set()
        for path in candidates:
            if path in seen:
                continue
            seen.add(path)
            if not path.is_file():
                continue
            try:
                digest = hashlib.sha256(path.read_bytes()).hexdigest()
            except OSError:
                continue
            # digest 缺失（理论不会）或对不上 → 不下发本地副本，退回 manifest 地址。
            if want_hex and digest != want_hex:
                continue
            return {
                # 相对路径：节点端按自己配置的服务端 origin 绝对化（见 Go
                # handler.resolveDownloadAgainstServer）。用相对而非绝对是因为服务端
                # 不知道操作者从哪个地址访问（可能是 127.0.0.1），而节点知道自己拨
                # 的是哪个服务端。
                "download_url": f"/api/v1/public/nodes/binaries/{filename}",
                "sha256": digest,
            }
        return None

    async def upgrade_status(self, node_id: str) -> dict:
        """升级进度快照（控制面内存态，按 node_id 跨重连存活）。

        快照只在升级下发后存在：没跑过升级 = 未找到。不检查在线——节点程序
        替换必然断连，重启窗口正是前端最需要读到进度的时候。前端轮询此接口
        把「下发中...」换成阶段 + 下载进度条。
        """
        node_id = (node_id or "").strip()
        if not node_id:
            raise NodesServiceError("invalid_argument", "node_id 必填")
        client = get_local_node_client()
        try:
            return await client.get_node_upgrade_status(node_id)
        except RPCError as exc:
            # 控制面对「该节点没跑过升级」回 not_found；转成本服务统一口径，
            # 路由层据此回 404（前端把 404 当「暂无进度」静默处理）。
            if getattr(exc, "code", "") == "not_found":
                raise NodesServiceError("not_found", f"节点 {node_id} 没有升级进度记录") from exc
            raise

    # ── node ↔ group bindings ───────────────────────────────────────────────

    async def _live_node_map(self) -> dict[str, dict]:
        """Best-effort map of node_id → live NodeInfo from the in-process server.

        Failures degrade to an empty map so a bound-node listing still returns
        the local rows (marked as status unknown) rather than 500-ing when the
        node server is unavailable (e.g. disabled via the escape hatch).
        """
        return (await self._live_node_map_ex())[0]

    async def node_live_info(self, node_id: str) -> dict | None:
        """Live NodeInfo for one node, or None when it isn't in the live ledger.

        Note the entry is present for offline nodes too (with ``online=False``
        and a possibly stale capability snapshot), so callers that gate on a
        reported capability must check ``online`` themselves rather than treat
        presence as liveness.
        """
        node_id = (node_id or "").strip()
        if not node_id:
            return None
        return (await self._live_node_map()).get(node_id)

    async def _live_node_map_ex(self) -> tuple[dict[str, dict], bool]:
        """Like ``_live_node_map`` but also reports if the control plane answered.

        The boolean lets callers tell "the node service is offline" apart from
        "the node genuinely isn't in the ledger": when ``list_nodes`` failed,
        every entry carries a stale ``unknown`` status and execution nodes
        granted only via a management binding vanish from the derived view. The
        C-side console uses this to label a task's missing node as
        节点服务离线 instead of asserting 节点不存在.
        """
        try:
            nodes = await get_local_node_client().list_nodes()
        except (NodeServerUnavailable, RPCError) as exc:
            logger.warning("[nodes] live node lookup failed; degrading: {}", exc)
            return {}, False
        return {n.get("node_id"): n for n in nodes if n.get("node_id")}, True

    async def reconcile_bindings(self) -> dict[str, int | bool]:
        """Reconcile local grants against the authoritative control-plane ledger.

        Transport failures and a transient empty ledger are deliberately non-
        destructive: neither may be interpreted as "delete every grant".
        """
        try:
            live_nodes = await get_local_node_client().list_nodes()
        except (NodeServerUnavailable, RPCError) as exc:
            logger.warning("[nodes] binding reconciliation skipped: {}", exc)
            return {"skipped": True, "deleted": 0, "updated": 0}

        live_map = {n.get("node_id"): n for n in live_nodes if n.get("node_id")}
        if not live_map:
            logger.warning("[nodes] binding reconciliation skipped: control plane returned no nodes")
            return {"skipped": True, "deleted": 0, "updated": 0}

        # 归属行（NodeOwner）对账：节点行没了 → 归属行是孤儿，前端 my-nodes
        # 虽有跳过逻辑，但残留行会一直增长且任何「按归属直查」的路径都会撞 403。
        deleted = 0
        owners = list(await NodeOwner.all())
        for owner in owners:
            if owner.node_id not in live_map:
                await owner.delete()
                deleted += 1

        if deleted:
            logger.info("[nodes] owner reconciliation completed: deleted={}", deleted)
        return {"skipped": False, "deleted": deleted, "updated": 0}

    async def _attach_editor_occupancy(self, live_map: dict[str, dict]) -> None:
        """Join static non-deleted editor assignments into live node rows."""
        if not live_map:
            return
        try:
            from db import PostgresClient

            counts = await PostgresClient.count_editors_by_node(list(live_map))
        except Exception:  # noqa: BLE001 - node listing must degrade, not fail
            counts = {}
        for node_id, row in live_map.items():
            row["editor_occupancy"] = int(counts.get(node_id, 0))

    def _binding_dict(self, link: NodeOwner | None, live: dict | None) -> dict:
        """Join a local binding/owner row with live daemon state (live wins).

        ``link`` 是 ``NodeOwner``（机器归创建者）或 ``None``（管理节点名下拉起的
        子节点：无独立归属行，按管理节点归其创建者）。字段一律 getattr 兜底，
        不让某个模型缺字段就让整份列表挂掉。
        """
        node_id = getattr(link, "node_id", None) or (live or {}).get("node_id") or ""
        link_name = getattr(link, "node_name", None)
        link_role = getattr(link, "node_role", None)
        link_group = getattr(link, "group_id", None)
        created_at = getattr(link, "created_at", None)
        return {
            "group_id": str(link_group) if link_group else "",
            "node_id": node_id,
            "node_name": (live or {}).get("node_name") or link_name or node_id,
            # ``name`` is the alias several C-side consumers read (the iOS host
            # pickers, the scan dialog's host labels). Without it they fall back
            # to the raw node_id and the UI renders a UUID instead of the name.
            "name": (live or {}).get("node_name") or link_name or node_id,
            # Keep the common live-node projection aligned with admin /nodes.
            # ``node_role`` remains as the C-side compatibility alias.
            "role": (live or {}).get("role") or link_role or "execution",
            "node_role": (live or {}).get("role") or link_role or "execution",
            "is_passive": bool((live or {}).get("is_passive")),
            # 节点自报的 startup_method capability（"autostart"/"standalone"，
            # 反映安装后真实的启动形态）优先；台账值（onboard 时管理员选的
            # standalone/systemd/docker 形态）只在节点还没上报时兜底。
            "startup_method": (
                ((live or {}).get("capabilities") or {}).get("startup_method")
                or (live or {}).get("startup_method")
                or ""
            ),
            "ledger_startup_method": (live or {}).get("startup_method") or "",
            "status": (live or {}).get("status") or "unknown",
            "connected": bool((live or {}).get("connected")),
            # Heartbeat freshness is distinct from a registered connection.
            "online": bool((live or {}).get("online")),
            "manager_node_id": (live or {}).get("manager_node_id") or "",
            "last_heartbeat_at": (live or {}).get("last_heartbeat_at") or "",
            "active_session_ids": list((live or {}).get("active_session_ids") or []),
            "capabilities": (live or {}).get("capabilities") or {},
            # Capacity (operator-configured limits) + live occupancy so the
            # C-side node views mirror the manager execution-node display.
            "capacity": (live or {}).get("capacity") or {},
            "active_sessions": int((live or {}).get("active_sessions") or 0),
            "editor_occupancy": int((live or {}).get("editor_occupancy") or 0),
            "bound_at": int(created_at.timestamp()) if created_at else 0,
        }

    def _derived_child_dicts(
        self,
        links: list,
        live_map: dict[str, dict],
        seen: set[str],
    ) -> list[dict]:
        """Execution nodes granted indirectly by a bound *management* node.

        Binding a management node grants everything it owns: every live
        execution node whose ``manager_node_id`` is one of the bound management
        nodes is returned as a binding dict borrowing the manager's link (so
        ``group_id``/``bound_at`` point at the grant that authorizes it).
        ``seen`` is updated in place and pre-seeded with the ids already listed
        directly, so a child that also has its own binding is not duplicated.
        """
        managers: dict[str, Any] = {}
        for link in links:
            if link.node_role == "management":
                managers.setdefault(link.node_id, link)
        if not managers:
            return []
        derived: list[dict] = []
        for node_id, info in live_map.items():
            if node_id in seen:
                continue
            if (info.get("role") or "") != "execution":
                continue
            parent = managers.get(info.get("manager_node_id") or "")
            if parent is None:
                continue
            seen.add(node_id)
            row = self._binding_dict(parent, info)
            row["node_id"] = node_id
            derived.append(row)
        return derived

    def _context_manager_dict(self, node_id: str, live: dict) -> dict:
        """A *display-only* management-node row, for tree context only.

        Used when an execution node is granted but its parent management node is
        NOT bound to any of the caller's groups: the frontend still needs the
        manager row to render the manager→execution tree. This row is built from
        live daemon state alone (no ``GroupNode`` binding backs it), so it grants
        **no** rights — it never enters a binding, so ``user_can_use_node`` and
        ``_group_manager_node_ids`` (launch rights) are unaffected. ``display_only``
        tells the UI to render it as read-only grouping context, not a resource
        the user controls.

        Deliberately minimal: only the id/name/role needed to label the parent
        row. Status, connectivity and machine capabilities are withheld — the
        caller was not granted this node, so it should learn nothing about the
        machine beyond the fact that its execution node hangs off it.
        """
        return {
            "group_id": "",
            "node_id": node_id,
            "node_name": live.get("node_name") or node_id,
            "node_role": live.get("role") or "management",
            "role": live.get("role") or "management",
            "is_passive": bool(live.get("is_passive")),
            "startup_method": (
                ((live.get("capabilities") or {}).get("startup_method"))
                or live.get("startup_method")
                or ""
            ),
            "status": "",
            "connected": False,
            "online": False,
            "manager_node_id": "",
            "last_heartbeat_at": "",
            "active_session_ids": [],
            "capabilities": {},
            "capacity": {},
            "active_sessions": 0,
            "editor_occupancy": 0,
            "bound_at": 0,
            "display_only": True,
        }

    def _context_manager_dicts(
        self, nodes: list[dict], live_map: dict[str, dict]
    ) -> list[dict]:
        """Display-only parents for granted execution nodes with an unbound manager.

        Scans the already-assembled ``nodes`` for execution entries whose
        ``manager_node_id`` is not itself present, and returns one display-only
        row per such manager (from live state). Without this, a directly-granted
        execution node has no visible parent and the UI files it under an
        "unmanaged" bucket even though it really belongs to a known manager.
        """
        present = {n.get("node_id") for n in nodes if n.get("node_id")}
        wanted: set[str] = set()
        for n in nodes:
            if (n.get("node_role") or "") != "execution":
                continue
            mid = n.get("manager_node_id") or ""
            if mid and mid not in present:
                wanted.add(mid)
        out: list[dict] = []
        for mid in sorted(wanted):
            info = live_map.get(mid)
            if not info:
                continue
            out.append(self._context_manager_dict(mid, info))
        return out

    async def create_machine(
        self,
        team_id: str,
        user_id: str,
        mode: str = "own",
        node_name: str | None = None,
        proxy_config_id: str = "",
        server_url: str = "",
        manager_id: str = "",
    ) -> dict:
        """用户侧「接入机器」统一入口（归属直接挂创建者，分组已废除）。

        mode：
        - ``management`` —— 建一个管理节点（docker）。管理节点也是节点：出现在
          机器列表、有自己的详情页，作用是创建新机器（它在自己宿主机上拉起
          执行节点容器）。
        - ``cloud``      —— 平台自定义机器：优先挂到该用户名下第一个**在线**管理
          节点自动拉起（用户无需任何安装动作）；没有可用管理节点时退化为
          standalone 直连节点（返回凭证+安装命令）。``manager_id`` 显式给出时
          用它（管理节点详情页「管理」tab 建子机器走这条）。
        - ``own``        —— 导入自己的机器：standalone 执行节点，返回一次性凭证 +
          安装命令，用户在目标机贴命令即接入。

        无论哪种，建完即 ``claim_node_for_user`` 登记归属；管理节点名下的云
        机器由 ``list_my_nodes`` 按「manager 归我 → 子机器也归我」派生可见。
        """
        mode = (mode or "own").strip().lower()
        if mode not in ("management", "cloud", "own"):
            raise NodesServiceError("invalid_argument", f"未知接入方式: {mode}")

        if mode == "management":
            result = await self.onboard_node(
                role="management",
                startup_method="docker",
                node_name=node_name,
                proxy_config_id=proxy_config_id,
            )
            await self._post_create_machine(result, user_id, team_id, "management", "docker", server_url, proxy_config_id)
            return result

        if mode == "cloud":
            manager_id = (manager_id or "").strip() or await self._first_online_manager_of_user(user_id)
            result = await self.onboard_node(
                role="execution",
                # 有在线管理节点 → docker 子节点（由它拉起）；否则 standalone 直连。
                startup_method="docker" if manager_id else "standalone",
                node_name=node_name,
                manager_node_id=manager_id or None,
                proxy_config_id=proxy_config_id,
            )
            await self._post_create_machine(
                result, user_id, team_id, "execution",
                "docker" if manager_id else "standalone", server_url, proxy_config_id,
            )
            return result

        # own：导入自己的机器（standalone 执行节点，贴命令接入）。
        result = await self.onboard_node(
            role="execution",
            startup_method="standalone",
            node_name=node_name,
            proxy_config_id=proxy_config_id,
        )
        await self._post_create_machine(result, user_id, team_id, "execution", "standalone", server_url, proxy_config_id)
        return result

    async def _post_create_machine(
        self,
        result: dict,
        user_id: str,
        team_id: str,
        role: str,
        startup_method: str,
        server_url: str,
        proxy_config_id: str,
    ) -> None:
        """建机器后的公共收尾：登记归属 + 落 install bootstrap（尽力而为）。

        归属登记失败必须报错（没有主人的机器=谁也管不了的孤儿），bootstrap 写
        失败只告警——Redis 挂了不该让接入整单失败（同管理端 onboard 口径）。
        """
        new_node_id = result.get("node_id")
        if not new_node_id:
            return
        await self.claim_node_for_user(new_node_id, user_id, team_id)
        if result.get("secret"):
            try:
                await save_node_bootstrap(
                    new_node_id,
                    secret=result["secret"],
                    server_url=server_url,
                    role=role,
                    startup_method=startup_method,
                    proxy_config_id=proxy_config_id,
                )
            except Exception:
                logger.warning("[nodes] failed to save machine bootstrap for {}", new_node_id, exc_info=True)

    async def _first_online_manager_of_user(self, user_id: str) -> str:
        """该用户名下第一个**在线可用**的管理节点 id（""=没有）。

        「在线」按控制面台账口径（connected）；只认 approved 状态——pending 的
        管理节点还没被审批，拉不起任何东西。
        """
        live_map, online = await self._live_node_map_ex()
        if not online:
            return ""
        uid = _maybe_uuid(user_id)
        owned = [] if uid is None else list(await NodeOwner.filter(user_id=uid))
        for row in owned:
            info = live_map.get(row.node_id)
            if not info:
                continue
            if (info.get("role") or "") != "management":
                continue
            if (info.get("status") or "") != "approved":
                continue
            if not info.get("connected"):
                continue
            return row.node_id
        return ""

    async def manager_child_nodes(self, manager_id: str) -> list[dict]:
        """管理节点名下当前存活的执行机器（管理 tab 的子机器列表用）。"""
        live_map, _ = await self._live_node_map_ex()
        manager_id = (manager_id or "").strip()
        return [
            self._binding_dict(None, dict(info, node_id=nid))
            for nid, info in live_map.items()
            if (info.get("manager_node_id") or "") == manager_id
        ]

    async def claim_node_for_user(self, node_id: str, user_id: str, team_id: str = "") -> None:
        """登记机器归属（node → 创建者）。建机器/管理节点后调用，幂等。

        重复认领不换主：第一次登记的创建者才是主人（幂等兜底防并发重复建行，
        而不是授权口——归属判定只认这一行）。
        """
        nid = (node_id or "").strip()
        uid = _maybe_uuid(user_id)
        if not nid or uid is None:
            return
        existing = await NodeOwner.get_or_none(node_id=nid)
        if existing is not None:
            return
        tid = _maybe_uuid(team_id) if team_id else None
        await NodeOwner.create(node_id=nid, user_id=uid, team_id=tid)

    async def _visible_node_ids_for_user(self, user_id: str) -> set[str]:
        """该用户能看到的节点 id 集合（兼容期：新归属 ∪ 旧分组绑定）。

        历史上节点可见性靠 `GroupNode → TeamGroupMember`；现在归属改挂
        `NodeOwner(node → 创建者)`。迁移期两套并存，取并集，否则老机器（只有
        分组绑定、还没写 NodeOwner）会整片消失。两者都查不到才算无权。
        """
        uid = _maybe_uuid(user_id)
        if uid is None:
            return set()
        # 2026-11：分组退役，机器可见性只认归属表（NodeOwner）。历史上只靠分组
        # 绑定才可见的机器，由 database.py 的迁移补写归属行。
        return {row.node_id for row in await NodeOwner.filter(user_id=uid)}

    async def list_my_nodes(self, user_id: str) -> dict:
        """我名下的机器（创建者视角；迁移期兼容旧分组绑定）。

        可见性 = 我建的机器（NodeOwner.user_id=me）∪ 我所属分组绑定的机器
        （旧数据）∪ 我名下管理节点拉起的执行机器。三路取并集，逐台用台账
        实况补齐；台账里已不存在的旧 owner 行直接跳过（不显示幽灵行）。
        """
        uid = _maybe_uuid(user_id)
        visible_ids = await self._visible_node_ids_for_user(user_id)
        live_map, control_plane_online = await self._live_node_map_ex()
        await self._attach_editor_occupancy(live_map)
        seen: set[str] = set()
        nodes: list[dict] = []
        # 只列台账里真实存在的节点：owner/旧绑定行可能指向早已删除的 node_id
        # （历史删除没清归属行），照单全收会造出「点进去 404」的幽灵行。
        for nid in sorted(visible_ids):
            info = live_map.get(nid)
            if info is None:
                continue
            seen.add(nid)
            nodes.append(self._binding_dict(None, info))
        # 管理节点名下的执行机器：跟随管理节点归其创建者。
        manager_ids = {n["node_id"] for n in nodes if (n.get("node_role") or "") == "management"}
        if manager_ids:
            for nid, info in live_map.items():
                if nid in seen:
                    continue
                if (info.get("role") or "") != "execution":
                    continue
                if (info.get("manager_node_id") or "") not in manager_ids:
                    continue
                seen.add(nid)
                nodes.append(self._binding_dict(None, info))
        await self._attach_agent_counts(nodes)
        return {"nodes": nodes, "control_plane_online": control_plane_online}

    async def _attach_agent_counts(self, nodes: list[dict]) -> None:
        """给每行注入 agent_count（该节点上的环境数=智能体数）与 creator_id。

        两个字段来源不同，各自独立取，都不允许失败拖垮列表：

        - **agent_count**：环境（TaskEnvironment）是 Multica「agent」在我们这里的
          实体（一个环境=编辑器×节点×能力勾选，挂在 node_id 上），故某节点的
          环境数即「挂在该节点上的智能体数」。环境表不可用时按 0 兜底。
        - **creator_id**：创建者=生成节点凭证的那个人，登记在归属表
          ``NodeOwner(node → user)``（``create_machine`` 建机器即 ``claim_node_for_user``）。
          管理节点名下直接拉起的子机器没有独立归属行，跟随管理节点的创建者；
          连归属与管理节点归属都没有的老机器（管理员入驻、迁移前）才退到
          「首个建智能体的用户」兜底，总比空着强。
        """
        if not nodes:
            return
        # agent_count：该节点上的 enabled 环境数；同一次查询顺带记下各节点的
        # 首个环境归属者（归属行缺失的老机器的 creator 兜底）。
        counts: dict[str, int] = {}
        env_owners: dict[str, str] = {}
        try:
            from .models_environment import TaskEnvironment

            rows = await TaskEnvironment.filter(enabled=True).values(
                "node_id", "owner_user_id"
            )
            for row in rows:
                nid = str(row.get("node_id") or "")
                if not nid:
                    continue
                counts[nid] = counts.get(nid, 0) + 1
                owner = row.get("owner_user_id")
                if owner and nid not in env_owners:
                    env_owners[nid] = str(owner)
        except Exception:
            logger.debug("[nodes] attach_agent_counts: agent_count skipped (env unavailable)")
        # creator_id：归属表（生成凭证那一刻登记）。
        owners: dict[str, str] = {}
        try:
            for row in await NodeOwner.all().values("node_id", "user_id"):
                nid = str(row.get("node_id") or "")
                uid = row.get("user_id")
                if nid and uid:
                    owners[nid] = str(uid)
        except Exception:
            logger.debug("[nodes] attach_agent_counts: creator skipped (owner unavailable)")
        for node in nodes:
            nid = str(node.get("node_id") or "")
            manager_id = str(node.get("manager_node_id") or "")
            node["agent_count"] = counts.get(nid, 0)
            node["creator_id"] = (
                owners.get(nid)
                or owners.get(manager_id)
                or env_owners.get(nid)
                or ""
            )

    async def user_can_use_node(self, user_id: str, node_id: str) -> dict | None:
        """这台机器是否可以由该用户使用/操作（归属判定，不再看分组）。

        规则：机器归创建者（NodeOwner）——**只有创建者**能操作自己的机器。
        管理节点名下拉起的执行机器：跟随管理节点归其创建者。返回一个满足
        ``_binding_dict`` 的归属行（``NodeOwner`` 或合成 dict），None = 无权。

        这是横向越权的唯一门禁：任务占节点、文件浏览、终端都走它。
        """
        uid = _maybe_uuid(user_id)
        node_id = (node_id or "").strip()
        if uid is None or not node_id:
            return None
        owner = await NodeOwner.get_or_none(node_id=node_id)
        if owner is not None and owner.user_id == uid:
            return owner
        # 迁移期兼容：旧分组绑定的机器仍可操作（与 list_my_nodes 的并集同口径）。
        if node_id in await self._visible_node_ids_for_user(user_id):
            return {"node_id": node_id, "legacy_group_grant": True}
        # 我建的管理节点名下拉起的执行机器：我也能用。
        live_map = await self._live_node_map()
        info = live_map.get(node_id)
        if not info or (info.get("role") or "") != "execution":
            return None
        manager_id = info.get("manager_node_id") or ""
        if not manager_id:
            return None
        manager_owner = await NodeOwner.get_or_none(node_id=manager_id)
        if manager_owner is not None and manager_owner.user_id == uid:
            return manager_owner
        return None

    async def node_owner_user_id(self, node_id: str) -> str | None:
        """节点归属用户的 id（设备自动认领的归属判定）。

        NodeOwner 命中 → 创建者；管理节点名下直拉的执行子机 → 跟随管理节点
        创建者（与 user_can_use_node 的归属链同口径）。None = 节点无归属。
        """
        node_id = (node_id or "").strip()
        if not node_id:
            return None
        owner = await NodeOwner.get_or_none(node_id=node_id)
        if owner is not None:
            return str(owner.user_id)
        try:
            live_map = await self._live_node_map()
        except Exception:  # noqa: BLE001
            return None
        info = live_map.get(node_id)
        if not info or (info.get("role") or "") != "execution":
            return None
        manager_id = str(info.get("manager_node_id") or "").strip()
        if not manager_id:
            return None
        manager_owner = await NodeOwner.get_or_none(node_id=manager_id)
        return str(manager_owner.user_id) if manager_owner is not None else None


nodes_service = NodesService()
