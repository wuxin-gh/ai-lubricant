# Agent Compose 节点统一镜像（管理节点 + 执行节点共用）。
#
# 本镜像由节点安装脚本在宿主机本地 build（不推任何公共仓库）：下载两个 Go 二进制 +
# entrypoint.sh 到本目录，再 `docker build -t <image> .`。build context 里二进制为不带
# 平台后缀的通用名（安装脚本下载 linux-<arch> 构建后重命名而来）。
#
# entrypoint 按 AGENT_COMPOSE_NODE_ROLE 分派执行哪个二进制：
#   management → /usr/local/bin/node-management
#   execution  → /usr/local/bin/node-execution（默认）
# 这样管理容器与其拉起的子执行容器共用同一镜像，宿主机只缓存一份。
#
# docker-cli 让管理节点能在容器内 `docker run` 子执行节点（通过挂载的 docker.sock）。
FROM alpine:3.22

RUN apk add --no-cache \
    ca-certificates \
    docker-cli \
    tini

COPY node-execution /usr/local/bin/node-execution
COPY agent-compose-node-management /usr/local/bin/node-management
COPY entrypoint.sh /usr/local/bin/node-entrypoint

RUN chmod +x \
    /usr/local/bin/node-execution \
    /usr/local/bin/node-management \
    /usr/local/bin/node-entrypoint

ENTRYPOINT ["/sbin/tini", "--", "/usr/local/bin/node-entrypoint"]
