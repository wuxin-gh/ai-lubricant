"""NPS 创空间（ModelScope Studio）工件渲染：npc 客户端 + 容器内 watchdog。

与 studio_deploy 的节点工件的关系
---------------------------------
同一套创空间平台约束（容器必须监听 0.0.0.0:7860、构建期拿不到 /mnt/workspace、
构建机在阿里云国内），但容器里跑的不是我们的节点二进制，而是两个进程：

* **watchdog**（PID 1）：占住 7860、拉起并监管 npc、按间隔向平台上报心跳；
* **npc**：拨到 NPS 服务端，死了由 watchdog 拉起。

为什么入口是 watchdog 而不是 npc：容器重启后入口脚本重跑，npc 交给 watchdog 拉起
与监管；平台侧只看心跳——心跳能到 = 容器活着且出网正常，**不依赖 NPS 面板**就能
判定可用性。「npc 进程在不在」由心跳里的 npc_alive 分开上报，不混成一个绿灯。

凭据全部走创空间**环境变量**（平台经 OpenAPI variables 接口写入），仓库里不留
任何密钥：NPS_ADDR / NPS_VKEY（npc 用）、SERVER_URL / STUDIO_ID / STUDIO_SECRET
（watchdog 心跳用）。
"""
from __future__ import annotations

import os

# npc v0.26.10（ehang-io/nps 的发行版；yisier/nps 分支同构）。创空间构建机在国内，
# GitHub 可能慢——运维可用 NPS_STUDIO_NPC_URL 指向自建镜像/代理。
_DEFAULT_NPC_URL = (
    "https://github.com/ehang-io/nps/releases/download/v0.26.10/_linux_amd64_client.tar.gz"
)

# 模板用 r-string：行尾反斜杠是 Dockerfile / shell 的续行符，必须原样保留。
_DOCKERFILE = r"""# ModelScope 创空间 NPS 客户端镜像（由 ai-lubricant 生成，勿手工编辑）。
#
# 容器里两个进程：watchdog（自检 + 心跳，PID 1）和 npc（拨到 NPS 服务端）。
# 凭据（NPS_ADDR/NPS_VKEY/SERVER_URL/STUDIO_ID/STUDIO_SECRET）由平台经 OpenAPI 写入
# 创空间环境变量，不进仓库。
FROM alpine:3.20

ARG NPC_URL=@@NPC_URL@@

RUN set -eu; \
    apk add --no-cache ca-certificates curl tar gzip busybox-extras; \
    mkdir -p /opt/npc; \
    curl -fsSL "$NPC_URL" -o /tmp/npc.tar.gz; \
    tar -xzf /tmp/npc.tar.gz -C /opt/npc; \
    test -x /opt/npc/npc; \
    chmod +x /opt/npc/npc; \
    rm -f /tmp/npc.tar.gz

WORKDIR /opt/npc
COPY watchdog.sh /opt/npc/watchdog.sh
COPY www /opt/npc/www
RUN chmod +x /opt/npc/watchdog.sh

EXPOSE 7860
CMD ["/opt/npc/watchdog.sh"]
"""

_WATCHDOG_SH = r"""#!/bin/sh
# 容器入口（PID 1）：健康页占 7860 → 起 npc → 循环自检 + 心跳。
#
# npc 死了自动拉起；心跳连不上平台不算致命（下一轮再试）。平台只看心跳判定
# 可用性，所以这里必须持续、幂等地打。
set -u

: "${NPS_ADDR:?未设置 NPS_ADDR —— 请在创空间「设置 → 环境变量」补齐（host:port）}"
: "${NPS_VKEY:?未设置 NPS_VKEY —— 请在创空间「设置 → 环境变量」补齐}"
: "${SERVER_URL:?未设置 SERVER_URL —— 请在创空间「设置 → 环境变量」补齐（平台地址）}"
: "${STUDIO_ID:?未设置 STUDIO_ID}"
: "${STUDIO_SECRET:?未设置 STUDIO_SECRET}"

INTERVAL="${NPS_HEARTBEAT_INTERVAL:-30}"

mkdir -p /opt/npc/www
busybox httpd -f -p 7860 -h /opt/npc/www &

start_npc() {
  # 只打地址，不打 vkey。创空间日志在平台控制台可见。
  echo "[watchdog] starting npc -> $NPS_ADDR"
  /opt/npc/npc -server="$NPS_ADDR" -vkey="$NPS_VKEY" -type="${NPS_TYPE:-tcp}" &
  NPC_PID=$!
}

npc_alive() {
  # pgrep 在 alpine busybox 里可用；退出码 0 = npc 进程还在。
  pgrep -f "/opt/npc/npc" >/dev/null 2>&1
}

start_npc

while :; do
  sleep "$INTERVAL"
  if npc_alive; then
    NPC_STATE=alive
  else
    NPC_STATE=dead
    echo "[watchdog] npc died, restarting"
    start_npc
  fi
  # 心跳：curl -m 显式限制超时，避免挂死整个循环。
  payload='{"studio_id":"'"$STUDIO_ID"'","npc_alive":"'"$NPC_STATE"'"}'
  curl -sS -m 10 -X POST \
    -H "Content-Type: application/json" \
    -H "Authorization: Bearer $STUDIO_SECRET" \
    --data "$payload" \
    "$SERVER_URL/api/v1/nps-studios/heartbeat" >/dev/null 2>&1 || \
    echo "[watchdog] heartbeat failed (will retry)"
done
"""

_HEALTH_HTML = r"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>NPS 客户端</title>
  <style>
    body { margin: 0; font-family: -apple-system, "PingFang SC", sans-serif;
           background: #0f172a; color: #e2e8f0; display: grid; place-items: center;
           min-height: 100vh; }
    .card { max-width: 420px; padding: 28px 32px; border-radius: 14px;
            background: #1e293b; box-shadow: 0 10px 30px rgba(0,0,0,.35); }
    h1 { font-size: 18px; margin: 0 0 10px; }
    p { font-size: 13px; line-height: 1.7; color: #94a3b8; margin: 0; }
    code { color: #7dd3fc; }
  </style>
</head>
<body>
  <div class="card">
    <h1>NPS 客户端正在运行</h1>
    <p>本创空间由 <code>Ai Lubricant</code> 托管：容器内运行 <code>npc</code> 与
       自检程序，状态经心跳上报平台。服务端地址与凭据不在本页展示。</p>
  </div>
</body>
</html>
"""

_README = r"""# NPS 客户端创空间（Ai Lubricant 托管）

本仓库由平台生成并整仓覆盖，请勿手工编辑。

- 容器入口：watchdog.sh（健康页占 7860、拉起并监管 npc、按间隔上报心跳）
- 凭据：创空间「设置 → 环境变量」里的 NPS_ADDR / NPS_VKEY / SERVER_URL /
  STUDIO_ID / STUDIO_SECRET（平台写入）
- 状态：在 Ai Lubricant 管理端「NPS 创空间」页查看，不在本页判断
"""


def default_npc_url() -> str:
    return os.getenv("NPS_STUDIO_NPC_URL", _DEFAULT_NPC_URL).strip() or _DEFAULT_NPC_URL


def render_dockerfile(npc_url: str) -> str:
    return _DOCKERFILE.replace("@@NPC_URL@@", npc_url)


def render_watchdog_sh() -> str:
    return _WATCHDOG_SH


def render_health_html() -> str:
    return _HEALTH_HTML


def render_readme(service_name: str, role: str, studio_name: str) -> str:
    return _README + f"\n- 服务：{service_name}\n- 角色：{role}\n- 创空间：{studio_name}\n"


def build_artifacts(*, service_name: str, role: str, studio_name: str, npc_url: str = "") -> dict[str, str]:
    """渲染要推给创空间仓库的全部文件（相对路径 → 内容）。不含任何密钥。"""
    return {
        "Dockerfile": render_dockerfile(npc_url or default_npc_url()),
        "watchdog.sh": render_watchdog_sh(),
        "www/index.html": render_health_html(),
        "README.md": render_readme(service_name, role, studio_name),
    }
