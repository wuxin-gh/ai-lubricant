"""NPS 三段账本：NPS 服务端池 / 创空间资源 / npc 隧道。

为什么分三段，而不是一条「服务」混在一起
----------------------------------------
配置要能复用：一台 NPS 服务端下会有多条隧道（不同 vkey）；一个创空间账号下会有
多个创空间。把「接入配置」「宿主资源」「链路」拆开，页面才是三个列表 + 建隧道时
去选，而不是每建一条链路就重填一遍地址和令牌。

* **NpsServer（mc_nps_servers）** —— 可复用的 NPS 接入配置：服务端地址 + 端口 +
  客户端 vkey（可带一组备用 + 面板 auth_key）。
* **NpsStudio（mc_nps_studios）** —— 可复用的 ModelScope 创空间资源：账号令牌 +
  创空间名（随机生成后固定）+ 容器内 watchdog 的心跳配置与运行状态。
* **NpsTunnel（mc_nps_tunnels）** —— 一条链路：选一个 NPS 服务端 + 一个主创空间，
  可选再选一个备用创空间。主备切换、保活、收敛都在这一层。

为什么隧道独占创空间
--------------------
创空间的环境变量（NPS_ADDR / NPS_VKEY / STUDIO_ID / STUDIO_SECRET）只有一份：
一个创空间只能跑一个 npc，被两条隧道同时使用会互相覆盖。所以建/改隧道时校验
studio_id 与 backup_studio_id 在隧道之间互斥（见 nps_studio_service）。

与既有模块的边界
----------------
* 不做 execution 节点、不走载体（carrier）体系：容器里只有 npc + watchdog。
* 复用 studio_api（ModelScope OpenAPI）与 studio_deploy 的加密/推送骨架。
* 凭据一律封存（*_enc），出站解密、响应掩码——与 StudioDeployment 同口径。
"""
from __future__ import annotations

from tortoise import fields
from tortoise.models import Model


class NpsServer(Model):
    """一份可复用的 NPS 接入配置（服务端池）。

    nps_host / nps_port / vkey_enc 是主服务端；backup_* 是备用服务端。
    备用服务端必须有自己的 vkey（NPS 面板里一个客户端一条 vkey，两条链路才互相独立）。
    """

    id = fields.UUIDField(pk=True)
    user_id = fields.UUIDField()  # 创建它的管理员
    name = fields.CharField(max_length=128)

    nps_host = fields.CharField(max_length=255)
    nps_port = fields.IntField(default=8024)
    vkey_enc = fields.TextField(default="")

    backup_host = fields.CharField(max_length=255, default="")
    backup_port = fields.IntField(default=8024)
    backup_vkey_enc = fields.TextField(default="")

    # NPS 面板（读代理列表 / 客户端在线态）。只有 auth_key 能读，vkey 读不到——
    # 这是 NPS 的设计（面板账号、auth_key、vkey 三套凭据互不相通）。
    panel_url = fields.CharField(max_length=255, default="")
    auth_key_enc = fields.TextField(default="")

    enabled = fields.BooleanField(default=True)
    created_at = fields.DatetimeField(auto_now_add=True)
    updated_at = fields.DatetimeField(auto_now=True)

    class Meta:
        table = "mc_nps_servers"
        indexes = (("user_id",), ("enabled",))


class NpsStudio(Model):
    """一个 ModelScope 创空间资源（可被一条隧道独占使用）。

    studio_name 随机生成后固定（重部署沿用同名）；仓库地址由平台拼：
    https://www.modelscope.cn/studios/<owner>/<studio_name>.git
    """

    id = fields.UUIDField(pk=True)
    user_id = fields.UUIDField()
    name = fields.CharField(max_length=128)

    studio_name = fields.CharField(max_length=128, default="")
    studio_repo = fields.CharField(max_length=512, default="")

    # 创空间账号：ModelScope 访问令牌（封存）+ 令牌推导出的 owner（缓存，省 whoami）。
    account_token_enc = fields.TextField(default="")
    account_owner = fields.CharField(max_length=128, default="")

    # 容器内 watchdog 心跳配置（打平台，不依赖 NPS 面板）。
    server_url = fields.CharField(max_length=512, default="")
    heartbeat_interval_seconds = fields.IntField(default=30)
    secret_enc = fields.TextField(default="")
    last_heartbeat_at = fields.DatetimeField(null=True)

    # pending | pushing | deploying | ready | prepared | failed
    deploy_status = fields.CharField(max_length=32, default="pending")
    # ModelScope runtime.status 原样记录（Running/Sleeping/Stopped/...）。
    runtime_status = fields.CharField(max_length=32, default="")
    # NPS 面板里该 vkey 是否 IsConnect；None = 没配面板或没读到（不要把「进程活着」
    # 当「已连上」）。
    npc_online = fields.BooleanField(null=True)
    last_probe_at = fields.DatetimeField(null=True)
    last_deploy_at = fields.DatetimeField(null=True)
    progress = fields.JSONField(default=list)
    error = fields.TextField(default="")

    created_at = fields.DatetimeField(auto_now_add=True)
    updated_at = fields.DatetimeField(auto_now=True)

    class Meta:
        table = "mc_nps_studios"
        indexes = (("user_id",), ("deploy_status",))


class NpsTunnel(Model):
    """一条链路：NPS 服务端 + 主创空间（+ 可选备用创空间）。"""

    id = fields.UUIDField(pk=True)
    user_id = fields.UUIDField()
    name = fields.CharField(max_length=128)

    server_id = fields.UUIDField()
    studio_id = fields.UUIDField()
    backup_studio_id = fields.UUIDField(null=True)

    enabled = fields.BooleanField(default=True)
    # 主创空间恢复后是否切回（关掉 = 切到备用后就地不动）。
    prefer_primary = fields.BooleanField(default=True)
    # 当前活跃创空间：primary（用 studio_id）| backup（用 backup_studio_id）。
    active_role = fields.CharField(max_length=16, default="primary")
    last_switch_at = fields.DatetimeField(null=True)

    created_at = fields.DatetimeField(auto_now_add=True)
    updated_at = fields.DatetimeField(auto_now=True)

    class Meta:
        table = "mc_nps_tunnels"
        indexes = (("user_id",), ("server_id",), ("studio_id",), ("enabled",))
