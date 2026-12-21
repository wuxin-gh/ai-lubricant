# D6 智能体/环境抽象（Agent = Environment）

> 域：内置 agent 抽象成「又一个编辑器」+ 能力上移环境 + 指令定义。
> 依赖：D1（协议帧通道）；Q4（agents 表退化边界）拍板。

## 1. 现状坐标

**agents 表现有字段**（`server/db.py:1122` create_multi_agent_tables）：
```
name / display_name / description / api_key / model / system_prompt / max_turns
enabled / memory_enabled / skill_auto_learn / scheduler_enabled
workspace_root / allowed_roots / denied_patterns
guardian_enabled / guardian_interval / autonomous_enabled
thinking_enabled / reasoning_effort / mcp_user_id / user_id / team_id / is_team_shared
```
- 内置 agent 引擎：`agent/agent_main.py`（`GenericAgent`）+ `agent/agent_loop.py`（`BaseHandler`）。
- 方案 B 已建：`agent_service_v2/`（副本）+ `nodes/runtime/javascript/src/runners/lubricant.ts`。
- 环境模型：`mc_task_environments` + `mc_task_environment_resources`（kind = skill/mcp/plugin）。
- `ENV_PROVIDERS = ("claude","codex","gemini","opencode","cursor","dsh")`（`models_environment.py:107`）。

## 2. 抽象定论

- **Multica 的 agent ≈ 我们的环境**：编辑器 × 节点 × 能力勾选。
- 内置 agent 服务 = provider **`lubricant`**（GenericAgent 改造，常驻程序 + 协议接入）。
- **内置 agent 与节点 agent 合并成一套**，差别只 provider。

## 3. 改动清单

### 3.1 agents 表退化边界（Q4 待拍板）
- **身份级**（留 agents 表）：name / system_prompt / model / max_turns / thinking / memory_enabled / autonomous_enabled / guardian_* / access / concurrency。
- **能力级**（迁环境资源集）：mcp_user_id → 环境 mcp 资源；workspace_root / allowed_roots → 环境；skill → 环境 skill 资源。

### 3.2 能力物化
- lubricant 的 skill(SOP)/mcp/知识库/记忆开关从 agents 表写死 → **环境资源集物化进会话 stateRoot/HOME**。
- 与 codex 读 HOME 同构：skill→SOP 文件、mcp→config、落 stateRoot。

### 3.3 指令定义（instructions）
- 对齐 Multica 三件套：
  - `description`：给团队看的一句话，**不进 prompt**。
  - `instructions`：每次 run 注入编辑器的系统提示词（职责/先查什么/可改什么/怎么交付/何时问人）。
  - Agent Builder（"Let AI write it"）：对话生成配置（**后置**）。
- **两类编辑器一个口**：节点编辑器（codex/claude）和 lubricant 都走 `RunnerOptions.systemContext`（`types.ts` 已有）→ claude runner 的 `systemPrompt.append`、dsh 的 settings。

### 3.4 三步创建向导（前端）
- 选运行时（在线机器 + 编辑器列表）→ 配置（name/description/instructions/skills/model/Access）→ 完成（直达"派第一个任务"）。

### 3.5 五处注册镜像（已建，核验）
- `types.ts` Provider + `interactive.ts` createRunner + `prompt.ts` 分发 + `index.ts` 导出 + `ENV_PROVIDERS` + 前端 `SUPPORTED_EDITORS`。

### 3.6 v2 帧映射
- 以 claude.ts item 规范逐型核对：`agent_message` / `reasoning` / `tool_call`(start/complete/error) + `logical_event_id` / `phase` / `usage_update`。
- **threadId 节点 stateRoot 单源**（`readStoredThread/writeStoredThread`），v2 不自建 conversation 账本。

## 4. 风险

| # | 风险 | 级 | 对策 |
|---|---|---|---|
| R6 | agents 表退化边界错 → 两边对不上 | 高 | **Q4 拍板后再动**；迁移写双读过渡 |
| R7 | v2 帧映射不全 | 中 | 以 claude.ts item 规范逐型核对；前端 transcript 直接渲染验证 |
| R7 | v2 与节点侧双写漂移 | 中 | threadId 节点单源；v2 只存取不发明 |
| — | 审批/中断语义（现有 approval 框架挂 conversation） | 中 | 先不支持中途审批（mode 映射 auto/ask），列 P2.1 |

## 5. 验收

- 建 provider=lubricant 环境（勾 2 skill + kb.search）→ 派任务 → transcript 出消息/工具帧/usage → 打回续 thread → **关掉勾选后对应工具不可用**（能力=环境的直接证据）。
- 三步向导走通；instructions 注入编辑器（节点侧 systemContext 可见）。
- 节点 agent（codex）与 lubricant 在同一个 `/chats` 列表并列。

## 6. 分期与工作量

agents 表退化（2-3d）→ 能力物化器（3-4d）→ instructions+三步向导（3-4d）→ v2 帧映射核验（2-3d）≈ **10-14 人天**。