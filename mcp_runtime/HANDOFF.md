> **2026-11-25 更新**：内嵌判定改为每服务一对开关（`*_ENABLED` 本机子进程 /
> `*_REMOTE` 在别处），留空 = 内嵌 main（默认，单体）。见 server/service_flags.py。
> 本文中提到的旧 `*_EMBEDDED` / `EMBED_SERVICES` 等变量已移除，下列内容仅作拆分
> 过程的历史记录，实际判定以 service_flags 为准。

# HANDOFF — MCP Runtime 独立入口（mcp_runtime/__main__.py）

恢复 `python -m mcp_runtime` 独立进程形态（历史上存在过，后合并进主进程；模式照抄
`tunnel_server/__main__.py`）。本文件只描述「落地到 main.py 需要改什么」与已知边界，
`__main__.py` 本身不依赖 main.py 的任何改动即可独立启动。

## 启动方式

```bash
.venv/Scripts/python.exe -m mcp_runtime        # 或 python -m mcp_runtime
# 等价：uvicorn mcp_runtime.__main__:app（app 在模块级导出）
```

| env | 默认 | 说明 |
|---|---|---|
| `MCP_RUNTIME_PORT` | `8005` | 监听端口（历史独立进程用过 8003；现为避开数据服务 8001 与节点控制面取 8005） |
| `MCP_RUNTIME_HOST` | `0.0.0.0` | 监听地址 |
| `MCP_RUNTIME_CORS_ORIGINS` | `*` | 逗号分隔；通配时自动关 credentials |
| `CDP_CHAT_INPROC` | 进程内 `setdefault("0")` | 见下「import main 陷阱」 |
| `MCP_RUNTIME_EMBEDDED`（main 侧建议新增） | `true` | main.py 按它决定是否内嵌 runtime，见下 |

端点：`/mcp/{service}/sse`、`/mcp/{service}/messages`、`/mcp/{service}/session|ws/proxy|ws/device`、
`/mcp/node-hosted/{id}/*`、`/mcp/admin/*`、`/ws/device`（根级别名，旧 app 兼容）、
`/health` + `/mcp/health`。

## 启动初始化清单（lifespan 顺序）

1. `server/shared_init.init_shared_services(lightweight=True)`
   - `PostgresClient.init(lightweight)`：连接池 + 幂等建表（含 mcp_* 表），跳过主服务迁移/回填；
   - `CONFIG_STORE.init()`（Redis 前缀 + PG 主配置缓存）；
   - `rd.JdbcClient.ping()`（Redis）；
   - `_ensure_agent_internal_token()`：保证本进程 env 有 `AGENT_INTERNAL_TOKEN` 并与共享配置收敛（回环调 `/agent/client/*` 用）；
   - `user_platform.init()`：compat 层 Tortoise（身份 token 鉴权里 `Task.filter` / principal 反查依赖它；受 `AI_LUBRICANT_COMPAT_ENABLED` 门控）。
2. `mcp_runtime.startup.restore_active_plugins()`：internal builtin（内存注册）→ configurable builtin（DB 快照）→ custom（active version exec）→ stdio（转发独立执行器，需 `MCP_STDIO_EXECUTOR_URL/TOKEN`，未配则标错跳过）→ sse（远端直连）。

## main.py 需要改的行（落地时）

建议 env：`MCP_RUNTIME_EMBEDDED`，默认 `true`（不设 = 现状合并形态，零行为变化）。
`false` 时跳过以下四处：

1. **main.py:829-833** — `restore_active_plugins()` 调用块：
   ```python
   if os.environ.get("MCP_RUNTIME_EMBEDDED", "1") not in ("0", "false", "no"):
       from mcp_runtime.startup import restore_active_plugins
       await restore_active_plugins()
   ```
   （独立形态下数据进程不持 registry，恢复插件是空转。）
2. **main.py:7777-7782** — `app.include_router(mcp_runtime_sse_router)` 与
   `app.include_router(mcp_runtime_admin_router)`：同一 env 门控。
   模块级 `from mcp_runtime.sse_gateway import …`（7777-7779）可以保留——import 本身不挂路由、无副作用。
3. **main.py:7785-7792** — `/ws/device` 根级别名 websocket（调 `device_ws`）：
   独立形态下 app 里已没有 `/mcp/device-control/ws/device`，别名会 404 静默失败，随 2 一起门控。
4. **main.py:7803-7805** — `/mcp/health`：现在是静态 ok；拆分后它仍会谎报 ok。建议同门控，
   或改为「试拉独立进程 /mcp/health 的反代」（后者超出本次范围，二选一）。

`mcp_runtime/__init__.py` 顶部 docstring（「已合并进主程序…不再保留独立进程入口」）落地时需同步更新——本次按约束未改它。

## import main 陷阱（sse_gateway 不改，靠开关绕过）

`sse_gateway.py:70-83` 的 `_get_asgi_app()` 会 `import main` 拿主 app 做进程内 ASGI
派发（CDP 网页对话代理）。独立进程里这一步会拖起全量主服务依赖（main.py 顶层
import 了渠道/providers/agent_service_v2 等一整套），即使不崩也极慢且语义错。

绕过方式（代码里已有开关，**不需要改 sse_gateway.py**）：
- `sse_gateway.py:1634`：`os.environ.get("CDP_CHAT_INPROC", "1") != "0"` 时才走进程内；
  置 `0` 即回落回环 HTTP。`__main__.py` 已在 import 期 `setdefault("CDP_CHAT_INPROC", "0")`。
- 回环兜底地址是**写死的** `_AGENT_INTERNAL_BASE = "http://127.0.0.1:8001"`（sse_gateway.py:56），
  不读 env。所以**数据服务必须监听 127.0.0.1:8001（SERVER_PORT 默认即满足）**；
  若数据服务换端口/换机，这里必须改代码或在该场景下放弃网页对话代理。

## 已知边界 / 不确定点（拆分前必读）

1. **CDP 网页对话的实时事件流跨进程不通**。`agent_service_v2.conversation_hub` 与
   `agent_service_v2.realtime` 的 watcher 表都是**进程内存**（conversation_hub.py:51-72、
   realtime.py:53-56），无跨进程总线。拆分后：面板 `chat_send` 仍能经回环 HTTP 发起
   （POST /agent/client/messages），但事件帧（chat_event）广播发生在数据服务进程，
   MCP 进程的 `_conversation_pump` 订阅的是自己进程里的空 hub → 面板**永远收不到
   delta/end**。纯 MCP 工具（SSE 客户端、设备 WS、密码/TOTP 帧）不受影响。
   结论：网页对话面板场景请保持合并形态；真要拆，得先给 conversation_hub 加跨进程
   扇出（Redis pub/sub 等），本次未做。
2. **管理端短路径直调进程内 core 函数**。`mcp/api_runtime.py`、`mcp/api_common.py`
   （挂载为 main 的 `mcp_router`）直接调 `mcp_runtime.admin_api.*_core`。拆分后这些
   路由操作的是**数据进程里空掉的 registry**：start/reload 会把插件加载进一个不服务
   任何 SSE 的进程。拆分部署的管理操作应改打独立进程的 `/mcp/admin/*`（Bearer admin
   token 存 Redis，跨进程可用；cookie 会话主路径依赖 main 的中间件，独立进程只有
   Bearer 兜底路径可用）。短期可接受「管理端功能降级」，长期需把短路径改为反代。
3. **配置热下发通知降级**。`mcp_plugin_store` 里的 `resync_builtin_service()` /
   `notify_cdp_agents_changed()`（server/mcp_plugin_store.py:2638、2722）在数据进程内
   变成 no-op（driver 不在那边）——用户改 CDP 客户端/邮箱配置后，需经 runtime 进程的
   `/mcp/admin/services/{id}/reload` 才能即时生效，否则等下次 start。
4. stdio 服务依赖独立执行器（`MCP_STDIO_EXECUTOR_URL/TOKEN`），与合并形态一致，未配则
   `restore_active_plugins` 标 runtime_error，不阻断启动。

## 验证记录

- `py_compile` 两入口通过；`node_server.__main__` import 实测通过。
- `mcp_runtime.__main__` 完整 import 实测通过，app 注册 28 条路由（含
  `/mcp/{service}/sse|messages|session|ws/proxy|ws/device`、`/mcp/admin/*`、
  `/ws/device` 别名、`/health` + `/mcp/health`）。冷启动 import 约 1-4 分钟——
  `registry` 在 import 期就解析全部 builtin 插件适配器（17+ 个，含
  testing_platform/user_platform 链），与 `import main` 同量级属预期；不连 DB
  （连接池在 lifespan 里才建）。未跑 `python -m mcp_runtime` 实启动（会连生产
  DB/Redis），首启请用测试库或 `AI_LUBRICANT_COMPAT_ENABLED=false` 演练。
