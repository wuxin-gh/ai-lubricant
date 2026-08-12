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
``GroupNode`` rows only record which nodes a group may touch; every list call
re-reads live status from the daemon and joins it onto the local bindings so a
revoked/offline node is reflected immediately.
"""
from __future__ import annotations

import re
import uuid
from pathlib import Path

from loguru import logger

from .node_client import NodeServerUnavailable, RPCError, get_local_node_client
from . import config
from .models import TeamGroup, TeamGroupMember
from .models_team_admin import GroupNode


# Filenames the node build ships in ``nodes/dist/`` (see ``nodes/build.sh``).
# We only serve these names (basename-only, no path separators) so a client
# cannot walk out of the bin dir. Two roles, each named after its binary:
#
#   node-execution-<os>-<arch>[.exe]
#   agent-compose-node-management-<os>-<arch>[.exe]
#
# The checksums file is included so operators can verify downloads.
_NODE_BIN_NAME_RE = re.compile(
    r"^("
    r"node-execution-(?:linux|darwin|windows)-(?:amd64|arm64)(?:\.exe)?"
    r"|agent-compose-node-management-(?:linux|darwin|windows)-(?:amd64|arm64)(?:\.exe)?"
    r"|checksums-sha256\.txt"
    r")$"
)

# Default tag for the locally-built node image (docker / docker-compose methods).
# The one-click installer builds this on the host from the two role binaries +
# the Dockerfile served at /api/v1/public/nodes/docker/* — no registry push.
# A non-empty ``agent_compose_agent_image`` config overrides it.
_DEFAULT_NODE_IMAGE = "ai-lubricant-node:local"


def _default_node_bin_candidates() -> list[Path]:
    """Dev-friendly search paths when no explicit bin dir is configured.

    Order: the in-repo ``nodes/dist`` (where ``nodes/build.sh`` writes the
    multi-platform builds), then a sibling ``../agent-compose/dist`` (the
    monorepo layout where agent-compose lives next to model-api).
    """
    # monkeycode_compat/ → model-api/
    model_api_root = Path(__file__).resolve().parent.parent
    return [
        model_api_root / "nodes" / "dist",
        model_api_root / "node-bin",
        model_api_root.parent / "agent-compose" / "dist",
    ]


def resolve_node_bin_dir() -> Path | None:
    """Return the directory that holds node binaries, or ``None`` if missing.

    Prefers the configured ``agent_compose_node_bin_dir``; otherwise walks the
    default candidates and returns the first directory that actually exists.
    """
    configured = (config.settings.agent_compose_node_bin_dir or "").strip()
    if configured:
        p = Path(configured).expanduser()
        return p if p.is_dir() else None
    for cand in _default_node_bin_candidates():
        if cand.is_dir():
            return cand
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
    """
    root = resolve_node_bin_dir()
    if root is None:
        return ""
    version_file = root / "VERSION"
    try:
        return version_file.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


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
        normalize_node_role,
    )

    role_norm = normalize_node_role(role)
    if role_norm in (NODE_ROLE_MANAGEMENT, NODE_ROLE_PASSIVE_MANAGEMENT):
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

    Accepts both role prefixes (``node-execution-`` and
    ``agent-compose-node-management-``). Checksums / unknown names return empty
    strings so the UI can still list them without inventing a platform label.
    """
    m = re.match(
        r"^(?:node-execution|agent-compose-node-management)-(linux|darwin|windows)-(amd64|arm64)(?:\.exe)?$",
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
) -> None:
    """Stash one-click install params under ``node_id`` with a short TTL.

    Best-effort: a Redis failure must not fail onboarding (the operator can
    still use the manual install command shown in the modal), so callers wrap
    this and swallow errors.
    """
    import json as _json

    payload = _json.dumps(
        {
            "node_id": node_id,
            "secret": secret,
            "server_url": server_url,
            "role": role,
            "startup_method": startup_method,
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


def render_install_script(bootstrap: dict, *, public_base_url: str, agent_image: str) -> str:
    """Render a self-contained bash installer for a node from its bootstrap record.

    The script bakes in server/node_id/secret/role, auto-detects the platform,
    downloads the matching build from model-api's public binary mirror, and
    installs the node as ONE host-wide daemon: it persists the credentials in the
    user config dir, then installs a fixed systemd user unit (or, where systemd
    is unavailable, a fixed ``~/.agent-compose/start-node.sh`` frontier launcher
    plus a ``@reboot`` cron row) and starts it. ``--install --install-only``
    saves the config and takes the host lock; systemd/cron keeps the node up
    across restarts and re-login. docker/docker-compose methods run a container
    instead (image from ``agent_image``). Values are single-quoted to keep the
    secret out of argv-splitting hazards.
    """
    node_id = str(bootstrap.get("node_id") or "")
    secret = str(bootstrap.get("secret") or "")
    server_url = str(bootstrap.get("server_url") or "")
    role = str(bootstrap.get("role") or "execution") or "execution"
    method = str(bootstrap.get("startup_method") or "standalone") or "standalone"
    base = (public_base_url or "").rstrip("/")

    # The two role-specific binaries are named after their role (see
    # ``nodes/build.sh``); they take no ``--role`` flag. The one-click script
    # downloads the matching build for this host's OS/arch.
    binary_name = "agent-compose-node-management" if role == "management" else "node-execution"
    image = (agent_image or "").strip()

    q_node = _sh_squote(node_id)
    q_secret = _sh_squote(secret)
    q_server = _sh_squote(server_url)
    q_role = _sh_squote(role)
    q_base = _sh_squote(base)
    q_image = _sh_squote(image)

    if method in ("docker", "docker-compose"):
        # Container form: server/id/secret injected as env. Both docker and
        # docker-compose methods run the same single host-wide container here
        # (unchanged from before); only the image sourcing differs now.
        #
        # The image is built LOCALLY on the host from the two role binaries +
        # the Dockerfile served by this service — nothing is pulled from a public
        # registry. The same image is reused for the child execution nodes a
        # management node launches (AGENT_COMPOSE_AGENT_IMAGE below), so the host
        # builds once and every child container shares those layers.
        return f"""#!/usr/bin/env bash
# agent-compose node one-click installer ({role} · {method}).
set -euo pipefail

SERVER={q_server}
NODE_ID={q_node}
NODE_SECRET={q_secret}
NODE_ROLE={q_role}
BASE={q_base}
IMAGE={q_image}
: "${{IMAGE:={_DEFAULT_NODE_IMAGE}}}"

if ! command -v docker >/dev/null 2>&1; then
  echo "error: docker is required for the {method} method" >&2
  exit 1
fi

# ── build the node image locally (once per host) ──────────────────────────────
# Both role binaries go into one image; the entrypoint picks which to run from
# AGENT_COMPOSE_NODE_ROLE. Management and its child execution containers then
# share this single local image instead of each pulling one.
if [ "${{AGENT_COMPOSE_NODE_REBUILD:-}}" = "1" ] || ! docker image inspect "$IMAGE" >/dev/null 2>&1; then
  arch="$(uname -m)"
  case "$arch" in
    x86_64|amd64) arch="amd64" ;;
    arm64|aarch64) arch="arm64" ;;
    *) echo "error: unsupported arch '$arch' for the node image" >&2; exit 1 ;;
  esac

  build_dir="$(mktemp -d)"
  trap 'rm -rf "$build_dir"' EXIT

  echo "downloading node binaries (linux/$arch) ..."
  curl -fsSL "$BASE/api/v1/public/nodes/binaries/node-execution-linux-$arch" \\
    -o "$build_dir/node-execution"
  curl -fsSL "$BASE/api/v1/public/nodes/binaries/agent-compose-node-management-linux-$arch" \\
    -o "$build_dir/agent-compose-node-management"
  curl -fsSL "$BASE/api/v1/public/nodes/docker/Dockerfile" -o "$build_dir/Dockerfile"
  curl -fsSL "$BASE/api/v1/public/nodes/docker/entrypoint.sh" -o "$build_dir/entrypoint.sh"

  echo "building node image $IMAGE ..."
  docker build -t "$IMAGE" "$build_dir"
  rm -rf "$build_dir"
  trap - EXIT
else
  echo "node image $IMAGE already present; skipping build (AGENT_COMPOSE_NODE_REBUILD=1 to force)"
fi

CONTAINER="agent-compose-node"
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
docker run -d \\
  --name "$CONTAINER" \\
  --restart always \\
  -v /var/run/docker.sock:/var/run/docker.sock \\
  -e AGENT_COMPOSE_SERVER="$SERVER" \\
  -e AGENT_COMPOSE_NODE_ID="$NODE_ID" \\
  -e AGENT_COMPOSE_NODE_SECRET="$NODE_SECRET" \\
  -e AGENT_COMPOSE_NODE_ROLE="$NODE_ROLE" \\
  -e AGENT_COMPOSE_AGENT_IMAGE="$IMAGE" \\
  "$IMAGE"
echo "agent-compose node container '$CONTAINER' started (docker logs -f $CONTAINER)"
"""

    # Standalone form: download the matching binary, persist credentials with
    # --install --install-only, then install one host-wide daemon and start it.
    return f"""#!/usr/bin/env bash
# agent-compose node one-click installer ({role} · standalone).
set -euo pipefail

SERVER={q_server}
NODE_ID={q_node}
NODE_SECRET={q_secret}
NODE_ROLE={q_role}
BASE={q_base}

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

bindir="${{AGENT_COMPOSE_NODE_BIN_DIR:-$HOME/.agent-compose/bin}}"
root="$HOME/.agent-compose"
mkdir -p "$bindir" "$root"
binary="$bindir/{binary_name}"
url="$BASE/api/v1/public/nodes/binaries/{binary_name}-$os-$arch"

echo "downloading {binary_name} ($os/$arch) ..."
curl -fsSL "$url" -o "$binary"
chmod +x "$binary"

# Stop any old node we recognize so the new one can take the host lock. Only
# processes whose executable lives under our bindir are touched.
pkill -f "$bindir/node-execution" 2>/dev/null || true
pkill -f "$bindir/agent-compose-node-management" 2>/dev/null || true

# Persist the single set of credentials and take the host-wide lock. --install-only
# saves the config and exits; the launcher below owns staying in the foreground.
echo "saving node configuration..."
"$binary" --install --install-only --yes --server "$SERVER" --node-id "$NODE_ID" --secret "$NODE_SECRET"

# One secret-free launcher. Reinstalling with a different role overwrites it so the
# single daemon entry always runs the current node.
cat > "$root/start-node.sh" <<'LAUNCHER'
#!/usr/bin/env bash
set -euo pipefail
# Fixed Agent Compose node launcher. Credentials are read from the saved config.
exec "$(dirname "$0")/bin/{binary_name}"
LAUNCHER
chmod +x "$root/start-node.sh"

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
  sed -i "s#__ROOT__#$root#g" "$HOME/.config/systemd/user/agent-compose-node.service"
  systemctl --user daemon-reload
  systemctl --user enable --now agent-compose-node.service
  echo "installed and started the agent-compose-node systemd user service."
  echo "  unit: $HOME/.config/systemd/user/agent-compose-node.service"
  echo "  logs: systemctl --user status agent-compose-node.service"
else
  # No usable systemd user session. Install a @reboot row when crontab exists;
  # either way start the fixed launcher now in the background so the installer
  # can return instead of becoming the node process.
  if command -v crontab >/dev/null 2>&1; then
    ( crontab -l 2>/dev/null | sed '/agent-compose-node/d'; echo "@reboot $root/start-node.sh >> $root/node.log 2>&1" ) | crontab -
    echo "installed an @reboot startup row."
  else
    echo "warning: neither systemd user services nor crontab are available; use $root/start-node.sh after reboot" >&2
  fi
  nohup "$root/start-node.sh" >> "$root/node.log" 2>&1 &
  echo "agent-compose node started (log: $root/node.log)."
  echo "  launcher: $root/start-node.sh"
fi
"""


def render_install_bat(bootstrap: dict, *, public_base_url: str) -> str:
    """Render a Windows batch installer for a credentialed node.

    The script downloads the Windows amd64 agent, writes a private runner next
    to it, registers that runner for the current user's logon with Task Scheduler,
    and starts it immediately. It intentionally does not require an elevated
    shell: a per-user ONLOGON task is the reliable Windows equivalent of the
    user's startup-items request for a fresh machine.
    """
    node_id = str(bootstrap.get("node_id") or "")
    secret = str(bootstrap.get("secret") or "")
    server_url = str(bootstrap.get("server_url") or "")
    role = str(bootstrap.get("role") or "execution") or "execution"
    base = (public_base_url or "").rstrip("/")

    # The two role-specific binaries are named after their role (see
    # ``nodes/build.sh``); they take no ``--role`` flag. The Windows installer
    # downloads the matching Windows amd64 build.
    binary_name = "agent-compose-node-management" if role == "management" else "node-execution"

    # Values are generated from UUID/base32/HTTP inputs. Keep them in `set "..."`
    # assignments so spaces in a deployment URL do not split the command.
    return f"""@echo off
setlocal EnableExtensions DisableDelayedExpansion
rem Agent Compose node Windows installer ({role}).
rem Installs ONE host-wide node with one fixed startup task, one launcher and one
rem desktop shortcut; migrates any older per-node tasks to the single fixed task.
set "SERVER={server_url}"
set "NODE_ID={node_id}"
set "NODE_SECRET={secret}"
set "NODE_ROLE={role}"
set "BASE={base}"
set "ROOT=%LOCALAPPDATA%\\agent-compose"
set "BINDIR=%ROOT%\\bin"
set "RUNNER=%ROOT%\\start-node.cmd"
set "BINARY=%BINDIR%\\{binary_name}-windows-amd64.exe"
set "URL=%BASE%/api/v1/public/nodes/binaries/{binary_name}-windows-amd64.exe"
set "TASK=agent-compose-node"
set "CONFIG=%APPDATA%\\agent-compose\\node\\config.json"
set "SHORTCUT=%USERPROFILE%\\Desktop\\Agent Compose Node.lnk"

if not exist "%ROOT%" mkdir "%ROOT%"
if not exist "%BINDIR%" mkdir "%BINDIR%"
where curl.exe >nul 2>&1
if errorlevel 1 (
  echo error: curl.exe is required on Windows 10/11 >&2
  exit /b 1
)

echo.
echo This installer keeps exactly one Agent Compose node on this computer.
echo   new node: %NODE_ID% ^(%NODE_ROLE%^)
echo Old local node data, legacy scheduled tasks and node processes under
echo %BINDIR% will be replaced. Server-side node records are NOT deleted.
echo.
set "NEEDS_CONFIRM=0"
if exist "%CONFIG%" set "NEEDS_CONFIRM=1"
schtasks.exe /Query /TN "%TASK%" >nul 2>&1 && set "NEEDS_CONFIRM=1"
schtasks.exe /Query /FO CSV /NH 2>nul | findstr /I /C:"agent-compose-node-node-" >nul 2>&1 && set "NEEDS_CONFIRM=1"
if not "%NEEDS_CONFIRM%"=="1" goto :confirmed
set "ANSWER=N"
set /p "ANSWER=Clean old local node data and install this node? [y/N]: "
if /I "%ANSWER%"=="y" goto :confirmed
if /I "%ANSWER%"=="yes" goto :confirmed
echo Cancelled. Existing node data was not changed.
exit /b 0
:confirmed

echo stopping known Agent Compose node processes...
powershell.exe -NoProfile -ExecutionPolicy Bypass -Command "$root=[IO.Path]::GetFullPath('%BINDIR%').TrimEnd([char]92)+[char]92; Get-CimInstance Win32_Process | Where-Object {{ $_.ExecutablePath -and [IO.Path]::GetFullPath($_.ExecutablePath).StartsWith($root,[StringComparison]::OrdinalIgnoreCase) -and ($_.Name -like 'node-execution*' -or $_.Name -like 'agent-compose-node-management*') }} | ForEach-Object {{ Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }}" >nul 2>&1

echo migrating old startup tasks...
schtasks.exe /Delete /F /TN "%TASK%" >nul 2>&1
for /f "tokens=1 delims=," %%T in ('schtasks.exe /Query /FO CSV /NH 2^>nul ^| findstr /I /C:"agent-compose-node-node-"') do schtasks.exe /Delete /F /TN %%~T >nul 2>&1
del /q "%ROOT%\\run-node-*.bat" >nul 2>&1

echo downloading {binary_name}...
curl.exe -fL "%URL%" -o "%BINARY%.new"
if errorlevel 1 (
  del /q "%BINARY%.new" >nul 2>&1
  echo error: failed to download the node program >&2
  exit /b 1
)
move /y "%BINARY%.new" "%BINARY%" >nul
if errorlevel 1 (
  echo error: failed to install the node program >&2
  exit /b 1
)

rem The Go node owns the persisted credential write + host-wide single-instance
rem lock. --yes records the approval already collected above; --install-only saves
rem the config and exits. The secret is never written into the runner, the
rem scheduled task or the desktop shortcut.
echo saving node configuration...
"%BINARY%" --install --install-only --yes --server "%SERVER%" --node-id "%NODE_ID%" --secret "%NODE_SECRET%"
if errorlevel 2 (
  echo error: failed to install node configuration >&2
  exit /b 1
)

rem One fixed, secret-free launcher. Reinstalling with a different role overwrites
rem it so the single desktop entry/task always starts the current node.
>"%RUNNER%" echo @echo off
>>"%RUNNER%" echo rem Fixed Agent Compose node launcher. Credentials are read from the saved config.
>>"%RUNNER%" echo "%BINARY%"

rem Replace every old per-node task with one stable per-user login task.
schtasks.exe /Create /F /SC ONLOGON /RL LIMITED /TN "%TASK%" /TR "cmd.exe /d /c call \\\"%RUNNER%\\\"" >nul
if errorlevel 1 (
  echo error: failed to register the node in Task Scheduler >&2
  exit /b 1
)

rem One stable desktop entry. Reinstalling updates the same shortcut.
powershell.exe -NoProfile -ExecutionPolicy Bypass -Command "$w=New-Object -ComObject WScript.Shell; $s=$w.CreateShortcut('%SHORTCUT%'); $s.TargetPath='%RUNNER%'; $s.WorkingDirectory='%ROOT%'; $s.WindowStyle=7; $s.Description='Start the Agent Compose node'; $s.Save()" >nul 2>&1
if errorlevel 1 echo warning: could not create desktop shortcut "%SHORTCUT%" >&2

rem Start it now. The host lock makes a second launch print "already running" and
rem exit, so this never produces a duplicate process.
start "Agent Compose node" /min cmd.exe /d /c call "%RUNNER%"

echo.
echo Agent Compose node installed.
echo   task:     %TASK%
echo   launcher: %RUNNER%
echo   desktop:  %SHORTCUT%
echo   config:   %CONFIG%
echo You can close the node and later double-click the desktop shortcut to start it again.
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

    # ── admin: node control plane (in-process NodeService) ──────────────────

    async def list_nodes(self, status: str | None = None) -> dict:
        """List all known nodes (optionally filtered by status)."""
        client = get_local_node_client()
        nodes = await client.list_nodes(status)
        return {"nodes": nodes}

    async def get_node_if_exists(self, node_id: str) -> dict | None:
        """Look up one node in the authoritative control-plane ledger."""
        client = get_local_node_client()
        nodes = await client.list_nodes()
        wanted = (node_id or "").strip()
        return next((node for node in nodes if node.get("node_id") == wanted), None)

    async def onboard_node(
        self,
        role: str = "execution",
        startup_method: str = "standalone",
        node_name: str | None = None,
        manager_node_id: str | None = None,
        labels: dict[str, str] | None = None,
    ) -> dict:
        """Pre-create a pending node and mint its one-time TOTP secret + install command."""
        client = get_local_node_client()
        return await client.onboard_node(
            role=role,
            startup_method=startup_method,
            node_name=node_name,
            manager_node_id=manager_node_id,
            labels=labels,
        )

    async def approve_node(self, node_id: str) -> dict:
        client = get_local_node_client()
        return await client.approve_node(node_id)

    async def revoke_node(self, node_id: str) -> dict:
        client = get_local_node_client()
        return await client.revoke_node(node_id)

    async def _delete_bindings_for_node(self, node_id: str) -> int:
        """Delete every local group grant for a control-plane node that is gone."""
        try:
            deleted = await GroupNode.filter(node_id=(node_id or "").strip()).delete()
        except Exception as exc:  # noqa: BLE001 - control-plane mutation already committed
            logger.warning("[nodes] cleanup bindings for {} failed: {}", node_id, exc)
            return 0
        if deleted:
            logger.info("[nodes] removed {} binding(s) for deleted node {}", deleted, node_id)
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

    async def get_public_ip_lookup_config(self) -> dict:
        client = get_local_node_client()
        return await client.get_public_ip_lookup_config()

    async def update_public_ip_lookup_config(
        self, ipv4_urls: list[str], ipv6_urls: list[str]
    ) -> dict:
        client = get_local_node_client()
        return await client.update_public_ip_lookup_config(ipv4_urls, ipv6_urls)

    async def set_node_capacity(self, node_id: str, capacity: dict | None) -> dict:
        """Set a node's operator-configured capacity limits (count/CPU/memory)."""
        client = get_local_node_client()
        return await client.set_node_capacity(node_id, capacity)

    async def manage_editor(self, node_id: str, editor: str, action: str) -> dict:
        """在某个在线节点上安装/升级一个编辑器 CLI（claude/codex/gemini/opencode）。"""
        client = get_local_node_client()
        return await client.manage_editor(node_id, editor, action)

    async def self_upgrade_node(
        self, node_id: str, *, version_id: str = "", proxy_config_id: str = ""
    ) -> dict:
        """让某个在线节点下载并安装节点程序。

        ``version_id`` 指定市场版本时，服务端解析出 GitHub 直链、校验和与代理，
        节点直接从 GitHub 下载（不再经服务端镜像）；为空则回退到本机托管产物。
        """
        target = await self._resolve_upgrade_target(
            node_id, kind="node", version_id=version_id, proxy_config_id=proxy_config_id
        )
        client = get_local_node_client()
        result = await client.self_upgrade_node(node_id, target=target)
        if target:
            from node_upgrade_targets import set_last_proxy_id
            await set_last_proxy_id(proxy_config_id)
        return result

    async def runtime_upgrade_node(
        self, node_id: str, *, version_id: str = "", proxy_config_id: str = ""
    ) -> dict:
        """让在线节点下载并激活 agent-compose Runtime（无需重启 Go 节点）。"""
        target = await self._resolve_upgrade_target(
            node_id, kind="runtime", version_id=version_id, proxy_config_id=proxy_config_id
        )
        client = get_local_node_client()
        result = await client.runtime_upgrade_node(node_id, target=target)
        if target:
            from node_upgrade_targets import set_last_proxy_id
            await set_last_proxy_id(proxy_config_id)
        return result

    async def _resolve_upgrade_target(
        self, node_id: str, *, kind: str, version_id: str, proxy_config_id: str
    ) -> dict | None:
        """把市场版本 id 解析成可下发的目标；version_id 为空返回 None（走旧镜像路径）。

        浏览器只提交 version_id / proxy_config_id，下载地址一律由服务端解析，
        并在下发前经同一条代理链路探测可达性。
        """
        wanted_version = (version_id or "").strip()
        if not wanted_version:
            return None
        from node_upgrade_targets import (
            UpgradeTargetError,
            fetch_version_manifest,
            probe_asset,
            resolve_proxy,
            select_asset,
        )

        node = await self.get_node_if_exists(node_id)
        if node is None:
            raise NodesServiceError("not_found", f"节点 {node_id} 不存在")
        caps = node.get("capabilities") or {}
        os_name = str(caps.get("os") or "").strip()
        arch = str(caps.get("arch") or "").strip()
        if not os_name or not arch:
            raise NodesServiceError("invalid_argument", "节点尚未上报 os/arch，无法选择升级资产")
        try:
            manifest = await fetch_version_manifest(wanted_version)
            asset = select_asset(
                manifest,
                kind=kind,
                node_role=str(node.get("role") or node.get("node_role") or ""),
                os_name=os_name,
                arch=arch,
            )
            proxy_fields = await resolve_proxy(proxy_config_id)
            await probe_asset(str(asset.get("download_url") or ""), proxy_fields)
        except UpgradeTargetError as exc:
            raise NodesServiceError("invalid_argument", str(exc)) from exc
        digest = str(asset.get("digest") or "")
        return {
            "target_version": str(manifest.get("version") or ""),
            "download_url": str(asset.get("download_url") or ""),
            # 协议里的 sha256 是裸 hex，manifest 存的是 sha256: 前缀形式。
            "sha256": digest.split(":", 1)[1] if ":" in digest else digest,
            **proxy_fields,
        }

    # ── node ↔ group bindings ───────────────────────────────────────────────

    async def _live_node_map(self) -> dict[str, dict]:
        """Best-effort map of node_id → live NodeInfo from the in-process server.

        Failures degrade to an empty map so a bound-node listing still returns
        the local rows (marked as status unknown) rather than 500-ing when the
        node server is unavailable (e.g. disabled via the escape hatch).
        """
        try:
            nodes = await get_local_node_client().list_nodes()
        except (NodeServerUnavailable, RPCError) as exc:
            logger.warning("[nodes] live node lookup failed; degrading: {}", exc)
            return {}
        return {n.get("node_id"): n for n in nodes if n.get("node_id")}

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

        links = list(await GroupNode.all())
        deleted = 0
        updated = 0
        for link in links:
            live = live_map.get(link.node_id)
            if live is None:
                deleted += int(await GroupNode.filter(id=link.id).delete() or 0)
                continue
            next_role = live.get("role") or link.node_role
            next_name = live.get("node_name") or link.node_name
            changed: list[str] = []
            if next_role != link.node_role:
                link.node_role = next_role
                changed.append("node_role")
            if next_name != link.node_name:
                link.node_name = next_name
                changed.append("node_name")
            if changed:
                await link.save(update_fields=changed)
                updated += 1

        if deleted or updated:
            logger.info(
                "[nodes] binding reconciliation completed: deleted={}, updated={}",
                deleted,
                updated,
            )
        return {"skipped": False, "deleted": deleted, "updated": updated}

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

    def _binding_dict(self, link: GroupNode, live: dict | None) -> dict:
        """Join a local binding with live daemon state (live wins when present).

        ``is_passive``/``capabilities`` come only from live state (the local
        binding row doesn't snapshot them); they let the C-side render the same
        manager→execution tree the admin page shows (container vs. manageable
        management node, machine specs, editors). Both degrade to a safe default
        when the node server is unavailable.
        """
        return {
            "group_id": str(link.group_id),
            "node_id": link.node_id,
            "node_name": (live or {}).get("node_name") or link.node_name or link.node_id,
            # Keep the common live-node projection aligned with admin /nodes.
            # ``node_role`` remains as the C-side compatibility alias.
            "role": (live or {}).get("role") or link.node_role,
            "node_role": (live or {}).get("role") or link.node_role,
            "is_passive": bool((live or {}).get("is_passive")),
            "startup_method": (live or {}).get("startup_method") or "",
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
            "bound_at": int(link.created_at.timestamp()) if link.created_at else 0,
        }

    async def list_group_node_picker(self, team_id: str, group_id: str) -> dict:
        """List all live daemon nodes with binding state for one team group."""
        group = await self._owned_group(team_id, group_id)
        if group is None:
            raise NodesServiceError("group_not_found")
        live_map = await self._live_node_map()
        links = await GroupNode.filter(group_id=group.id)
        bound_ids = {link.node_id for link in links}
        nodes = []
        for node_id, info in live_map.items():
            node = dict(info)
            node["node_id"] = node.get("node_id") or node_id
            node["bound"] = node["node_id"] in bound_ids
            nodes.append(node)
        return {"nodes": nodes}

    async def bind_team_group_node(self, team_id: str, group_id: str, node_id: str) -> dict:
        if await self._owned_group(team_id, group_id) is None:
            raise NodesServiceError("group_not_found")
        return await self.bind_node_to_group(group_id, node_id)

    async def unbind_team_group_node(self, team_id: str, group_id: str, node_id: str) -> bool:
        if await self._owned_group(team_id, group_id) is None:
            raise NodesServiceError("group_not_found")
        return await self.unbind_node_from_group(group_id, node_id)

    def _derived_child_dicts(
        self,
        links: list[GroupNode],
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
        managers: dict[str, GroupNode] = {}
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
            "startup_method": live.get("startup_method") or "",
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

    async def list_group_nodes(self, group_id: str) -> dict:
        """List the nodes bound to a group, enriched with live daemon state.

        Includes the execution nodes derived from a bound management node (see
        ``_derived_child_dicts``) so the group's view matches what its members
        may actually use, plus display-only parents for execution nodes whose
        manager is not itself bound (see ``_context_manager_dicts``).
        """
        gid = _maybe_uuid(group_id)
        if gid is None:
            return {"nodes": []}
        links = list(await GroupNode.filter(group_id=gid).order_by("created_at"))
        if not links:
            return {"nodes": []}
        live_map = await self._live_node_map()
        nodes = [self._binding_dict(l, live_map.get(l.node_id)) for l in links]
        nodes.extend(self._derived_child_dicts(links, live_map, {l.node_id for l in links}))
        nodes.extend(self._context_manager_dicts(nodes, live_map))
        return {"nodes": nodes}

    async def bind_node_to_group(self, group_id: str, node_id: str) -> dict:
        """Bind a daemon node to a group, snapshotting its role at bind time.

        The node must exist on the daemon (we read its live role/name). The
        binding is idempotent — re-binding refreshes the role/name snapshot.
        """
        gid = _maybe_uuid(group_id)
        if gid is None:
            raise NodesServiceError("group_not_found")
        node_id = (node_id or "").strip()
        if not node_id:
            raise NodesServiceError("node_id_required")

        live_map = await self._live_node_map()
        live = live_map.get(node_id)
        if live is None:
            raise NodesServiceError("node_not_found", "节点不存在或 daemon 不可达")

        link, _created = await GroupNode.get_or_create(
            group_id=gid,
            node_id=node_id,
            defaults={
                "node_role": live.get("role") or "execution",
                "node_name": live.get("node_name") or node_id,
            },
        )
        # Refresh the snapshot on re-bind so a role/name change is reflected.
        link.node_role = live.get("role") or link.node_role
        link.node_name = live.get("node_name") or link.node_name
        await link.save(update_fields=["node_role", "node_name"])
        return self._binding_dict(link, live)

    async def unbind_node_from_group(self, group_id: str, node_id: str) -> bool:
        gid = _maybe_uuid(group_id)
        if gid is None:
            return False
        deleted = await GroupNode.filter(group_id=gid, node_id=(node_id or "").strip()).delete()
        return bool(deleted)

    # ── team self-service (permission derived from bound node role) ─────────

    async def _group_manager_node_ids(self, group_id: uuid.UUID) -> list[str]:
        """The management nodes bound to a group (empty = no manage rights)."""
        links = await GroupNode.filter(group_id=group_id, node_role="management")
        return [l.node_id for l in links]

    async def list_team_group_nodes(self, team_id: str, group_id: str) -> dict:
        """List a group's bound nodes for its own members (team-scoped)."""
        if await self._owned_group(team_id, group_id) is None:
            raise NodesServiceError("group_not_found")
        return await self.list_group_nodes(group_id)

    async def create_group_execution_node(
        self,
        team_id: str,
        group_id: str,
        startup_method: str = "docker",
        node_name: str | None = None,
        image: str | None = None,
    ) -> dict:
        """Launch a new execution node owned by the group's management node.

        Requires the group to be bound to at least one ``management`` node —
        that is the derived permission. The new execution node is onboarded with
        ``manager_node_id`` = the group's management node (the daemon pins
        ownership and, if that manager is online+approved, tells it to launch
        the node itself). The new node auto-binds back to this group.
        """
        group = await self._owned_group(team_id, group_id)
        if group is None:
            raise NodesServiceError("group_not_found")
        managers = await self._group_manager_node_ids(group.id)
        if not managers:
            raise NodesServiceError("no_manage_rights", "该分组未绑定管理节点，无权新建执行节点")
        manager_node_id = managers[0]

        result = await self.onboard_node(
            role="execution",
            startup_method=startup_method,
            node_name=node_name,
            manager_node_id=manager_node_id,
            labels={"guest_image": image} if image else None,
        )
        new_node_id = result.get("node_id")
        if new_node_id:
            # Auto-bind the freshly onboarded node back to this group so the
            # launcher can use it immediately (role snapshot = execution).
            await GroupNode.get_or_create(
                group_id=group.id,
                node_id=new_node_id,
                defaults={
                    "node_role": "execution",
                    "node_name": (result.get("node") or {}).get("node_name") or new_node_id,
                },
            )
        return result

    async def delete_group_execution_node(
        self, team_id: str, group_id: str, node_id: str
    ) -> dict:
        """Revoke a group's execution node and drop its binding.

        Guards horizontal access: the node must be bound to *this* group. The
        daemon-side revoke (which also stops a manager-launched node) is the
        authority; the local binding is removed regardless so the group's view
        is clean.
        """
        group = await self._owned_group(team_id, group_id)
        if group is None:
            raise NodesServiceError("group_not_found")
        node_id = (node_id or "").strip()
        link = await GroupNode.get_or_none(group_id=group.id, node_id=node_id)
        if link is None:
            raise NodesServiceError("node_not_bound", "节点未绑定到该分组")
        result = await self.revoke_onboard_node(node_id)
        await GroupNode.filter(group_id=group.id, node_id=node_id).delete()
        return result

    async def _owned_group(self, team_id: str, group_id: str) -> TeamGroup | None:
        tid = _maybe_uuid(team_id)
        gid = _maybe_uuid(group_id)
        if tid is None or gid is None:
            return None
        return await TeamGroup.get_or_none(id=gid, team_id=tid, is_deleted=False)

    # ── user-scoped node access (membership-derived) ────────────────────────

    async def _user_group_ids(self, user_id: str) -> list[uuid.UUID]:
        """The group ids the user belongs to (via TeamGroupMember).

        Mirrors the standard pattern used elsewhere (team routes):
        ``TeamGroupMember.filter(user_id=...)``. Returns [] on a bad user id.
        """
        uid = _maybe_uuid(user_id)
        if uid is None:
            return []
        return list(await TeamGroupMember.filter(user_id=uid).values_list("group_id", flat=True))

    async def list_my_nodes(self, user_id: str) -> dict:
        """Aggregate the nodes bound to every group the user belongs to.

        Read-only "use" view for the C-side console: a user sees the nodes their
        groups were granted, deduplicated by ``node_id`` (a node may be bound to
        more than one of the user's groups). Live daemon state is fetched once.

        Binding a *management* node also grants its execution children: any live
        execution node whose ``manager_node_id`` is a bound management node is
        surfaced here as a derived entry (the permission mirrors
        ``user_can_use_node``), even when it was never bound individually.

        The reverse case is covered too: when only an execution node is granted
        and its parent management node is NOT bound, a *display-only* manager row
        (see ``_context_manager_dicts``) is appended so the C-side can still draw
        the manager→execution tree. That row carries no binding and grants no
        management rights — it is grouping context only.
        """
        group_ids = await self._user_group_ids(user_id)
        if not group_ids:
            return {"nodes": []}
        links = list(await GroupNode.filter(group_id__in=group_ids).order_by("created_at"))
        if not links:
            return {"nodes": []}
        live_map = await self._live_node_map()
        await self._attach_editor_occupancy(live_map)
        seen: set[str] = set()
        nodes: list[dict] = []
        for link in links:
            if link.node_id in seen:
                continue
            seen.add(link.node_id)
            nodes.append(self._binding_dict(link, live_map.get(link.node_id)))
        nodes.extend(self._derived_child_dicts(links, live_map, seen))
        nodes.extend(self._context_manager_dicts(nodes, live_map))
        return {"nodes": nodes}

    async def user_can_use_node(self, user_id: str, node_id: str) -> GroupNode | None:
        """Return the binding if ``node_id`` is bound to any of the user's groups.

        This is the anti-horizontal-access gate for task node occupation: a user
        may only occupy a node one of their groups was granted. Returns the
        matching ``GroupNode`` (any group), or None when not permitted.

        Derived management rights: if ``node_id`` is a live execution node whose
        ``manager_node_id`` is a *management* node bound to one of the user's
        groups, the management node's binding is returned — granting the child
        without a per-node binding row.
        """
        node_id = (node_id or "").strip()
        if not node_id:
            return None
        group_ids = await self._user_group_ids(user_id)
        if not group_ids:
            return None
        direct = await GroupNode.filter(group_id__in=group_ids, node_id=node_id).first()
        if direct is not None:
            return direct
        # No direct binding — check if a bound management node owns this node.
        live_map = await self._live_node_map()
        info = live_map.get(node_id)
        if not info or (info.get("role") or "") != "execution":
            return None
        manager_id = info.get("manager_node_id") or ""
        if not manager_id:
            return None
        return await GroupNode.filter(
            group_id__in=group_ids, node_id=manager_id, node_role="management"
        ).first()


nodes_service = NodesService()
