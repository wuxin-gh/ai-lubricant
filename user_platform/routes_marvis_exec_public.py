"""Marvis 执行器一键安装的**公开**入口（``/api/v1/public/marvis-exec``）。

一台零状态的机器要装执行器，它没有管理员会话，所以这里必须免鉴权：

* ``GET /install.sh`` / ``GET /install.ps1`` —— 下载并安装的脚本本体。**不绑定
  任何 exec**：exec_id / secret / server 由调用方从命令行参数给进来（见下），
  所以同一个脚本对所有执行器通用，平台侧不需要为每次安装存一次性记录。
* ``GET /bundle?platform=darwin-arm64`` —— 只含该平台二进制的 zip。鉴权用
  ``X-Exec-Id`` + ``X-Exec-Secret`` **请求头**（不用 URL 参数：URL 会进 nginx /
  访问日志）。校验口径与 WS 连接一致：id 存在、未吊销、sha256(secret) 对得上。

用法（口令里带凭据，这是「零状态机器一条命令装好」的必要代价；secret 只出现在
用户自己的 shell 历史里，不经过 URL 与平台日志）：

    curl -fsSL https://<平台>/api/v1/public/marvis-exec/install.sh | sh -s -- \
         --server wss://<平台> --id <exec_id> --secret <secret>

为什么不用「一次性 bootstrap 记录」（对比 routes_node_bootstrap 的做法）：那份记录
是为了让 secret 完全不出现在命令行里，代价是管理员页每次都要写一条短 TTL 记录。
执行器这边 secret 本来就由管理员一次性拿到、本来就要粘进 ``config`` 命令，
再存一份等于多一处明文落库，故直接用命令行参数。
"""
from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Header, HTTPException
from fastapi.responses import FileResponse, PlainTextResponse

from .models_marvis_exec import MarvisExec, hash_secret
from .routes_marvis_exec import build_bundle_zip

router = APIRouter(prefix="/api/v1/public/marvis-exec", tags=["marvis-exec-public"])


_POSIX_INSTALLER = r"""#!/bin/sh
# marvis-exec 一键安装：下载对应平台的二进制 → 写配置 → 装成开机自启服务。
# 参数：--server wss://平台  --id <exec_id>  --secret <secret>
set -eu

SERVER=''
EXEC_ID=''
SECRET=''

while [ $# -gt 0 ]; do
  case "$1" in
    --server) SERVER="${2:-}"; shift 2 || exit 2 ;;
    --id)     EXEC_ID="${2:-}"; shift 2 || exit 2 ;;
    --secret) SECRET="${2:-}"; shift 2 || exit 2 ;;
    -h|--help) usage=1; shift ;;
    *) echo "未知参数：$1" >&2; exit 2 ;;
  esac
done

usage_text() {
  cat >&2 <<'USAGE'
用法（建议带 sudo，见下）：
  curl -fsSL <平台地址>/api/v1/public/marvis-exec/install.sh | sudo sh -s -- \
       --server wss://<平台地址> --id <exec_id> --secret <secret>

已经是 root、或者没有 sudo 的机器：去掉 sudo 直接跑即可。
用 sudo 时文件与服务仍然装到你自己的账号下，不会变成 root 的。
USAGE
}

if [ -n "${usage:-}" ] || [ -z "$SERVER" ] || [ -z "$EXEC_ID" ] || [ -z "$SECRET" ]; then
  usage_text
  exit 2
fi

for c in curl unzip; do
  command -v "$c" >/dev/null 2>&1 || { echo "缺少命令：${c}（先装它再重跑）" >&2; exit 1; }
done

# ---- 提权但保住真实用户 -------------------------------------------------
# 服务文件写在「当前用户」的家目录下（macOS ~/Library/LaunchAgents、
# Linux ~/.config/systemd/user），而且执行器要读本机 Marvis 客户端的登录态。
# 一旦整个脚本以 root 跑（sudo sh），os.UserHomeDir() 会变成 /root：
#   - 服务装到 root 名下（开机自启的是 root 的进程，读不到用户客户端数据）
#   - 文件全归 root，之后你自己改不动
# 所以这里把真实用户认出来：文件仍然落在他的家目录，最后两步以他的身份跑。
REAL_USER=''
REAL_UID="$(id -u)"
REAL_HOME="${HOME:-}"
if [ "$(id -u)" = "0" ] && [ -n "${SUDO_USER:-}" ] && [ "${SUDO_USER}" != "root" ]; then
  REAL_USER="$SUDO_USER"
  REAL_UID="$(id -u "$SUDO_USER" 2>/dev/null || echo 0)"
  home_of() {
    if command -v getent >/dev/null 2>&1; then
      getent passwd "$1" | cut -d: -f6
    elif command -v dscl >/dev/null 2>&1; then
      dscl . -read "/Users/$1" NFSHomeDirectory 2>/dev/null | awk '{print $2}'
    else
      eval "echo ~$1"
    fi
  }
  REAL_HOME="$(home_of "$REAL_USER")"
  if [ -z "$REAL_HOME" ] || [ ! -d "$REAL_HOME" ]; then
    echo "无法确定 $REAL_USER 的家目录，退出" >&2
    exit 1
  fi
  echo "→ 检测到 sudo：文件与服务仍装到 ${REAL_USER}（${REAL_HOME}），不装成 root"
fi

# 以真实用户身份跑（sudo -u 不需要再输密码）；非 sudo 情况就是直接跑。
as_user() {
  if [ -n "$REAL_USER" ]; then
    # HOME 显式给：执行器用 os.UserHomeDir() 定位 ~/.marvis-exec/config.json，
    # 只靠 sudo -H 在某些环境（如 env_reset 被改过）不一定生效，写错地方就白装。
    sudo -u "$REAL_USER" -H env \
      HOME="$REAL_HOME" \
      XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/${REAL_UID}}" \
      DBUS_SESSION_BUS_ADDRESS="${DBUS_SESSION_BUS_ADDRESS:-unix:path=/run/user/${REAL_UID}/bus}" \
      "$@"
  else
    "$@"
  fi
}

# 写不进去时给出可直接复制的提权命令，而不是抛一句 Permission denied
die_no_perm() {
  echo "" >&2
  echo "写不进去：$1" >&2
  echo "这台机器上可能需要提权。请改用下面这条（参数保持不变）：" >&2
  echo "" >&2
  echo "  curl -fsSL <平台地址>/api/v1/public/marvis-exec/install.sh | sudo sh -s -- \\" >&2
  echo "       --server '$SERVER' --id '$EXEC_ID' --secret '$SECRET'" >&2
  echo "" >&2
  echo "用 sudo 时文件与服务仍会装到你自己的账号下，不会变成 root 的。" >&2
  exit 1
}

os=$(uname -s)
arch=$(uname -m)
case "$os" in
  Darwin) plat_os=darwin ;;
  Linux)  plat_os=linux ;;
  *) echo "不支持的系统：${os}（Windows 用 install.ps1 那条命令）" >&2; exit 1 ;;
esac
case "$arch" in
  arm64|aarch64) plat_arch=arm64 ;;
  x86_64|amd64)  plat_arch=amd64 ;;
  *) echo "不支持的架构：$arch" >&2; exit 1 ;;
esac
platform="$plat_os-$plat_arch"

# --server 是 ws(s)://（执行器拨号用），HTTP 接口要换成 http(s)://
api=$(printf '%s' "$SERVER" | sed -e 's#^wss://#https://#' -e 's#^ws://#http://#')
api=${api%/}

[ -n "$REAL_HOME" ] || die_no_perm "无法确定家目录"
# 配置/日志仍然在用户家目录（执行器以用户身份跑，要读到本机客户端的登录态）
statedir="$REAL_HOME/.marvis-exec"
if ! mkdir -p "$statedir" 2>/dev/null; then
  die_no_perm "$statedir 建不出来"
fi
# 旧版本可能被 root 装过（目录 root 所有），提权时顺手改回来
if [ -n "$REAL_USER" ]; then
  chown -R "$REAL_UID" "$statedir" 2>/dev/null || true
fi
if [ ! -w "$statedir" ]; then
  die_no_perm "$statedir 不可写（可能之前用 sudo 装成了 root 所有）"
fi

# ---- 二进制装成系统命令 ------------------------------------------------
# 装到哪里：/usr/local/bin/marvis-exec —— 装完就能直接敲 marvis-exec status，
# 不用记住家目录里的长路径；服务单元的 ExecStart 也指向这个稳定路径，
# 之后重装/换版本不会留下旧路径的孤儿服务。
# 没有 /usr/local/bin 写权限（且不是 root）时退到 ~/.local/bin，并提示加 PATH。
# MARVIS_EXEC_BIN_DIR 可覆盖（测试/自定前缀用）。
BIN_DIR="${MARVIS_EXEC_BIN_DIR:-}"
if [ -z "$BIN_DIR" ]; then
  if [ -w /usr/local/bin ] 2>/dev/null || [ "$(id -u)" = "0" ]; then
    BIN_DIR="/usr/local/bin"
  else
    BIN_DIR="$REAL_HOME/.local/bin"
  fi
fi
if ! mkdir -p "$BIN_DIR" 2>/dev/null; then
  die_no_perm "$BIN_DIR 建不出来（试试 MARVIS_EXEC_BIN_DIR=\$HOME/.local/bin）"
fi
if [ ! -w "$BIN_DIR" ]; then
  die_no_perm "$BIN_DIR 不可写"
fi
INSTALL_BIN="$BIN_DIR/marvis-exec"

tmpdir=$(mktemp -d 2>/dev/null || echo "$statedir/.tmp")
mkdir -p "$tmpdir"
trap 'rm -rf "$tmpdir"' EXIT INT TERM

echo "→ 下载 marvis-exec（${platform}）"
curl -fsSL -H "X-Exec-Id: $EXEC_ID" -H "X-Exec-Secret: $SECRET" \
     "$api/api/v1/public/marvis-exec/bundle?platform=$platform" -o "$tmpdir/marvis-exec.zip"

command -v unzip >/dev/null 2>&1 || { echo "缺少 unzip" >&2; exit 1; }
unzip -oq "$tmpdir/marvis-exec.zip" -d "$tmpdir"
rm -f "$tmpdir/marvis-exec.zip"

echo "→ 安装命令到 ${INSTALL_BIN}"
# 先写临时文件再原子替换：正在运行的旧进程不受影响，装一半也不会留下坏二进制
cp "$tmpdir/marvis-exec" "$INSTALL_BIN.new"
chmod 755 "$INSTALL_BIN.new"
mv -f "$INSTALL_BIN.new" "$INSTALL_BIN"

echo "→ 写配置（${statedir}/config.json）"
as_user "$INSTALL_BIN" config --server "$SERVER" --id "$EXEC_ID" --secret "$SECRET"

# 钥匙串免授权：macOS 读客户端登录态要解密 cookie，密钥在登录钥匙串里。
# 不做这一步，第一次导入就会弹授权框——而且是每轮询一次弹一次，用户会被弹几十次
# （2026-12-09 实报）。这里一次性授权，之后读取不再询问。
# 注意：必须在用户自己的会话里执行（as_user），因为钥匙串是**每个用户**独立的；
# 用 sudo/root 做等于给 root 的钥匙串授权，对用户毫无用处。
if [ "$(uname -s)" = "Darwin" ]; then
  echo "→ 授权钥匙串（只需一次，可能要求输入登录密码）"
  if ! as_user "$INSTALL_BIN" keychain-trust; then
    echo "  ! 钥匙串授权未完成。稍后可手动重试：marvis-exec keychain-trust"
    echo "    （不授权也能用，但每次导入登录态都会弹一次授权框）"
  fi
fi

echo "→ 装成服务（开机自启，装到 ${REAL_USER:-${USER:-当前用户}} 名下）"
as_user "$INSTALL_BIN" install

case ":$PATH:" in
  *":$BIN_DIR:"*) ;;
  *)
    echo
    echo "提示：${BIN_DIR} 不在 PATH 里，直接敲 marvis-exec 会找不到。加一行到 ~/.zshrc 或 ~/.bashrc："
    echo "  export PATH=\"${BIN_DIR}:\$PATH\""
    ;;
esac

echo
echo "安装完成。现在可以直接用系统命令："
echo "  marvis-exec status    看配置与运行状态"
echo "  marvis-exec logs      看日志尾部"
echo "  marvis-exec restart   重启"
echo "回到平台页面点「刷新列表」，这台执行器就会出现在列表里。"
"""


_PS_INSTALLER = r"""param(
  [Parameter(Mandatory=$true)][string]$Server,
  [Parameter(Mandatory=$true)][string]$Id,
  [Parameter(Mandatory=$true)][string]$Secret
)
$ErrorActionPreference = 'Stop'

# --server 是 ws(s)://（执行器拨号用），HTTP 接口要换成 http(s)://
$api = $Server -replace '^wss://', 'https://' -replace '^ws://', 'http://'
$api = $api.TrimEnd('/')

# 提权判断：schtasks 的 ONSTART（开机自启）与写 Program Files 都必须管理员
$isAdmin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)

# 配置/日志留在用户目录（执行器以该用户身份跑，要读到本机客户端的登录态）
$stateDir = Join-Path $env:USERPROFILE '.marvis-exec'
New-Item -ItemType Directory -Force -Path $stateDir | Out-Null

# 二进制装成系统命令：管理员装到 Program Files（全机 PATH 可见），
# 否则退到 LOCALAPPDATA 并写用户 PATH。装完直接敲 marvis-exec 就行。
if ($isAdmin) {
  $binDir = Join-Path $env:ProgramFiles 'marvis-exec'
  $scope = 'Machine'
} else {
  $binDir = Join-Path $env:LOCALAPPDATA 'marvis-exec'
  $scope = 'User'
}
New-Item -ItemType Directory -Force -Path $binDir | Out-Null

Write-Host "→ 下载 marvis-exec（windows-amd64）"
$tmp = Join-Path ([System.IO.Path]::GetTempPath()) ('marvis-exec-' + [System.Guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Force -Path $tmp | Out-Null
$zip = Join-Path $tmp 'marvis-exec.zip'
$headers = @{ 'X-Exec-Id' = $Id; 'X-Exec-Secret' = $Secret }
Invoke-WebRequest -UseBasicParsing -Uri "$api/api/v1/public/marvis-exec/bundle?platform=windows-amd64" -Headers $headers -OutFile $zip
Expand-Archive -Path $zip -DestinationPath $tmp -Force

$exe = Join-Path $binDir 'marvis-exec.exe'
Write-Host "→ 安装命令到 $exe"
Copy-Item (Join-Path $tmp 'marvis-exec.exe') $exe -Force
Remove-Item $tmp -Recurse -Force -ErrorAction SilentlyContinue

# 加进 PATH（幂等；只在缺的时候加）
$currentPath = [Environment]::GetEnvironmentVariable('Path', $scope)
if (($currentPath -split ';') -notcontains $binDir) {
  [Environment]::SetEnvironmentVariable('Path', ($currentPath.TrimEnd(';') + ';' + $binDir), $scope)
  Write-Host "→ 已把 $binDir 加入 $scope PATH（新开的终端生效）"
}
$env:Path = $env:Path.TrimEnd(';') + ';' + $binDir

Write-Host '→ 写配置'
& $exe config --server $Server --id $Id --secret $Secret

if ($isAdmin) {
  Write-Host '→ 装成开机启动任务（管理员）'
  & $exe install --boot
} else {
  Write-Warning '当前不是管理员：先装成「登录后自启」。要开机自启，请用「以管理员身份运行」打开 PowerShell 重跑这条命令。'
  & $exe install
}

Write-Host ''
Write-Host '安装完成。新开一个终端即可直接用系统命令：'
Write-Host '  marvis-exec status    看配置与运行状态'
Write-Host '  marvis-exec logs      看日志尾部'
Write-Host '  marvis-exec restart   重启'
Write-Host '回到平台页面点「刷新列表」，这台执行器就会出现在列表里。'
"""


@router.get("/install.sh", response_class=PlainTextResponse)
async def install_sh():
    """POSIX 一键安装脚本（macOS / Linux）。"""
    return PlainTextResponse(_POSIX_INSTALLER, media_type="text/x-shellscript; charset=utf-8")


@router.get("/install.ps1", response_class=PlainTextResponse)
async def install_ps1():
    """Windows 一键安装脚本（PowerShell）。"""
    return PlainTextResponse(_PS_INSTALLER, media_type="text/plain; charset=utf-8")


@router.get("/bundle")
async def download_bundle_for_install(
    platform: str = "",
    # 用 Annotated 而不是 Header(default=None)：直接调用（单测）时默认值就是 None，
    # 不会把 Header 对象当参数值传进来。
    x_exec_id: Annotated[str | None, Header(alias="X-Exec-Id")] = None,
    x_exec_secret: Annotated[str | None, Header(alias="X-Exec-Secret")] = None,
):
    """按平台下发单个二进制的 zip；凭 exec_id + secret 请求头鉴权。

    与 WS 连接同一套判据（id 存在、未吊销、sha256(secret) 命中），
    所以「能装」等价于「装机凭据确实有效」，不需要额外的安装票据。
    """
    exec_id = (x_exec_id or "").strip()
    secret = (x_exec_secret or "").strip()
    if not exec_id or not secret:
        raise HTTPException(status_code=401, detail="缺少 X-Exec-Id / X-Exec-Secret")
    row = await MarvisExec.get_or_none(id=exec_id)
    if row is None:
        raise HTTPException(status_code=404, detail="执行器不存在")
    if row.status == "revoked":
        raise HTTPException(status_code=403, detail="执行器已吊销")
    if not row.secret_hash or hash_secret(secret) != row.secret_hash:
        raise HTTPException(status_code=403, detail="secret 不正确")
    path = build_bundle_zip(platform.strip())
    return FileResponse(path, media_type="application/zip",
                        filename=("marvis-exec-%s.zip" % platform) if platform else "marvis-exec.zip")
