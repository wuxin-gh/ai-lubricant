"""ModelScope 创空间载体 spec —— 让创空间节点进入统一的载体框架（Phase 3）。

做什么
------
创空间本来就有自己的面板（部署/日志/规格选择，ModelScope 专属 UI），这条 spec
**不是要替代它**，而是把「保活 + 状态 + 下线」搬进统一调度：

* 载体共享保活循环接管创空间节点的探活/唤醒（与 AutoClaw 沙箱同一套循环）；
* 节点详情的载体面板能看到创空间的宿主状态与保活策略；
* 账本仍归 ``StudioDeployment``（仓库/令牌/规格都留在原表），本 spec 只按
  ``ctx.node_id`` 去读它——**不做数据迁移**。

与旧循环的互斥
--------------
旧 ``studio_deploy.keepalive_loop`` 对**没有载体绑定**的创空间行继续兜底（防迁移
遗漏）；有绑定的行由载体循环管。一个节点同时只有一边管，不会双重唤醒（双重
deploy 会叠加构建，烧配额）。

为什么账本不迁
--------------
创空间的凭据/规格/进度在 ``StudioDeployment`` 上已经跑稳了，面板代码全按它写；
迁移等于把一个正在用的功能推倒重来。绑定时只存 ``node_id``，其余照旧读原表。
"""
from __future__ import annotations


class ModelScopeStudioCarrier:
    """ModelScope 创空间载体（execution 节点专用）。"""

    MANIFEST = {
        "name": "modelscope_studio",
        "label": "创空间（ModelScope）",
        "summary": "把节点部署进 ModelScope 创空间容器（git push + 环境变量 + 上线）。",
        "role_supported": ["execution"],
        # 构建可能很久（首次构建 10 分钟级），等拨回的预算给足。
        "register_timeout_seconds": 900,
        "fields": [
            {"key": "access_token", "label": "ModelScope 访问令牌", "type": "password",
             "default": "",
             "help_text": "首次部署必填；重新部署留空 = 沿用账本里已存的令牌。"},
            {"key": "repo_url", "label": "创空间仓库地址", "type": "text",
             "default": "",
             "help_text": "留空 = 用令牌推导并自动创建（首次部署的常态）。"},
            {"key": "studio_name", "label": "创空间名", "type": "text",
             "default": "",
             "help_text": "留空 = 按节点名推导。"},
            {"key": "hardware", "label": "硬件规格", "type": "text",
             "default": "",
             "help_text": "留空 = 沿用账本/平台默认（cpu.basic 之类）。"},
            {"key": "base_image", "label": "基础镜像", "type": "text",
             "default": "",
             "help_text": "留空 = 沿用账本/平台默认。"},
            {"key": "sdk_version", "label": "SDK 版本", "type": "text",
             "default": "",
             "help_text": "留空 = 沿用账本/平台默认。"},
        ],
        # 旧循环的节奏：STUDIO_KEEPALIVE_INTERVAL 默认 300s = 5 分钟
        "default_keepalive": {"policy": "timed", "interval_minutes": 5},
    }

    # ── provision ──────────────────────────────────────────────────────────────
    @staticmethod
    async def provision(ctx) -> None:
        """准备宿主：创空间不需要「创建宿主资源」这一步（deploy 时建空间），这里
        只做**早失败校验**：账本里有行（重部署）或 config 里有令牌（首次）。"""
        from user_platform.models_studio import StudioDeployment

        config = dict(ctx.config or {})
        if str(config.get("access_token") or "").strip():
            return
        # 无令牌 → 必须已有账本行（重部署/保活场景）
        row = await StudioDeployment.get_or_none(node_id=ctx.node_id)
        if row is None:
            raise RuntimeError(
                "首次部署需要 ModelScope 访问令牌（config.access_token）；"
                "没有令牌且没有账本行，无从部署")

    # ── bootstrap ──────────────────────────────────────────────────────────────
    @staticmethod
    async def bootstrap(ctx) -> dict:
        """部署：git push + 写环境变量 + 上线。全部委派给 studio_service.deploy_node。

        成功判据与 AutoClaw 载体一致：由框架等节点拨回（``waiting_node``）判定，
        这里只负责把「推码 + 上线」这套动作做完。
        """
        from user_platform import studio_service

        config = dict(ctx.config or {})
        result = await studio_service.deploy_node(
            node_id=ctx.node_id,
            repo_url=str(config.get("repo_url") or ""),
            studio_name=str(config.get("studio_name") or ""),
            access_token=str(config.get("access_token") or ""),
            arch="amd64",
            hardware=str(config.get("hardware") or ""),
            base_image=str(config.get("base_image") or ""),
            sdk_version=str(config.get("sdk_version") or ""),
        )
        note = str(result.get("note") or result.get("message") or "已推码并上线")
        return {"note": note}

    # ── keepalive ──────────────────────────────────────────────────────────────
    @staticmethod
    async def keepalive(ctx) -> dict:
        """与旧 ``_keepalive_tick`` 完全同一份实现（studio_deploy.keepalive_one）。

        在线只记探针（省配额）；离线探状态：Sleeping/Stopped 唤醒、构建中不动、
        Running 但节点离线只告警不重建（重建盖症状 + 烧构建配额）。

        **孤儿保护**：StudioDeployment 账本行可能比节点台账行存活得久（节点被删
        但创空间仓库还在）。对不在台账的节点继续探活/唤醒纯属烧 ModelScope 配额——
        这里一次 list_nodes 同时判 known/online，与旧 tick 口径一致。
        """
        from user_platform import studio_deploy
        from user_platform.models_studio import StudioDeployment
        from user_platform.node_client.client import get_local_node_client

        row = await StudioDeployment.get_or_none(node_id=ctx.node_id)
        if row is None or not str(row.repo_url or "").strip():
            return {"ok": False, "note": "无创空间部署记录（账本被删或从未部署）"}
        try:
            nodes = await get_local_node_client().list_nodes()
        except Exception:  # noqa: BLE001 - 控制面不可用时无从判在线，保活这轮跳过
            return {"ok": False, "note": "控制面不可用，本轮跳过"}
        info = next((n for n in (nodes or []) if str(n.get("node_id") or "") == ctx.node_id), None)
        if info is None:
            # 孤儿：账本还有创空间，但节点已不在台账——不探活/不唤醒（省配额）
            return {"ok": True, "note": "节点已不在台账（跳过）"}
        online = bool(info.get("online") or info.get("connected"))
        return await studio_deploy.keepalive_one(row, online=online)

    # ── status ─────────────────────────────────────────────────────────────────
    @staticmethod
    async def status(ctx) -> dict:
        """宿主状态：探创空间运行时（Running/Sleeping/…），节点在线态由框架补。"""
        from user_platform import studio_deploy
        from user_platform.models_studio import StudioDeployment

        row = await StudioDeployment.get_or_none(node_id=ctx.node_id)
        if row is None or not str(row.repo_url or "").strip():
            return {"ok": False, "state": "no_deployment", "label": "无创空间部署"}
        token = studio_deploy.open_token(row.access_token_enc)
        if not token:
            return {"ok": False, "state": "no_token", "label": "缺少 ModelScope 令牌"}
        try:
            studio_deploy.parse_studio_ref(row.repo_url)
        except ValueError as exc:
            return {"ok": False, "state": "bad_repo", "label": f"仓库地址无效：{exc}"}
        probe = await studio_deploy.probe_studio_status(repo_url=row.repo_url, token=token)
        if not probe.get("ok"):
            return {"ok": False, "state": "unknown", "label": f"查不到状态：{probe.get('error')}"}
        return {"ok": True, "state": str(probe.get("status") or ""),
                "label": str(probe.get("label") or probe.get("status") or "")}

    # ── teardown ───────────────────────────────────────────────────────────────
    @staticmethod
    async def teardown(ctx) -> dict:
        """解绑：不动创空间仓库与容器（用户资产，可能还要用）。

        与面板「下线并清理」（teardown_studio：停容器+清凭据）是两回事——那条
        走 studio 自己的路由，语义是「清干净」；载体解绑的语义是「平台不再管」。
        """
        return {"ok": True, "note": "已解绑；创空间容器与仓库未做改动"}
