> **2026-11-25 更新**：内嵌判定改为每服务一对开关（`*_ENABLED` 本机子进程 /
> `*_REMOTE` 在别处），留空 = 内嵌 main（默认，单体）。见 server/service_flags.py。
> 本文中提到的旧 `*_EMBEDDED` / `EMBED_SERVICES` 等变量已移除，下列内容仅作拆分
> 过程的历史记录，实际判定以 service_flags 为准。

# HANDOFF —— 设备/节点对账域独立进程（services/device_sync）

> 模式：入口即角色，main 通过 env 变量让位。照仓库先例：
> `tunnel_server/__main__.py`（`python -m tunnel_server`）与
> `agent_service_v2/workflow_worker.py`（`WORKFLOW_WORKER_EMBEDDED=false`）。
>
> 已完成：`services/device_sync/{__init__.py, loops.py, __main__.py}`。
> 独立进程入口：`python -m services.device_sync`（不服务 HTTP，只跑循环，信号优雅关闭）。
>
> **本文件仅描述 main.py 需要改的点，尚未改动 main.py。**

## 一、建议 env 名

- `DEVICE_SYNC_EMBEDDED`，默认 `true`（= 主进程内嵌该域全部循环，现状不变）。
- 设为 `false` 时主进程跳过启动本域循环，必须另行拉起 `python -m services.device_sync`。

## 二、main.py 需要改的 10 处（精确行号 + 原文 → 替换文本）

### 第 0 步：在 lifespan 顶部定义开关（插入到 172 行 `logger.debug(f"Starting lifespan")` 之后）

原文（172 行）：
```python
    logger.debug(f"Starting lifespan")
```

替换为：
```python
    logger.debug(f"Starting lifespan")

    # 设备/节点对账域拆进程：DEVICE_SYNC_EMBEDDED=false 时主进程让位，
    # 由 ``python -m services.device_sync``（services/device_sync/__main__.py）接管
    # 下方 B1~B10 段的启动（见 services/device_sync/HANDOFF.md）。
    _device_sync_embedded = (
        (os.environ.get("DEVICE_SYNC_EMBEDDED") or "true").strip().lower()
        in ("1", "true", "yes")
    )
```

### B1 行 341-347：环境会话后台同步 worker

原文：
```python
    # 环境会话后台同步 worker：固定间隔把每个环境的会话副本（元信息 + 活跃会话内容）
    # 对账到节点。间隔 = settings.env_session_sync_interval（0 = 关闭）；失败只 log。
    try:
        from user_platform import session_sync_worker
        await session_sync_worker.start()
    except Exception:
        logger.exception("[env-sync] session sync worker start failed; env session copies stay manual")
```

替换为：
```python
    # 环境会话后台同步 worker：固定间隔把每个环境的会话副本（元信息 + 活跃会话内容）
    # 对账到节点。间隔 = settings.env_session_sync_interval（0 = 关闭）；失败只 log。
    if _device_sync_embedded:
        try:
            from user_platform import session_sync_worker
            await session_sync_worker.start()
        except Exception:
            logger.exception("[env-sync] session sync worker start failed; env session copies stay manual")
```

### B2 行 349-356：环境代码目录准备恢复

原文：
```python
    # 环境「代码目录」准备恢复：进程重启会丢掉在途的 clone task，这里把 provisioning
    # 的环境重跑一遍（节点 clone 幂等，目录已在就秒回）。同时也是存量 worktree/fresh
    # 环境的首次验证入口（迁移把它们标成 provisioning）。
    try:
        from user_platform import environment_service
        await environment_service.recover_pending_provisions()
    except Exception:
        logger.exception("[env] provision recovery failed; stuck-provisioning environments stay failed")
```

替换为：
```python
    # 环境「代码目录」准备恢复：进程重启会丢掉在途的 clone task，这里把 provisioning
    # 的环境重跑一遍（节点 clone 幂等，目录已在就秒回）。同时也是存量 worktree/fresh
    # 环境的首次验证入口（迁移把它们标成 provisioning）。
    if _device_sync_embedded:
        try:
            from user_platform import environment_service
            await environment_service.recover_pending_provisions()
        except Exception:
            logger.exception("[env] provision recovery failed; stuck-provisioning environments stay failed")
```

### B3 行 505-511：WDA 自动续签扫描器

原文：
```python
    # WDA 自动续签扫描器：每 6h 扫一遍已认领 iOS 设备，到期窗口内自动派发 renew
    # job（护栏：data.ios.last_auto_renew_at 12h 防风暴 + running snapshot 幂等）。
    # compat 关闭时循环内部自查退出。
    from user_platform import ios_auto_renew
    ios_wda_renew_task = asyncio.create_task(
        ios_auto_renew.sync_loop(), name="ios-wda-auto-renew"
    )
```

替换为：
```python
    # WDA 自动续签扫描器：每 6h 扫一遍已认领 iOS 设备，到期窗口内自动派发 renew
    # job（护栏：data.ios.last_auto_renew_at 12h 防风暴 + running snapshot 幂等）。
    # compat 关闭时循环内部自查退出。拆进程后由 services/device_sync 接管。
    ios_wda_renew_task: asyncio.Task | None = None
    if _device_sync_embedded:
        from user_platform import ios_auto_renew
        ios_wda_renew_task = asyncio.create_task(
            ios_auto_renew.sync_loop(), name="ios-wda-auto-renew"
        )
```

（注意 513-518 的「记忆衰减扫描器 memory_decay」**不在本域**，保持原样不动。）

### B4 行 520-526：iOS 设备自动扫描对账

原文：
```python
    # iOS 设备自动扫描对账：每 30s 一轮，把「节点清单」与「服务端资源行」收敛到一致
    # （节点明确报未认领→删陈旧行；拔线→标离线保留；插上→自动在线）。让「插上手机
    # 自动显示在线」不再依赖用户手点扫描。
    from user_platform import ios_device_reconcile
    ios_reconcile_task = asyncio.create_task(
        ios_device_reconcile.sync_loop(), name="ios-device-reconcile"
    )
```

替换为：
```python
    # iOS 设备自动扫描对账：每 30s 一轮，把「节点清单」与「服务端资源行」收敛到一致
    # （节点明确报未认领→删陈旧行；拔线→标离线保留；插上→自动在线）。让「插上手机
    # 自动显示在线」不再依赖用户手点扫描。
    ios_reconcile_task: asyncio.Task | None = None
    if _device_sync_embedded:
        from user_platform import ios_device_reconcile
        ios_reconcile_task = asyncio.create_task(
            ios_device_reconcile.sync_loop(), name="ios-device-reconcile"
        )
```

### B5 行 528-533：Android 设备自动扫描对账

原文：
```python
    # Android 设备自动扫描对账（与 iOS 同构）：每 30s 一轮合并节点 adb 清单，
    # 归一 phase/failed_reason 落库。「发现即装」在节点侧，这里只收敛状态。
    from user_platform import android_device_reconcile
    android_reconcile_task = asyncio.create_task(
        android_device_reconcile.sync_loop(), name="android-device-reconcile"
    )
```

替换为：
```python
    # Android 设备自动扫描对账（与 iOS 同构）：每 30s 一轮合并节点 adb 清单，
    # 归一 phase/failed_reason 落库。「发现即装」在节点侧，这里只收敛状态。
    if _device_sync_embedded:
        from user_platform import android_device_reconcile
        android_reconcile_task = asyncio.create_task(
            android_device_reconcile.sync_loop(), name="android-device-reconcile"
        )
```

（`android_reconcile_task` 在 main.py shutdown 段无引用，故不需 else 置 None。）

### B6 行 535-545：设备自动认领（iOS + Android）

原文：
```python
    # 设备自动认领：节点上插着的 iPhone 被自动扫描并接入（「插上就进来」）。
    # 30s 循环共用 device_claim_core 的认领流程（与手动认领锁互斥）；
    # AI_LUBRICANT_DEVICE_AUTO_CLAIM=0 一键关。Android 同构：节点发现即装
    # （APK + tcpip 自主），这一循环补发兑换码完成归属绑定。
    from user_platform import device_auto_claim as _device_auto_claim
    ios_auto_claim_task = asyncio.create_task(
        _device_auto_claim.ios_sync_loop(), name="ios-auto-claim"
    )
    android_auto_claim_task = asyncio.create_task(
        _device_auto_claim.android_sync_loop(), name="android-auto-claim"
    )
```

替换为：
```python
    # 设备自动认领：节点上插着的 iPhone 被自动扫描并接入（「插上就进来」）。
    # 30s 循环共用 device_claim_core 的认领流程（与手动认领锁互斥）；
    # AI_LUBRICANT_DEVICE_AUTO_CLAIM=0 一键关。Android 同构：节点发现即装
    # （APK + tcpip 自主），这一循环补发兑换码完成归属绑定。
    if _device_sync_embedded:
        from user_platform import device_auto_claim as _device_auto_claim
        ios_auto_claim_task = asyncio.create_task(
            _device_auto_claim.ios_sync_loop(), name="ios-auto-claim"
        )
        android_auto_claim_task = asyncio.create_task(
            _device_auto_claim.android_sync_loop(), name="android-auto-claim"
        )
```

### B7 行 547-552：Bot 无障碍脚本部署对账

原文：
```python
    # Bot 无障碍脚本部署对账（60s 一轮 + 每部署 120s 冷却）：设备在线时按
    # desired 状态部署/拉起/停止 App 侧脚本；与节点自愈守护同口径。
    from user_platform import bot_script_service as _bot_script_service
    bot_script_reconcile_task = asyncio.create_task(
        _bot_script_service.reconcile_loop(), name="bot-script-reconcile"
    )
```

替换为：
```python
    # Bot 无障碍脚本部署对账（60s 一轮 + 每部署 120s 冷却）：设备在线时按
    # desired 状态部署/拉起/停止 App 侧脚本；与节点自愈守护同口径。
    if _device_sync_embedded:
        from user_platform import bot_script_service as _bot_script_service
        bot_script_reconcile_task = asyncio.create_task(
            _bot_script_service.reconcile_loop(), name="bot-script-reconcile"
        )
```

### B8 行 870-897：节点归属对账（node-binding-reconciler）

原文：
```python
    # Keep local group grants aligned with the authoritative node control ledger.
    # Immediate mutation paths clean bindings too; this catches external deletes,
    # interrupted requests, and historical orphan rows.
    node_binding_reconciler: asyncio.Task | None = None

    async def _reconcile_group_node_bindings() -> None:
        interval = max(60, int(os.environ.get("NODE_BINDING_RECONCILE_INTERVAL", "300")))
        first = True
        while True:
            try:
                # 启动即清一轮历史孤儿（删除路径漏清归属行时期留下的），之后按间隔巡检。
                if not first:
                    await asyncio.sleep(interval)
                first = False
                from user_platform.node_client import get_local_node_client
                from user_platform.nodes_service import nodes_service

                if not get_local_node_client().enabled:
                    continue
                await nodes_service.reconcile_bindings()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                logger.warning("[node-binding-reconciler] cycle failed: {}", exc)

    node_binding_reconciler = asyncio.create_task(
        _reconcile_group_node_bindings(), name="node-binding-reconciler"
    )
```

替换为：
```python
    # Keep local group grants aligned with the authoritative node control ledger.
    # Immediate mutation paths clean bindings too; this catches external deletes,
    # interrupted requests, and historical orphan rows.
    node_binding_reconciler: asyncio.Task | None = None

    if _device_sync_embedded:
        async def _reconcile_group_node_bindings() -> None:
            interval = max(60, int(os.environ.get("NODE_BINDING_RECONCILE_INTERVAL", "300")))
            first = True
            while True:
                try:
                    # 启动即清一轮历史孤儿（删除路径漏清归属行时期留下的），之后按间隔巡检。
                    if not first:
                        await asyncio.sleep(interval)
                    first = False
                    from user_platform.node_client import get_local_node_client
                    from user_platform.nodes_service import nodes_service

                    if not get_local_node_client().enabled:
                        continue
                    await nodes_service.reconcile_bindings()
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    logger.warning("[node-binding-reconciler] cycle failed: {}", exc)

        node_binding_reconciler = asyncio.create_task(
            _reconcile_group_node_bindings(), name="node-binding-reconciler"
        )
```

（`node_binding_reconciler` 声明在 if 之外，`DEVICE_SYNC_EMBEDDED=false` 时保持 None，
shutdown 段 1180 行的 `if node_binding_reconciler:` 依旧安全。）

### B9 行 991-1001：创空间节点保活（studio-keepalive）

原文：
```python
    # 创空间节点保活：免费档创空间闲置会休眠（官方文档「若实例一段时间未使用后，
    # 将进入休眠」），节点随之掉线。循环只对**离线**的创空间节点打一次公开地址
    # 探针把它叫醒——在线节点不打，否则等于抵消平台省资源的设计。
    # 无创空间部署时该循环空转（每轮一次 DB 查询），代价可忽略。
    studio_keepalive_task: asyncio.Task | None = None
    try:
        from user_platform.studio_deploy import keepalive_loop

        studio_keepalive_task = asyncio.create_task(keepalive_loop(), name="studio-keepalive")
    except Exception:
        logger.exception("[studio] keepalive loop startup failed; main service continues")
```

替换为：
```python
    # 创空间节点保活：免费档创空间闲置会休眠（官方文档「若实例一段时间未使用后，
    # 将进入休眠」），节点随之掉线。循环只对**离线**的创空间节点打一次公开地址
    # 探针把它叫醒——在线节点不打，否则等于抵消平台省资源的设计。
    # 无创空间部署时该循环空转（每轮一次 DB 查询），代价可忽略。
    studio_keepalive_task: asyncio.Task | None = None
    if _device_sync_embedded:
        try:
            from user_platform.studio_deploy import keepalive_loop

            studio_keepalive_task = asyncio.create_task(keepalive_loop(), name="studio-keepalive")
        except Exception:
            logger.exception("[studio] keepalive loop startup failed; main service continues")
```

### B10 行 1003-1021：节点载体（carrier-seed / carrier-studio-sync / carrier-keepalive）

原文：
```python
    # 节点载体（创空间 / AutoClaw 沙箱 / 自定义载体）：
    # ① 灌出厂 spec —— DB 缺行才灌（运营改过的不覆盖）；坏出厂文件跳过并告警。
    # ② 共享保活循环 —— 只对 keepalive_policy=timed 的绑定按各自 interval 唤醒。
    # Phase 3 之后创空间节点也在这里管（modelscope_studio spec 的 keepalive 与旧
    # 循环共用同一份 keepalive_one，行为不变）；旧 studio 循环只兜底**没有绑定**的
    # 创空间行（互斥见 _keepalive_tick），全部补挂绑定后它自然空转。
    try:
        from user_platform.carrier_service import keepalive_loop as carrier_keepalive_loop
        from user_platform.carrier_service import seed_builtin_specs, sync_studio_bindings

        asyncio.create_task(seed_builtin_specs(), name="carrier-seed")
        # Phase 3 迁移：给已有创空间补挂载体绑定（缺行才补，孤儿不补）
        asyncio.create_task(sync_studio_bindings(), name="carrier-studio-sync")
        carrier_keepalive_task: asyncio.Task | None = asyncio.create_task(
            carrier_keepalive_loop(), name="carrier-keepalive"
        )
    except Exception:
        carrier_keepalive_task = None
        logger.exception("[carrier] keepalive loop startup failed; main service continues")
```

替换为：
```python
    # 节点载体（创空间 / AutoClaw 沙箱 / 自定义载体）：
    # ① 灌出厂 spec —— DB 缺行才灌（运营改过的不覆盖）；坏出厂文件跳过并告警。
    # ② 共享保活循环 —— 只对 keepalive_policy=timed 的绑定按各自 interval 唤醒。
    # Phase 3 之后创空间节点也在这里管（modelscope_studio spec 的 keepalive 与旧
    # 循环共用同一份 keepalive_one，行为不变）；旧 studio 循环只兜底**没有绑定**的
    # 创空间行（互斥见 _keepalive_tick），全部补挂绑定后它自然空转。
    carrier_keepalive_task: asyncio.Task | None = None
    if _device_sync_embedded:
        try:
            from user_platform.carrier_service import keepalive_loop as carrier_keepalive_loop
            from user_platform.carrier_service import seed_builtin_specs, sync_studio_bindings

            asyncio.create_task(seed_builtin_specs(), name="carrier-seed")
            # Phase 3 迁移：给已有创空间补挂载体绑定（缺行才补，孤儿不补）
            asyncio.create_task(sync_studio_bindings(), name="carrier-studio-sync")
            carrier_keepalive_task = asyncio.create_task(
                carrier_keepalive_loop(), name="carrier-keepalive"
            )
        except Exception:
            carrier_keepalive_task = None
            logger.exception("[carrier] keepalive loop startup failed; main service continues")
```

（把 `carrier_keepalive_task: ... = None` 提到 if 之外，shutdown 1066 行引用不再有
NameError 风险；原代码在 except 里置 None 的分支也一并保留。）

## 三、shutdown 段是否需要改？

- `session_sync_worker.stop()`（1252-1253 行）：`stop()` 对「从未 start 过」是 no-op，
  **无需改动**。
- `ios_wda_renew_task` / `ios_reconcile_task`（1114 / 1120 行）的 cancel：B3/B4 已把变量
  声明为 `None` 提出 if 外，**无需改动**，`if xxx:` 依旧安全。
- `node_binding_reconciler`（1180 行）、`studio_keepalive_task`（1060 行）、
  `carrier_keepalive_task`（1066 行）：变量在嵌入式=false 时都为 None，**无需改动**。

## 四、已验证 / 已确认的依赖结论

1. **不需在独立进程再调 `user_platform.init()`**：`init_shared_services(lightweight=True)`
   （`server/shared_init.py` 末尾）已经 `import user_platform; await user_platform.init()`——
   这一步建好 Tortoise 连接与全部 `mc_*` 表（TaskEnvironment / BotScriptDeployment / Bot /
   StudioDeployment / NodeCarrierSpec / NodeCarrierBinding / NodeOwner …）。本域循环全部
   依赖这些表。`loops.startup_init` 的 docstring 已注明这一点。
2. **节点控制面不在本进程内**：独立进程不 mount node_server 控制面。`get_local_node_client()`
   走**远程 HTTP 回退**（`AGENT_COMPOSE_BASE_URL` 默认 `http://127.0.0.1:{SERVER_PORT=8001}`
   + `NODE_CONTROL_TOKEN`，二者都已写入仓库根 `.env`）。因此独立进程能否对账到节点，
   取决于**主服务进程在跑且挂了 unary 路由**（`build_unary_router`，token-gated）。控制面
   不可达时各循环按设计降级为 log（不损数据）。
3. **通知域不搬**：设备侧只通过 `notify_core.emit_notification` 往 `mc_notify_outbox` 写行
   （走 Tortoise 连接，独立进程可用）；投递仍由主进程的 `notify_core` worker 完成。
   故 `DEVICE_SYNC_EMBEDDED=false` 时主进程**必须保留 notify_core**（它不在本域，不会让位）。
4. **已知降级点**：`carrier-keepalive` 对 **AutoClaw 沙箱**载体离线时会调
   `cls.bootstrap(ctx)`，其 `_install` 依赖 `ModelClientPool.get_provider_pool("autoclaw")`。
   独立 device_sync 进程**不加载渠道/ModelClientPool**（那是请求面/LLM 域的启动序列），
   因此 AutoClaw 沙箱的自动重装在该进程会失败（仅告警，modelscope_studio 保活不受影响）。
   若需要 AutoClaw 自动重装跟本域走，需额外在本进程补 ModelClientPool 初始化（超出本域）。

## 五、不确定点

1. **`DEVICE_SYNC_EMBEDDED=false` 时主进程是否还要保留旧的「editor-session-reaper /
   node-server 控制面 / 局域网发现」**？这些不在本域（未搬），保持原样即可；本文件未动它们。
2. **AutoClaw 载体自动重装**（见第四节第 4 点）是否需要在 device_sync 进程补
   ModelClientPool 初始化，需产品/运维决定（影响拆分的「纯净度」）。
3. `carrier-seed` / `carrier-studio-sync` 是一次性任务：main.py 原实现 create_task 未持句柄
   （asyncio 只留弱引用，理论上可被 GC 中断）；独立进程版已改为持有强引用（见
   `loops.start_loops`），**是否回填 main.py 同样持句柄**是可选的后续加固。