# syntax=docker/dockerfile:1.7

# Docker Hub 基础镜像前缀，供国内部署走加速器（compose 经 build.args 注入，
# 取值来自 MIRROR_MODE=cn 的 DOCKER_REGISTRY_PREFIX）。默认空 = 直连 Docker Hub。
ARG DOCKER_REGISTRY_PREFIX=
FROM ${DOCKER_REGISTRY_PREFIX}python:3.12-slim

WORKDIR /app

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

# 复制依赖文件
COPY requirements.txt .

# 系统依赖：git 是创空间（ModelScope Studio）节点部署链路必需的——那条链路要把
# 生成的 Dockerfile/start.sh 推到用户的创空间仓库，平台没有「上传即部署」的 HTTP
# API，官方推荐的就是 git push。另有一个已有调用点 ``server_upgrade.list_release_tags``
# 会 ``git ls-remote``，此前在容器里因缺 git 而退化（该函数自己写了 FileNotFoundError
# 分支）。
# apt 源默认 deb.debian.org 在国内构建时常因 DNS/网络失败，先换成清华镜像再 update
# （与下方 pip 默认走清华源同一前提：国内网络构建）。
# 注意：新版 BuildKit 把 /etc/hosts 挂为只读，不能再往里写镜像站 IP；
# 这里直接覆写 /etc/apt/sources.list.d/debian.sources（bookworm 起的标准位置）。
RUN printf 'Types: deb\nURIs: https://mirrors.tuna.tsinghua.edu.cn/debian\nSuites: trixie trixie-updates\nComponents: main\nSigned-By: /usr/share/keyrings/debian-archive-keyring.gpg\n\nTypes: deb\nURIs: https://mirrors.tuna.tsinghua.edu.cn/debian-security\nSuites: trixie-security\nComponents: main\nSigned-By: /usr/share/keyrings/debian-archive-keyring.gpg\n' > /etc/apt/sources.list.d/debian.sources \
    && apt-get update \
    && apt-get install -y --no-install-recommends git ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# 安装依赖（默认走清华镜像；海外构建可 --build-arg PIP_INDEX_URL=https://pypi.org/simple）
ARG PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple
RUN --mount=type=cache,target=/root/.cache/pip \
    pip install -r requirements.txt -i "${PIP_INDEX_URL}"

# 复制应用代码
COPY . .

# 前端产物与节点控制面子模块必须在镜像里：user-frontend / node_server 都是 git
# submodule。部署机 `git pull` 不带 --recurse-submodules 时子模块目录是空的：
#   - 缺 user-frontend/dist → 容器起来后网页才报「dist 未构建」
#   - 缺 node_server/store.py → Tortoise 初始化失败（它要加载 node_server.store 模型），
#     被 try/except 吞掉，登录时才报「No TortoiseContext is currently active」
# 这里在**构建期**就拦住并给出明确提示，别等运行时才发现。
RUN test -f user-frontend/dist/index.html || { \
        echo "ERROR: user-frontend/dist/index.html 不存在（子模块未拉）。"; \
        echo "       宿主机执行: git submodule update --init --recursive"; \
        exit 1; } \
    && test -f node_server/store.py || { \
        echo "ERROR: node_server/store.py 不存在（子模块未拉，Tortoise 会初始化失败）。"; \
        echo "       宿主机执行: git submodule update --init --recursive"; \
        exit 1; }

# 版本号烧进镜像：compose 用 TAG 传（--build-arg APP_VERSION=$TAG），
# /api/v1/server/config 的 current_version 与升级卡片的「当前运行版本」都读它。
# 不烧的话恒为 dev——升级完成后无法回答「现在跑的是哪版」。
ARG APP_VERSION=dev
ENV APP_VERSION=${APP_VERSION}

# 暴露端口：8001 数据服务 + 节点控制面（D1 合并单端口） / 8004 Tunnel Runtime
# （同一镜像承载多个入口，由 docker-compose 按服务分配 command）
EXPOSE 8001 8004

# 启动命令
CMD ["python", "main.py"]
