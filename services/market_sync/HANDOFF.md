> **2026-11-25 更新**：内嵌判定改为每服务一对开关（`*_ENABLED` 本机子进程 /
> `*_REMOTE` 在别处），留空 = 内嵌 main（默认，单体）。见 server/service_flags.py。
> 本文中提到的旧 `*_EMBEDDED` / `EMBED_SERVICES` 等变量已移除，下列内容仅作拆分
> 过程的历史记录，实际判定以 service_flags 为准。

# HANDOFF — 市场同步域独立进程拆分

> 本文是给 main.py 侧配合改动的交接单。市场同步域的循环已抽到
> `services/market_sync/loops.py`（`startup_init()` / `start_loops()` / `shutdown()`），
> 入口 `python -m services.market_sync` 见 `services/market_sync/__main__.py`。
>
> **行号快照时间**：本文行号基于当前工作区 `main.py`（1875 行，md5 `d953a798…`）。
> 注意 main.py 正在被并行拆分（llm 域抽取在途），行号可能漂移——**改前务必按原文
> 重新 grep 定位**（每条都给了唯一锚点）。

---

## 1. 建议的 env 变量

- `MARKET_SYNC_EMBEDDED`（默认 `true`）：主进程是否内嵌市场域循环。
  - `true`（默认）：保持现状，主进程内嵌，独立进程不必跑。
  - `false`：主进程跳过市场域循环启动，必须另行拉起 `python -m services.market_sync`。
- 判定方式对齐 `WORKFLOW_WORKER_EMBEDDED` / `LLM_SCHEDULER_EMBEDDED`：

```python
(os.environ.get("MARKET_SYNC_EMBEDDED") or "true").strip().lower() in ("1", "true", "yes")
```

`loops.py` 里已提供同款 `market_sync_embedded()` 函数，主进程可直接复用，避免
两边判定字面漂移。

> 沿用「入口即角色」约束：不需要新增 `SERVICE_ROLE` 之类的角色变量，main 只靠
> 该 env 决定是否跳过这些启动调用；`services/market_sync/__main__.py` 自己就是角色。

---

## 2. main.py 需要删除/替换的位置（精确行号 + 原文）

### 2.1 启动区（市场域循环 + 启动前 await）

**锚点**：`# 渠道目录先加载数据库最后成功快照` … 到 `logger.exception("[upload-jobs] orphan temp sweep failed")`

分四段处理（中间夹着**不属于市场域**的循环，不要删）：

| 行号范围 | 内容 | 处置 |
|---|---|---|
| 460–504 | channel / node / editor / node-auto-download / mobile / device-control（含各自 `load_snapshot` 与 `configure_builtin_loader`） | 删，换成 2.3 的 gated 调用 |
| 505–552 | ios-wda / memory-decay / ios-reconcile / android-reconcile / 双 auto-claim / bot-script | **保留**（设备域，不属于市场域） |
| 554–576 | leaderboard + agency-agents / agency-agents-zh / agentscope / skillhub | 删，换 gated 调用 |
| 578–584 | model-metadata-auto-import | **保留**（已归 LLM 域，`llm/scheduler/loops.py` 负责） |
| 586–604 | consumer-cache + marketplace-bootstrap + marketplace-publisher | 删，换 gated 调用 |
| 606–613 | upload_jobs.sweep_orphan_dirs（一次性） | 见 2.2 & 第 4 节——**建议留在 main** |

**460–504 原文**（逐字）：

```python
    # 渠道目录先加载数据库最后成功快照，再由后台任务预同步 GitHub；添加渠道只读本地目录。
    from user_platform.marketplace import channel_catalog
    from admin import _channel_catalog_builtin_entries
    channel_catalog.configure_builtin_loader(_channel_catalog_builtin_entries)
    await channel_catalog.load_snapshot()
    channel_catalog_task = asyncio.create_task(channel_catalog.sync_loop(), name="channel-catalog-sync")

    # 节点发行版本快照：先加载 DB 里的上次成功快照，再由后台任务预同步 GitHub
    # node-releases/version.json；节点详情据此判断是否需要升级。
    import node_release_catalog
    await node_release_catalog.load_snapshot()
    node_release_task = asyncio.create_task(node_release_catalog.sync_loop(), name="node-release-sync")

    # 编辑器 CLI 最新版本快照：后台定时从 npm dist-tags（与节点安装同源的
    # registry）拉各编辑器的最新版；机器详情页编辑器表据此显示「能否升级」与
    # 最新版本号（节点只上报已装版本，不比远端无从判定升级是否有效）。
    from user_platform import editor_release_catalog
    await editor_release_catalog.load_snapshot()
    editor_release_task = asyncio.create_task(
        editor_release_catalog.sync_loop(), name="editor-release-sync"
    )

    # 节点发行包自动落地：catalog 发现新版本后，用「资源管理 → 市场拉取代理」把全部
    # 平台二进制 + runtime 下到本地缓存 nodes/dist/<version>/，一键安装/升级都从本机
    # 下载（节点不再直连 GitHub）。失败按退避间隔重试、绝不忙循环；下载中只有出现
    # 更新的版本才切换目标；成功后清理「最新 + 在用」之外的旧版本目录。
    import node_release_sync
    node_release_download_task = asyncio.create_task(
        node_release_sync.sync_loop(), name="node-release-auto-download"
    )

    # 移动端（控制 App）发行版本快照：与节点同构，先加载 DB 上次快照，再后台预同步
    # GitHub mobile-releases/version.json；App「检查更新」据此判断是否需要升级。
    import mobile_release_catalog
    await mobile_release_catalog.load_snapshot()
    mobile_release_task = asyncio.create_task(mobile_release_catalog.sync_loop(), name="mobile-release-sync")

    # 设备控制 App（被控端）发行版本快照：与移动端同构，先加载 DB 上次快照，再后台
    # 预同步 GitHub device-control-releases/version.json；「添加设备」弹框据此拿下载直链。
    import device_control_release_catalog
    await device_control_release_catalog.load_snapshot()
    device_control_release_task = asyncio.create_task(
        device_control_release_catalog.sync_loop(), name="device-control-release-sync"
    )
```

**554–576 原文**（逐字）：

```python
    # 外部榜单候选池：默认关闭的 opt-in 同步。循环内部先查开关，未配置市场管理或
    # 未打开 leaderboard_sync_enabled 的部署只是空转复查配置，不抓取、不写库。
    from user_platform.marketplace import leaderboard_sync
    leaderboard_sync_task = asyncio.create_task(
        leaderboard_sync.sync_loop(), name="leaderboard-sync"
    )

    # 内容源定时同步（agency-agents / agency-agents-zh / agentscope / skillhub）：与
    # leaderboard 同款 asyncio 后台循环。各源的 enabled/interval_hours 在市场管理配置里；
    # 默认全关，未打开时空转每小时复查，不抓取。已在跑时由模块级 _progress.running 挡重入。
    from user_platform.marketplace import agency_agents_convert, agentscope_convert, skillhub_convert
    agency_agents_sync_task = asyncio.create_task(
        agency_agents_convert.sync_loop(), name="agency-agents-sync"
    )
    agency_agents_zh_sync_task = asyncio.create_task(
        agency_agents_convert.sync_loop(repo="jnMetaCode/agency-agents-zh"), name="agency-agents-zh-sync"
    )
    agentscope_sync_task = asyncio.create_task(
        agentscope_convert.sync_loop(), name="agentscope-sync"
    )
    skillhub_sync_task = asyncio.create_task(
        skillhub_convert.sync_loop(), name="skillhub-sync"
    )
```

**586–604 原文**（逐字）：

```python
    # 消费侧市场读缓存：索引与根 marker 后台预热，单条 manifest read-through；
    # 管理端写路径立即失效。首轮即预热，启动不阻塞（冷启动首请求与现拉行为一致）。
    from user_platform.marketplace import consumer_cache
    consumer_cache_task = asyncio.create_task(
        consumer_cache.sync_loop(), name="marketplace-consumer-cache-sync"
    )

    # 市场发布 outbox worker + 一次性 bootstrap：PG（marketplace_items）是编辑真相源，
    # 后台 publisher 把当前 store 状态异步镜像到 GitHub（外部消费者读仓库 raw）。
    # 只读部署（未配 token）两个任务内部自判退出。bootstrap 先于 publisher 数据依赖，
    # 但二者都是幂等异步任务，无需严格先后——读路径在 store 空时回落旧 GitHub 读取。
    from user_platform.marketplace import bootstrap as marketplace_bootstrap
    from user_platform.marketplace import publisher as marketplace_publisher
    marketplace_bootstrap_task = asyncio.create_task(
        marketplace_bootstrap.bootstrap_once(), name="marketplace-bootstrap"
    )
    marketplace_publisher_task = asyncio.create_task(
        marketplace_publisher.worker_loop(), name="marketplace-publisher"
    )
```

### 2.2 一次性 sweep（606–613，见第 4 节建议）

```python
    # 回收上次进程崩溃/重启遗留的上传暂存目录：第①阶段收文件写盘半截就崩，
    # cleanup_job 没被调用，2GB 的半截文件留在 temp 里把磁盘吃满。内存 _jobs
    # 重启即空，孤儿目录只能靠启动时扫一遍暂存根目录回收（运行时再由 _maybe_sweep 兜底）。
    try:
        from user_platform.marketplace import upload_jobs
        upload_jobs.sweep_orphan_dirs()
    except Exception:
        logger.exception("[upload-jobs] orphan temp sweep failed")
```

### 2.3 替换成什么（启动区，三处统一替换为一次 gated 调用）

把 460–504、554–576、586–604 三处删掉，在 460 原位置放：

```python
    # ── 市场同步域：默认内嵌；MARKET_SYNC_EMBEDDED=false 时让位给独立进程 ──
    # 循环实现抽到 services/market_sync/loops.py（与本处逐行对齐）。默认 true 保持
    # 现状；设为 false 则主进程只做渠道/发行快照之外的启动，市场同步由
    # `python -m services.market_sync` 单独拉起，否则这些后台面停摆。
    from services.market_sync import loops as _market_sync_loops

    _market_sync_tasks: dict[str, asyncio.Task] = {}
    if _market_sync_loops.market_sync_embedded():
        await _market_sync_loops.startup_init()
        _market_sync_tasks = await _market_sync_loops.start_loops()
    else:
        logger.info("市场同步域已外置（MARKET_SYNC_EMBEDDED=false）——"
                    "请确保 `python -m services.market_sync` 在跑")
```

（`_market_sync_tasks` 需要在 `try:` 之前的 lifespan 顶部就近声明，和
`_WORKFLOW_WORKER` 那种「shutdown 引用」同款预处理；若 main 结构不允许，
也可只在 finally 里 `if "_market_sync_tasks" in locals()` 兜底。）

### 2.4 关闭区（取消任务）要删除的块

**锚点**：`if channel_catalog_task:` … `if marketplace_bootstrap_task:` 之间的 5 + 5 + 3 组。

| 行号范围 | 变量 | 处置 |
|---|---|---|
| 1084–1113 | channel_catalog / node_release / editor_release / node_release_download / mobile_release | 删 |
| 1114–1125 | ios_wda_renew / ios_reconcile | **保留**（设备域） |
| 1126–1149 | leaderboard / agency_agents / agency_agents_zh / agentscope | 删 |
| 1150–1155 | model_metadata_auto_import | **保留**（LLM 域） |
| 1156–1173 | consumer_cache / marketplace_publisher / marketplace_bootstrap | 删 |

删掉的 13 组换成（放在原 1084 位置）：

```python
    for _ms_name, _ms_task in reversed(list(_market_sync_tasks.items())):
        if not _ms_task.done():
            _ms_task.cancel()
        try:
            await _ms_task
        except asyncio.CancelledError:
            pass
        except Exception:
            logger.exception("[shutdown] 市场同步循环 %s 退出异常", _ms_name)
```

> **顺带修掉一个存量遗漏**：原 main.py 里 `device_control_release_task` 与
> `skillhub_sync_task` **只在创建处出现、从未 cancel**（进程退出靠 asyncio 回收）。
> 换成字典式取消后这两个一并纳入 graceful shutdown。

---

## 3. 已完成 / 未在 main 里动的部分

- `services/market_sync/loops.py` 已把上述 14 个循环 + 一次性 load_snapshot /
  configure_builtin_loader / 代理路由预热 / orphan sweep 按原顺序拷贝（不 import main）。
- `services/market_sync/__main__.py` 已按
  `init_shared_services(lightweight=True) → startup_init → start_loops → 常驻 → shutdown`
  落地（参考 tunnel_server / workflow_worker / llm.scheduler 先例）。
- `admin.py` **未改**：`_channel_catalog_builtin_entries` 经 `import admin` 取用
  （本机实测 ~2.4s、无 DB/网络副作用）；import 失败则跳过 loader 配置（
  channel_catalog 里 loader 为 None 时系统内建条目为空，目录不残废）。

---

## 4. 无法确定、需要 main 侧配合/决策的点

1. **orphan sweep 归属（重要）**：`upload_jobs._jobs`/`_tasks` 是**进程内存态**，
   `sweep_orphan_dirs()` 会把「不在本进程 _jobs 里」的 `ai-lubricant-upload-*` 目录
   当孤儿删掉。上传 HTTP 面（`user_platform.marketplace.routes` 的 upload 接口）留在
   **主进程**，所以：
   - 建议 **606–613 留在 main 不动**（它属于上传面进程），不要删；
   - 独立 market_sync 进程若启动时刚好撞上主进程在途的 2GB 上传，会把那个目录删掉。
     `loops.startup_init()` 里保留了一份 sweep（为符合「把一次性 sweep 也搬到域内」），
     但**生产拆分时建议让独立进程跳过 sweep**（或接受「独立进程只在主进程无在途上传
     时启动」这一风险窗口）。是否给 startup_init 加 `sweep_orphans` 开关由 main 侧定。

2. **editor-release 快照跨进程一致性（缺口）**：`editor_release_catalog` 的写路径
   **不发 runtime_sync 事件**，消费侧 `editor_upgrade_status_for()` 读的是进程内存
   `_snapshot`。独立进程刷新后只落 PG，主进程内存不会跟进——编辑器「能否升级/最新
   版本」会停在主进程启动时的旧值，直到主进程重启。node/mobile/device-control/
   channel-catalog 都有 `EVENT_*` + `runtime_handlers._on_*_event`（reload_from_db）
   兜底，唯独 editor 没有。**需要 main 侧给 editor_release_catalog 补一条
   runtime_sync 事件与 handler**（或让消费侧改走 DB）。

3. **代理配置热更新（已解决）**：`node-release-auto-download` 依赖 `ProxyManager` 进程内存
   路由表（代理池 + `MARKETPLACE_PROXY_URL` 合成配置）。`startup_init()` 现调公共
   `proxy_runtime.start()`：启动灌一次 + 订阅 `runtime_sync.EVENT_PROXY` + 注册 60s 对账，
   与 main / gateway / MCP 同一份实现，改代理不再需要重启本进程。

4. **双跑风险**：`MARKET_SYNC_EMBEDDED` 保持 true 时若又起了独立进程，两进程会同时
   sync 同一 GitHub。publisher 用 `FOR UPDATE SKIP LOCKED` + advisory lock，多实例安全；
   bootstrap 幂等；但 orphan sweep 有第 1 点风险，且双跑 ~1s 间隔重复拉 GitHub 是浪费。
   建议部署时二选一（env 开关为主，不靠文档约定）。

5. **lightweight 初始化范围**：`__main__` 用 `init_shared_services(lightweight=True)`
   （只建表、跳过主服务回填/规范化/迁移，同 MCP Runtime 口径）。市场域循环只需要
   常规配置 + marketplace 表，足够。若部署要求「独立进程先于 main 全新首启」，市场
   loops 用到的表由 lightweight 建齐；但模型目录规范化/定价回填等主服务迁移仍只在
   main 里跑——独立进程不应承担这些。

6. **main.py 行号漂移**：本文行号来自 2026-11-24 的 main.py 快照；main 正被并行拆分
   （llm 域在途，文件 1863→1875 行波动）。改前对每段用「锚点」重新 grep 定位。