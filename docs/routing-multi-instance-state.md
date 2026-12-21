# 选路在多实例部署下的状态模型（为什么「有账号却报无可用」且重部署无效）

> 背景：真实模型请求报「没有账号可选」，账号其实存在；重新部署无效。
> 本文只讲多实例下**状态放在哪、谁负责对齐、哪些状态重部署清不掉**，并给出定位接口。
> 2026-12-08。

## 1. 部署拓扑（docker-compose.product.yml）

| 服务 | 副本 | 角色 |
|---|---|---|
| main | 1 | 控制面 + 内嵌若干域；内嵌 scheduler 时跑 5 个循环 |
| llm-gateway | 1 容器 / 3 worker | 只服务 /v1 请求；online_auth_init=False、start_loops=False（请求面） |
| llm-scheduler | 1 | 5 个模型管理循环（refresh / clean / check / scheduled_test / hourly）唯一宿主 |
| mcp-runtime / market / device / workflow / tunnel | 各 1 | 其它域 |

关键：**gateway 的 3 个 worker 各自持有一份进程内状态**，彼此不共享内存；共享的只有 Postgres 和 Redis。

## 2. 状态分三类

| 类别 | 存在哪 | 谁对齐 |
|---|---|---|
| 配置/目录（渠道、账号、模型行、模型组/方案、Key） | Postgres + 各进程内存快照 | pub/sub 事件 + 60s 对账（runtime_handlers.register_all） |
| 冻结/条件态/TPM 冷却 | Redis（键）+ 各进程内存镜像 | 事件 + restore_runtime_state()（60s，节流） |
| 预占账本（RPM/TPM/并发/额度） | Redis（唯一权威，热路径直接读） | 进程心跳 + 孤儿预占回收 |
| 评分/亲和/会话 pin/最近命中 | **仅进程内** | 无（不跨副本） |

## 3. 为什么「重部署无效」：四类持久状态

重部署只会清掉**进程内**状态。以下四类清不掉：

1. **Postgres 的模型行被删/被停用**。refresh_models 的删除口径是「上游本轮没返回 → 本轮直接删库」
   （rate_limiter.py:4852-4872、4913-4923），唯一守卫是渠道自己报的 _last_fetch_models_error；
   **没有比例保护、没有连续两轮确认**。某次拉取返回不完整列表（账号轮询可见集合不同、上游抖动但没抛错），
   行就被删。删的是 DB，重启无用；模型再回来时靠进程内墓碑（_model_sync_deleted_extra，内存）恢复，
   **重启后墓碑也没了**。
2. **Redis 里的永久冻结键**（limit:cooldown:{provider}:{username} TTL=-1）。
   restore_runtime_state() 的口径是**只加不清**（runtime_handlers.py:607-631），
   所以这个键会让每个副本、每次重启都重新冻结同一账号。
3. **渠道/账号在 DB 里的 disabled**：switch=false / enabled=false 是配置，不是运行态。
4. **模型组 / 真实模型方案 / Key 的渠道模型黑白名单**：都在 DB。

## 4. 多实例特有的四个坑

1. **全局循环必须单例**：refresh_models_loop / scheduled_test_loop 只在 scheduler 起。
   若某处也内嵌跑（LLM_SCHEDULER_ENABLED 配置不当），两个进程同时刷模型 → 第 3.1 条删除风险翻倍。
2. **请求面只读快照**：gateway 副本不主动拉上游、不 recheck_auth（_request_plane=True），
   账号状态 auth_ok=None → CHECKING（放行）。因此副本上看到账号"健康"不代表可发送。
3. **代码渠道加载失败会静默少一个渠道**：bootstrap_providers 里 spec 加载失败只 logger.error 后 continue
   （providers_boot.py:123-130）。该副本池里没有这个渠道，模型如果只在它上面 → 打到该副本 100% 报无可用，
   另一个副本正常。spec 是单独下发的（PUT /channels/{name} 的 code 字段），下发后只在重启时重新 exec。
   现象就是「一台好一台坏 / 一半请求成功」。
4. **进程内状态不跨副本**：评分、亲和、session_pin 只影响"选谁"，不影响"能不能选"，不会造成 429；
   真正造成 429 的判定都读 Postgres/Redis，所以同一时刻两个副本的结论本应一致——
   不一致只有两种解释：某副本的内存快照/池缺东西（第 3 条），或它读 Redis 失败降级。

## 5. 定位接口（本次新增/修正）

| 接口 | 用途 |
|---|---|
| GET /admin/routing/diagnosis?model=<id> | **跨渠道**：这个模型此刻在哪些渠道有路由、每渠道结论（标签策略/渠道停用/模型行停用/账号状态）与原因 |
| GET /admin/providers/{name}/accounts/availability?model=<id> | 单渠道逐账号判定（原本就有，本次修正口径） |

修正的两个口径错误（会让诊断"说谎"）：

1. **白/黑名单按渠道名比** → 实际运行时是**渠道标签**交集（rate_limiter.py:7094）。
   旧实现拿渠道名去比标签：标签命中时也会被报成「被过滤」。
2. **真实模型的供应商策略根本没读**（kind='real' 行的白/黑名单）——旧实现对真实模型恒用空集合，
   「策略排除」的渠道被报成可用。这正是「诊断说能用、真实选不到」的来源。

另外补了「渠道停用」「模型行停用」「账号被停用」三种独立结论，不再混进 no_model_route。

## 6. 建议的下一步（待拍板）

1. 模型同步删除加保护：单轮删除比例超阈值（或上游列表为空）时**不落库 + 告警 + 通知**，而不是一轮即删。
   这条直接对应「重部署也回不来」。
2. restore_runtime_state 增加「清方向」：Redis 键不存在时对本进程内的永久冻结做对账
   （现在只加不清，某副本错过一次 cleared 事件就永久失忆，直到重启）。
3. 启动自检：任一渠道 spec 加载失败 / 池为空时，除日志外落一条可查询状态（现在只有日志）。
