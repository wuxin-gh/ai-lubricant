// 创空间仓库工件渲染：Dockerfile / entrypoint.sh / orcad-launch.sh + 网关。
//
// 对应仓库里 `user_platform/studio_deploy.py` + `nps_studio_artifacts.py` 的写法，平台约束一致：
//
// * 容器**必须**监听 `0.0.0.0:7860`（端口写死）。这里 7860 归网关（gateway.js）独占。
// * `/mnt/workspace` 是唯一持久卷，**构建期不可用**；所以能烘进镜像的（网关、orcad 发行包、
//   ttyd）在构建期下载到位，必须跨重建保留的（orcad 数据目录、ttyd 密码）放 `/mnt/workspace`。
// * 构建机恒在阿里云国内 → apt / npm 默认走阿里云镜像与 npmmirror（可用设置覆盖）。
// * 仓库里**零密钥**：网关令牌、ttyd 密码都来自创空间密文变量。
//
// 三种模板共用一个网关、一套令牌，只有上游不同：
//   模板 A `orca`：容器内 `orca serve`（orcad，127.0.0.1:6768），网关反代 HTTP/WS 并代发 Cookie。
//   模板 B `ttyd`：容器内 ttyd（127.0.0.1:7681，账号 orca / 密码来自密文变量），网关再叠一层令牌。
//   模板 both：同一容器同时起 orcad(6768) 与 ttyd(7681)，网关按路径分流：`/orca*` → orcad，
//     其余（`/`、`/ws`、ttyd 静态资源）→ ttyd。两边共用同一个网关令牌。
//
// 占位符统一 `@@NAME@@`，渲染时一次性替换；未替换的占位符会原样留在仓库里，便于排查漏配。
import { readFileSync } from 'node:fs'
import { fileURLToPath } from 'node:url'

export type TemplateId = 'orca' | 'ttyd' | 'both'

/**
 * 网关源码：`src/gateway.js` 是唯一真相（既随仓库提交、又能本地 `node src/gateway.js` 跑单测），
 * 渲染时原样读出来推到创空间仓库，不在 TS 里复制一份。
 */
export function gatewaySource(): string {
  return readFileSync(fileURLToPath(new URL('./gateway.js', import.meta.url)), 'utf8')
}

export const TOKEN_ENV = 'ORCA_GATEWAY_TOKEN'
export const TTYD_PASSWORD_ENV = 'ORCA_TTYD_PASSWORD'
export const TTYD_USER = 'orca'

/** 与 worker 设置项同名的可选参数；全为空时渲染出的是可复现的默认值。 */
export interface RenderOptions {
  orcaRuntimeUrl?: string
  orcaRuntimeVersion?: string
  orcaRuntimeSha256?: string
  ttydUrl?: string
  aptMirror?: string
  npmRegistry?: string
}

export const DEFAULT_ORCA_RUNTIME_VERSION = '1.4.312'
export const DEFAULT_ORCA_RUNTIME_URL =
  `https://github.com/stablyai/orca/releases/download/v${DEFAULT_ORCA_RUNTIME_VERSION}/orca-server-linux-x64.tar.gz`
export const DEFAULT_TTYD_URL =
  'https://github.com/tsl0922/ttyd/releases/download/1.7.7/ttyd.x86_64'

export interface TemplateInfo {
  id: TemplateId
  name: string
  summary: string
  details: string[]
}

export const TEMPLATES: TemplateInfo[] = [
  {
    id: 'orca',
    name: 'Orca 远端服务器',
    summary: '容器内跑 orcad（orcad-server.js，127.0.0.1:6768），网关反代 HTTP 与 WebSocket；配对链接在运行日志里。',
    details: [
      '镜像里下载 Orca 服务器发行包（orca-server-linux-x64.tar.gz），用发行包自带 Node 启动 orcad；数据目录在 /mnt/workspace/orca-data（重建里配对身份还在）',
      '7860 → 网关 → 127.0.0.1:6768；网关校验 ORCA_GATEWAY_TOKEN，浏览器用 /?token=… 打开即种 Cookie',
      '外部接入：运行日志里 orcad 打印的 Pairing URL（orca://pair?...）→ 本机 orca environment add --name <名字> --pairing-code <链接>',
      '已知限制：orcad 绑定 127.0.0.1，外部唯一入口是 7860 网关（令牌校验）'
    ]
  },
  {
    id: 'ttyd',
    name: '网页终端',
    summary: '容器内跑 ttyd 网页终端（127.0.0.1:7681），网关校验随机令牌并代填 ttyd Basic 凭据。',
    details: [
      'ttyd 以可写模式运行（-W），密码来自创空间密文 ORCA_TTYD_PASSWORD',
      '网关令牌（所有请求，含 WebSocket）；通过后网关替浏览器补 ttyd Basic（平台边缘会改写 Authorization）',
      '页面里的「复制/粘贴/下载/上传」按钮会读写服务器上的 /tmp/orca-clipboard 与 /tmp/orca-files（容器内临时目录）',
      '不是 22 端口真 SSH：没有中继做不到，本模板只提供浏览器里的终端'
    ]
  },
  {
    id: 'both',
    name: '两者都要（推荐）',
    summary: '同一容器同时跑 ttyd 网页终端与 orcad 远端 Orca：`/` 打开网页终端，`/orca` 给 Orca 客户端配对/连接；共用一个网关令牌。',
    details: [
      'ttyd（127.0.0.1:7681）与 orcad（127.0.0.1:6768）同时运行；网关 7860 按路径分流：`/` 与 `/ws` → ttyd，`/orca*` → orcad（剥掉 /orca 前缀后转发）',
      'orcad 的配对地址写为 `https://<域名>/orca`，配对链接里的 endpoint 就是 `wss://<域名>/orca`，经网关 WS 直达 orcad',
      '网页终端：浏览器打开带令牌地址 `/?token=…` → 直接进 ttyd（Basic 由网关代填）',
      '远端 Orca：运行日志里的 `orca://pair?...` → 本机 `orca environment add --name studio --pairing-code <链接>`',
      '两边共用一个 ORCA_GATEWAY_TOKEN；/__orca/status 分别回报 ttyd 与 orcad 两个上游的存活状态'
    ]
  }
]

// 注意：node:*-bookworm-slim 镜像里**没有** ca-certificates，apt 走 HTTPS 会因证书不受信而失败
// （"No system certificates available" → 找不到任何包）。所以换镜像必须用 `http://`，不能用 https；
// ca-certificates 装好之后，后面构建期 curl 下载 ttyd / orca 发行包再走 HTTPS 就没问题了。
const APT_BLOCK = `RUN set -eu; \\
    if [ -n "@@APT_MIRROR@@" ]; then \\
      sed -i "s#http://deb.debian.org#http://@@APT_MIRROR@@#g; s#http://security.debian.org#http://@@APT_MIRROR@@#g" /etc/apt/sources.list.d/debian.sources 2>/dev/null || true; \\
    fi; \\
    apt-get update; \\
    apt-get install -y --no-install-recommends ca-certificates curl xz-utils tar gzip procps tmux; \\
    rm -rf /var/lib/apt/lists/*`

const DOCKERFILE_HEADER = `# ModelScope 创空间容器镜像（由 Orca 插件 modelscope-studio 生成，整仓覆盖，勿手工编辑）。
#
# 三种模板共用：Debian 12 + Node 24（orcad 启动器要求 Node >= 24；Torch 镜像里的 Node 12 更不行）。
# 7860 只归网关；上游只监听 127.0.0.1：
#   模板 A：orca serve（orcad）127.0.0.1:6768
#   模板 B：ttyd 127.0.0.1:7681
#   模板 both：orcad(6768) + ttyd(7681)，网关按路径分流（/orca → orcad，其余 → ttyd）
# 仓库里不含任何密钥：网关令牌 / ttyd 密码均由创空间密文变量在运行时注入。
FROM node:24-bookworm-slim

# ── 运行基础 ───────────────────────────────────────────────────────────────
${APT_BLOCK}

# ── 模板 A：Orca 服务器发行包（下载到镜像层，git 里不放二进制）──────────────
ARG ORCA_RUNTIME_URL=@@ORCA_RUNTIME_URL@@
ARG ORCA_RUNTIME_SHA256=@@ORCA_RUNTIME_SHA256@@
RUN set -eu; \\
    mkdir -p /opt/orca-dl; \\
    curl -fL --retry 3 --retry-delay 2 -o /opt/orca-dl/orca-server.tar.gz "$ORCA_RUNTIME_URL"; \\
    if [ -n "$ORCA_RUNTIME_SHA256" ]; then \\
      echo "$ORCA_RUNTIME_SHA256  /opt/orca-dl/orca-server.tar.gz" | sha256sum -c -; \\
    fi; \\
    mkdir -p /opt/orca-server; \\
    tar -xzf /opt/orca-dl/orca-server.tar.gz -C /opt/orca-server --strip-components=1; \\
    test -f /opt/orca-server/orcad/orcad-server.js; \\
    chmod +x /opt/orca-server/orcad/bin/*; \\
    rm -f /opt/orca-dl/orca-server.tar.gz

# ── 模板 B：ttyd（网页终端）────────────────────────────────────────────────
ARG TTYD_URL=@@TTYD_URL@@
RUN set -eu; \\
    curl -fL --retry 3 --retry-delay 2 -o /usr/local/bin/ttyd "$TTYD_URL"; \\
    chmod +x /usr/local/bin/ttyd; \\
    /usr/local/bin/ttyd --version

# ── 网关与入口 ─────────────────────────────────────────────────────────────
WORKDIR /opt/orca-studio
COPY gateway.js /opt/orca-studio/gateway.js
COPY entrypoint.sh /opt/orca-studio/entrypoint.sh
COPY orcad-launch.sh /opt/orca-studio/orcad-launch.sh
COPY README.md /opt/orca-studio/README.md
RUN chmod +x /opt/orca-studio/entrypoint.sh /opt/orca-studio/orcad-launch.sh

ENV ORCA_STUDIO_TEMPLATE=@@TEMPLATE@@ \\
    ORCA_GATEWAY_PORT=7860 \\
    ORCA_USER_DATA_PATH=/mnt/workspace/orca-data \\
    NPM_CONFIG_REGISTRY=@@NPM_REGISTRY@@ \\
    LANG=C.UTF-8

EXPOSE 7860
# 网关是 PID 1：它先占住 7860（平台判活的唯一依据），再拉起上游并在上游退出时重启它。
CMD ["/opt/orca-studio/entrypoint.sh"]
`

const ENTRYPOINT_SH = `#!/bin/bash
# 容器入口（PID 1）：网关占 7860 → 拉起模板对应的上游 → 守护它们。
#
# 这个脚本是整个容器唯一的入口，默认模板是 A（orca），启用的模板由 Dockerfile 的 ENV
# ORCA_STUDIO_TEMPLATE 决定：
#   orca：orca serve（orcad）127.0.0.1:6768
#   ttyd：ttyd 网页终端 127.0.0.1:7681
#   both：两者都起，网关按路径分流（/orca* → orcad，其余 → ttyd）
# 独立脚本 orcad-launch.sh 也可以单独用来启停 orcad（方便排障）。
set -u

TEMPLATE="\${ORCA_STUDIO_TEMPLATE:-orca}"
ORCA_PID=""
TTYD_PID=""
GATEWAY_PID=""

log() { echo "[entrypoint] $*"; }

case "$TEMPLATE" in
  orca|ttyd|both) ;;
  *)
    log "unknown ORCA_STUDIO_TEMPLATE=$TEMPLATE (want orca|ttyd|both)"; exit 2
    ;;
esac

# ── 预检：令牌缺失时仍然先起网关（/__orca/status 能告诉主人「没配令牌」），
#    但不放行任何业务请求（网关自己 fail closed）。
if [ -z "\${ORCA_GATEWAY_TOKEN:-}" ] || [ "\${#ORCA_GATEWAY_TOKEN}" -lt 16 ]; then
  log "WARNING: ORCA_GATEWAY_TOKEN missing or shorter than 16 chars; gateway will refuse all traffic"
fi
if [ "$TEMPLATE" = "ttyd" ] || [ "$TEMPLATE" = "both" ]; then
  if [ -z "\${ORCA_TTYD_PASSWORD:-}" ]; then
    log "WARNING: ORCA_TTYD_PASSWORD missing; ttyd login will be unusable until it is written as a studio secret"
  fi
fi

# ── 持久卷：构建期不存在，运行时才挂上。
mkdir -p /mnt/workspace/orca-data /mnt/workspace/ttyd 2>/dev/null || true
mkdir -p /tmp/orca-clipboard /tmp/orca-files

# both 模式下 orcad 挂在 /orca 子路径：配对地址带 /orca，配对链接里的 endpoint 就是
# wss://<域名>/orca，经网关的 WS 分流直达 orcad。
# ORCA_PUBLIC_HOST 可能已经带 https://（插件写的是体验页域名），这里规范化后再拼子路径。
if [ "$TEMPLATE" = "both" ] && [ -n "\${ORCA_PUBLIC_HOST:-}" ]; then
  PAIRING_HOST="\${ORCA_PUBLIC_HOST#https://}"
  PAIRING_HOST="\${PAIRING_HOST#http://}"
  PAIRING_HOST="\${PAIRING_HOST%/}"
  export ORCA_PAIRING_ADDRESS="https://\${PAIRING_HOST}/orca"
fi

export ORCA_GATEWAY_TTYD_UPSTREAM="127.0.0.1:7681"
export ORCA_GATEWAY_ORCA_UPSTREAM="127.0.0.1:6768"
export ORCA_GATEWAY_READY_FILE=/tmp/orca-gateway.ready

start_orca() {
  log "starting orcad on 127.0.0.1:6768 (pairing=\${ORCA_PAIRING_ADDRESS:-default})"
  /opt/orca-studio/orcad-launch.sh &
  ORCA_PID=$!
}

start_ttyd() {
  log "starting ttyd on 127.0.0.1:7681"
  local cred="orca:\${ORCA_TTYD_PASSWORD:-}"
  /usr/local/bin/ttyd -p 7681 -i 127.0.0.1 -W -a -c "$cred" \\
    -t fontSize=14 -t disableLeaveAlert=true \\
    --cwd /mnt/workspace \\
    tmux new -A -s main &
  TTYD_PID=$!
}

start_upstreams() {
  case "$TEMPLATE" in
    orca) start_orca ;;
    ttyd) start_ttyd ;;
    both) start_orca; start_ttyd ;;
  esac
}

start_gateway() {
  log "starting gateway on 0.0.0.0:7860 (template=$TEMPLATE)"
  node /opt/orca-studio/gateway.js &
  GATEWAY_PID=$!
}

stop_all() {
  log "shutting down"
  [ -n "\${GATEWAY_PID:-}" ] && kill "$GATEWAY_PID" 2>/dev/null || true
  [ -n "\${ORCA_PID:-}" ] && kill "$ORCA_PID" 2>/dev/null || true
  [ -n "\${TTYD_PID:-}" ] && kill "$TTYD_PID" 2>/dev/null || true
  wait 2>/dev/null || true
  exit 0
}
trap stop_all TERM INT

start_gateway
start_upstreams

# 刷新心跳文件：上游进程还活着就 touch（网关 /__orca/status 按 mtime 判活）。
touch_heartbeats() {
  case "$TEMPLATE" in
    orca)
      kill -0 "$ORCA_PID" 2>/dev/null && : > /tmp/orca-gateway-orca.alive
      ;;
    ttyd)
      kill -0 "$TTYD_PID" 2>/dev/null && : > /tmp/orca-gateway-ttyd.alive
      ;;
    both)
      kill -0 "$ORCA_PID" 2>/dev/null && : > /tmp/orca-gateway-orca.alive
      kill -0 "$TTYD_PID" 2>/dev/null && : > /tmp/orca-gateway-ttyd.alive
      ;;
  esac
}
# 立即写一次，免得首 30s 内 /__orca/status 显示 false。
touch_heartbeats

while :; do
  sleep 30
  if ! kill -0 "$GATEWAY_PID" 2>/dev/null; then
    log "gateway died, restarting"
    start_gateway
  fi
  case "$TEMPLATE" in
    orca)
      if ! kill -0 "$ORCA_PID" 2>/dev/null; then
        log "upstream (orcad) died, restarting"
        start_orca
      fi
      ;;
    ttyd)
      if ! kill -0 "$TTYD_PID" 2>/dev/null; then
        log "upstream (ttyd) died, restarting"
        start_ttyd
      fi
      ;;
    both)
      if ! kill -0 "$ORCA_PID" 2>/dev/null; then
        log "upstream (orcad) died, restarting"
        start_orca
      fi
      if ! kill -0 "$TTYD_PID" 2>/dev/null; then
        log "upstream (ttyd) died, restarting"
        start_ttyd
      fi
      ;;
  esac
  touch_heartbeats
done
`

const ORCAD_LAUNCH_SH = `#!/bin/bash
# orcad 启动脚本（模板 A）：参数全部由本脚本决定，后端不需要接触容器细节。
#
# 为什么是 orcad：Orca 桌面端的 orca serve 要 Electron（无桌面登录跑不起来），orcad 是同一套
# 服务端的纯 Node 宿主；发行包 orca-server-linux-x64.tar.gz 里的 orcad/ 目录就是完整运行时
# （orcad-server.js + .runtime-node + bin/orca-terminal-host）。
# 数据目录放持久卷：重建容器后配对身份、工作区、终端历史都还在。
#
# 两个必须遵守的 orcad 约束（真机踩过）：
#   1) orcad 的入口是 orcad-server.js <flags>，**没有 serve 子命令**（serve 属于 orca CLI / out/cli/index.js）。
#      直接传 serve 会报 "Unknown argument: serve" 并退出。
#   2) orcad **必须用它自带的 Node 运行时**启动：包里的 orcad/.runtime-node 记录了
#      runtimes/node-<sha>/bin/node 的 sha，用系统 node（即便同为 v24）会被拒绝：
#      "Start the Orca server with its bundled Node.js runtime"。
set -u

ORCA_ROOT="\${ORCA_SERVER_ROOT:-/opt/orca-server}"
DATA_DIR="\${ORCA_USER_DATA_PATH:-/mnt/workspace/orca-data}"
PUBLIC_HOST="\${ORCA_PUBLIC_HOST:-}"
# 配对地址：both 模式下 entrypoint 会把它设成 https://<域名>/orca（带子路径），
# 这样配对链接里的 endpoint 就是 wss://<域名>/orca，经网关 WS 分流直达 orcad。
# 单模板 A 没有 ORCA_PAIRING_ADDRESS 时回退到裸域名 ORCA_PUBLIC_HOST。
PAIRING_ADDRESS="\${ORCA_PAIRING_ADDRESS:-}"
PORT="\${ORCA_SERVE_PORT:-6768}"

# 持久卷上给 orcad 一个 0700 私有数据根：orcad 会拒绝「他人可访问 / 属主不是自己」的数据目录。
mkdir -p "$DATA_DIR"
chmod 700 "$DATA_DIR" 2>/dev/null || true

# 解析自带 Node：.runtime-node 是一行 sha，对应 runtimes/node-<sha>/bin/node。
NODE_BIN=""
if [ -r "$ORCA_ROOT/orcad/.runtime-node" ]; then
  NODE_SHA="$(tr -d '[:space:]' < "$ORCA_ROOT/orcad/.runtime-node")"
  CAND="$ORCA_ROOT/runtimes/node-\${NODE_SHA}/bin/node"
  if [ -x "$CAND" ]; then NODE_BIN="$CAND"; fi
fi
if [ -z "$NODE_BIN" ]; then
  echo "[orcad] bundled Node runtime missing under $ORCA_ROOT/runtimes; refusing to start (orcad rejects system node)" >&2
  exit 78
fi

# 对外地址：创空间域名由插件以明文变量 ORCA_PUBLIC_HOST 写入（不是密钥）。
# 它只影响配对链接里印的地址；网关在 7860 接所有外部流量，再反代到 127.0.0.1:6768。
# 外部唯一入口是网关（令牌校验），orcad 自己只绑 127.0.0.1。
# --allow-public：网关把公网客户端转成来自 127.0.0.1 的连接，但 orcad 会按来源复核；
# 显式放行，真正的门是网关令牌。orcad 本身仍只绑 127.0.0.1，外部无法直连。
set -- \\
  --port "$PORT" \\
  --bind 127.0.0.1 \\
  --allow-public \\
  --grant-desktop-control
if [ -n "$PAIRING_ADDRESS" ]; then
  set -- "$@" --pairing-address "$PAIRING_ADDRESS"
elif [ -n "$PUBLIC_HOST" ]; then
  set -- "$@" --pairing-address "$PUBLIC_HOST"
fi

echo "[orcad] exec $NODE_BIN $ORCA_ROOT/orcad/orcad-server.js $* (data=$DATA_DIR)"
export ORCA_USER_DATA_PATH="$DATA_DIR"
# 别把宿主 Orca 的路径类变量漏进来，避免 orcad 误以为要连宿主 app。
unset ORCA_APP_EXECUTABLE ORCA_SERVE_RUNTIME
exec "$NODE_BIN" "$ORCA_ROOT/orcad/orcad-server.js" "$@"
`

const README = `# Orca 创空间（由 Orca 插件 modelscope-studio 生成）

本仓库由插件整仓覆盖，请勿手工编辑。

- 容器入口：\`entrypoint.sh\`（网关占 0.0.0.0:7860，上游只监听 127.0.0.1）
- 模板：@@TEMPLATE@@（orca = Orca 远端服务器 / ttyd = 网页终端 / both = 两者都要；both 下 /orca → orcad，其余 → ttyd）
- 鉴权：所有请求必须带创空间密文变量 \`ORCA_GATEWAY_TOKEN\` 里的随机令牌
  （\`Authorization: Bearer\`、Cookie \`orca_gw\`、或浏览器打开 \`/?token=…\`）
- 健康：\`/__orca/status\`（公开，不含秘密）
- 密钥：一律在创空间「设置 → 环境变量（密文）」里，本仓库不含任何密钥
`

export interface Artifacts {
  [path: string]: string
}

/** 按模板渲染要推给创空间仓库的全部文件（相对路径 → 内容）。不含任何密钥。 */
export function renderArtifacts(template: TemplateId, options: RenderOptions = {}): Artifacts {
  const aptMirror = options.aptMirror ?? 'mirrors.aliyun.com'
  const npmRegistry = options.npmRegistry || 'https://registry.npmmirror.com'
  const replace = (source: string): string =>
    source
      .replaceAll('@@TEMPLATE@@', template)
      .replaceAll('@@APT_MIRROR@@', aptMirror)
      .replaceAll('@@NPM_REGISTRY@@', npmRegistry)
      .replaceAll('@@ORCA_RUNTIME_URL@@', options.orcaRuntimeUrl || DEFAULT_ORCA_RUNTIME_URL)
      .replaceAll('@@ORCA_RUNTIME_SHA256@@', options.orcaRuntimeSha256 || '')
      .replaceAll('@@TTYD_URL@@', options.ttydUrl || DEFAULT_TTYD_URL)
  return {
    Dockerfile: replace(DOCKERFILE_HEADER),
    'entrypoint.sh': replace(ENTRYPOINT_SH),
    'orcad-launch.sh': replace(ORCAD_LAUNCH_SH),
    'gateway.js': gatewaySource(),
    'README.md': replace(README)
  }
}

/** 创空间运行时要写的明文环境变量（不含秘密；令牌走密文接口）。 */
export function plainVariables(orcaRuntimeVersion: string): Record<string, string> {
  return {
    ORCA_SERVER_VERSION: orcaRuntimeVersion || DEFAULT_ORCA_RUNTIME_VERSION,
    TZ: 'Asia/Shanghai'
  }
}

/** 仓库名：orca-<模板>-<随机后缀>；只用小写字母数字与短横线。 */
export function newRepoName(template: TemplateId, randomSuffix: string): string {
  const suffix = randomSuffix.toLowerCase().replace(/[^a-z0-9]/g, '').slice(0, 8) || 'test'
  return `orca-${template}-${suffix}`
}

/** 网关令牌：32 字节随机 → 64 位十六进制，够长、无歧义字符。 */
export function newToken(byteLength = 32): string {
  const bytes = new Uint8Array(byteLength)
  globalThis.crypto.getRandomValues(bytes)
  return Array.from(bytes, (b) => b.toString(16).padStart(2, '0')).join('')
}
