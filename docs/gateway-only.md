# 网关化改造（2026-12-18）

> 用户口径：「保留主力 LLM 网关，其他不习惯的都删掉。」

## 一句话结论

灵枢从「AI 协作平台」收敛为**纯 LLM 网关**：对外只保留 `/v1/*`（OpenAI/Anthropic 兼容）、
`/admin/*`（渠道/模型/密钥/请求日志/安全）、`/platform/*`、兼容层登录 `/api/v1/users`。
Agent、MCP 管理面、工作流、测试平台、知识库、项目/任务/小队/运行时等入口全部下线。

## 做了什么

| 层 | 改动 | 回滚方式 |
|---|---|---|
| 前端导航 | `sidebar-ia.ts` 四区域 → 单区域「网关」8 项 | `archive/gateway-only-2026-12-18/sidebar-ia.ts` |
| 前端路由 | `App.tsx` 只留 `/llm/*` + `/settings/*`，其余重定向；落地页 `/llm/chat` | `archive/.../App.tsx` |
| 前端设置 | `settings-nav.ts` 删除「运维」组（项目/对话记录/机器/日志），新增「系统」组 | `archive/.../settings-nav.ts` |
| 前端壳 | `app-shell.tsx` 去掉项目面包屑；`region-nav.tsx` 去掉「添加 Issue」 | `archive/.../` |
| 后端入口 | `main.py` 新增 `AI_LUBRICANT_AGENT_SURFACE_ENABLED`（默认 false）门控 Agent/MCP/测试平台路由、工作流调度、conversation_store、记忆衰减、会话回收 | `archive/.../main.py` |
| 部署 | `.env.product` 显式写 `AI_LUBRICANT_AGENT_SURFACE_ENABLED=false` | 改回 true |
| 编排 | `docker-compose.product.yml`：market-sync / device-sync / workflow-worker / tunnel-server 移入 `--profile full` | 启动加 `--profile full` |

## 为什么「删代码」变成了「关入口 + 门控」

网关与其它域是深耦合的，物理删除会直接打穿网关：

1. `main.py` 顶层 `from agent_service_v2.runner import ...`（已改为门控内 import）。
2. `server/rate_limiter.py`（选路热路径）运行期懒 import `admin.py`，`admin.py` 有 31 处 `user_platform` 引用。
3. `llm/gateway/endpoints.py` 懒 import `user_platform.notify_core` 与 `user_platform.models_task`。
4. 控制台登录走 `/api/v1/users`（`user_platform` 兼容层）——**`AI_LUBRICANT_COMPAT_ENABLED=true` 不能关**，关掉前端 `/login` 直接失效。
5. `server/{node,mobile,device_control,server}_release_catalog.py` 顶层 import `user_platform.marketplace.*`。

因此：包与代码原地保留，只摘路由/定时任务/进程；需要恢复时按上表回滚。

## 验证记录

- `tsc -b`：改动文件 0 错误（仓库既有错误与本次无关，未新增）。
- `vite build --mode online`：成功。
- 网关回归：`test_gateway_runtime_lifecycle / test_web_tools_api / test_request_log_writer / test_model_catalog_runtime_sync / test_provider_runtime_sync` → **60 passed**。
- `import main`：成功；路由面已无 `/agent/*`、`/api/v1/testing`。
- 基线对照：`test_retry_policy / test_routing_scoring_matrix / test_admin_request_logs_ui` 等 47 个失败在改动前同样失败（`static/admin.html` 缺失等环境问题），非本次引入。
- lifespan 冒烟：本机无 `.env`（缺 `POSTGRES_HOST`），未在本地起完整进程；需在有 PG/Redis 的环境验证。

## 后续可选（未做）

- 删除后端包：`agent_service_v2/`、`mcp/`、`mcp_runtime/`、`mcp_builtin/`、`testing_platform/`、`kb/`、`agent/`、`services/`——需先解掉上面 5 条耦合。
- 前端死代码：`pages/console/user/{agents,squad,project,testing,kb,runtimes,versions,work-task,automations}` 等已无路由引用，可按需 `git rm`。