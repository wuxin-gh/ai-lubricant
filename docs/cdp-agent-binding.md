# CDP 浏览器绑定直挂智能体（2026-11-05）

> 域：内置工具 cdp-bridge 的「谁能驱动哪个浏览器」授权关系。
> 影响：网页对话面板 agent 列表、浏览器详情弹框、agent 运行时授权边界、MCP 授权面板。

## 1. 改动前（旧绑定关系）

```
浏览器 builtin_tool_resources(resource_type='cdp_client', owner_user_id=用户)
   ↑ mcp_grants(grant_key='cdp_client_id', grant_value=资源行id)
MCP principal mcp_users(usage_type='agent')   ← agents.mcp_user_id
   ↑
智能体 agents
```

绑定关系挂在 **agent 的 MCP principal** 的 param grant 上。运行时 `_authorised_client_ids`
按「principal 的 cdp_client_id grant → owner 全量兜底」推授权域。读端三处：
`list_agent_ids_authorized_for_cdp_client`（面板 agent 列表）、浏览器详情弹框、
`_principal_cdp_client_ids`（工具调用边界）。

问题：智能体其实是 1:1 的 agent principal，绑定却表达成「MCP 用户的参数」——
平台转向智能体中心（会话挂智能体名下、一智能体一仓库）后，这是遗留的中间层。
owner 全量兜底（不绑 = 全部浏览器）也是隐式授权，与「不做用户级隐式兜底」的口径冲突。

## 2. 改动后（直绑表）

新表 `agent_cdp_client_bindings`（`server/db.py` 的 `create_builtin_tool_tables`）：

```sql
agent_id      INTEGER REFERENCES agents(id) ON DELETE CASCADE
resource_id   BIGINT  REFERENCES builtin_tool_resources(id) ON DELETE CASCADE
enabled       BOOLEAN
UNIQUE (agent_id, resource_id)
```

- **多对多**：一智能体可绑多个浏览器，一个浏览器可绑多个智能体。
- **唯一真相源**。写入口仍是浏览器详情弹框（`PUT /resources/cdp-clients/{id}/agents`）
  与 MCP 授权面板里的 cdp-bridge 服务卡；两边都落这张表。
- **凭据域不变**：`get_cdp_client_owner_user_id` 仍按资源行 `owner_user_id` 解析——
  TOTP / 保存密码 / 代理 Profile / AI 副产物归属仍归人。本次只改「谁有权驱动」。
- **service grant 不变**：cdp-bridge 服务行仍写 `mcp_grants(grant_key='service')`
  （网关 `_check_service_auth` 的门槛）；绑定浏览器时自动补，解绑不回收。

## 3. 运行时边界（`cdp_bridge_plugin._principal_cdp_client_ids`）

| token 形态 | 授权域来源 |
|---|---|
| scene 绑定（网页对话） | `allowed_client_ids`（服务端注入的单浏览器硬边界，最高优先级） |
| 扩展连接 token | 自认证成一台浏览器 |
| **agent 身份 token** | **直绑表**；空绑定 = 空域 → 拒绝，**不回落 owner 全量** |
| task 身份 token / principal token | `mcp_grants` 的 `cdp_client_id` param 行（任务派发期实例收窄，语义不变） |
| external 资源 token | 绑定的那台浏览器 |

## 4. 迁移（启动一次性，flag 守卫）

`mcp_plugin_store.migrate_agent_cdp_binds_from_grants()`，在 `main.py` 的
`reconcile_agent_mcp_principals()` 之后执行，一个事务里做三件事：

1. **显式绑定搬运**：`mcp_grants(grant_key='cdp_client_id') JOIN agents ON
   agents.mcp_user_id=principal_id JOIN builtin_tool_resources` → 逐行
   `INSERT ... ON CONFLICT DO NOTHING`（JOIN 资源行防止 grant 指向已删除资源导致
   外键失败、迁移卡死）。
2. **隐式全量物化**：迁移前「principal 有 cdp-bridge service 行、但没有任何
   cdp_client_id param 行」的 agent，按旧行为本可驱动 owner 名下全部浏览器。
   直绑化后空绑定 = 无权，所以把这些隐式授权一次性物化成显式直绑行——升级不
   静默断掉存量 agent。条件收窄到「该 agent 直绑表仍为空」，绝不覆盖已有显式选择；
   平台 agent（user_id NULL）不物化。
3. **摘除旧行**：删除这批 agent principal 的 `cdp_client_id` 行（task principal
   的行不动）。不删的话，agent identity token 签发失败时的 principal-token 兜底
   路径会读到冻结旧行，解绑后仍能驱动旧浏览器（fail-open）。
4. 写 `_mcp_migration_flags(key='agent_cdp_binds_v1')`，之后每次启动秒回。

## 5. 写路径与防串台

- `set_cdp_client_agents` → `set_cdp_client_agent_binds`：按浏览器视角差量增删；
  候选集外的 agent 忽略；变更后 `notify_cdp_agents_changed()`（面板重拉列表）。
- `agent_service_v2/api.py` 能力面板保存：param 行回填**排除 `cdp_client_id`**——
  否则一次「保存能力」会把历史 param 行复活，让网页对话的浏览器范围跟着能力面板变。
- `McpGrantPicker`：cdp-bridge 卡片不再进实例勾选步，只提示「浏览器实例在资源页
  浏览器详情里勾选本智能体绑定」。mail / device 的实例勾选不受影响（仍走 grants）。
- 资源页只读概览 `list_owned_resource_principal_params` 合并直绑表行（借 agent 的
  principal 身份展示），避免「资源被谁用」视图漏掉浏览器。

## 6. 验证

- `tests/test_agent_cdp_binding.py`：直绑查询、差量写入、迁移（搬行 + 删旧行 + flag 幂等）。
- `tests/test_cdp_client_boundary.py`：agent 空绑定绝不回落 owner 全量；只能摸已绑浏览器。
- `tests/test_cdp_backend_core.py` / `test_realtime_auth_chain.py` / `test_agent_mcp_client.py`
  / `test_platform_domain_mcp.py` 回归。
- 手工：浏览器详情勾选 agent → 网页对话面板 agent 列表出现；解绑 → 面板消失；
  agent 在网页对话外的 web 工具调用只摸已绑浏览器。

## 7. 已知边界

- 迁移把「没绑 = owner 全量」的存量隐式授权物化成显式行，升级不断供；但**本次之后**
  新 agent 必须显式绑定（资源页浏览器详情勾选本智能体），空绑定 = 无浏览器。
- 外部 MCP 用户（principal token）与任务（task principal）仍走 grants param 收窄，
  未迁移——那是会话身份语义（任务派发期按对话框选实例），不属于智能体绑定关系。
- **可见性口径已换成 `access`**（2026-11-03 定版）：`agents.team_id` / `is_team_shared`
  两列已被「统一智能体」迁移 DROP，候选 agent 查询改用 `user_platform.agent_access.
  agent_can_use`（本人创建 / entire_workspace / specific_people / specific_squad）。
  同理 `auto_compact` / `compact_threshold` 也已 DROP，`list_agents_by_ids` 不再查，
  仍按默认值回给前端保持形状。回归测试锁死这几列不得再出现在 SELECT 里。