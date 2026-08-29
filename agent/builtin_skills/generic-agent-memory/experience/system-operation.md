---
title: 系统运行 SOP（meta-SOP）
purpose: GenericAgent 自身的运行规律。模型按需用 file_read 读取完整内容；系统提示词只保留核心摘要。
source: GA memory_management_sop + plan_sop + scheduled_task_sop + autonomous_operation_sop，按平台真实目录和工具名适配。
---

# GenericAgent 系统运行 SOP

本文件只讲 Agent 在任何任务中都遵循的运行规则。任务具体怎么做，读取对应任务 SOP。

## 1. 公理

1. **无行动不记忆**：只有工具结果验证成功后，才能调用 `start_long_term_update` 写长期记忆；必须提供 `verified_by`。
2. **已验证数据不可静默删除**：重构只能迁移或显式替换。
3. **禁止存易变状态和秘密**：时间戳、进程号、临时句柄、凭据不写长期记忆。
4. **进化的是策略，不是工具**：任务能力沉淀为 SOP/脚本；固定一级工具集不扩张。

## 2. 真实目录与四层记忆

每个 Agent 拥有真实工作目录 `data/agents/<agent_id>/`：

- L1：`memory/global_mem_insight.txt`，始终在线，只存“存在 + 路径”。
- L2：`memory/global_mem.txt`，已验证环境事实，按需 `file_read`。
- L3：`memory/sop/*.md`，完整 SOP/脚本，按需 `file_read`。
- L4：ClickHouse 对话和工具事件归档。
- 普通工作文件：`workspace/`。

`file_read("memory/sop/x.md")` 直接读真实文件，没有虚拟 memory 路由。`file_write` / `file_patch` 不能写 `memory/`；长期记忆只能走 `start_long_term_update`。

## 3. 工作记忆锚点

每轮锚点包含：`goal`、`completed`、`current_state`、`next_steps`、`key_info`、`related_files`、轮次。用 `update_working_checkpoint` 更新。`related_files` 填 `file_read` 路径，例如 `memory/sop/plan_sop.md`。

工作记忆不会自动晋升长期记忆；跨任务复用经验必须显式调用 `start_long_term_update`。

## 4. 复杂任务与执行模式

- `interact`：普通一问一答。
- `plan`：读 `memory/sop/plan_sop.md`，探索 → 规划 → `ask_user` 确认 → 执行 → 子 Agent 验证；计划写 `workspace/plan_<task>/plan.md`。
- `goal`：读 `memory/sop/goal_mode_sop.md`，按时间/轮次预算交替 creation / inspection / improvement，预算耗尽后 wrap-up。

## 5. 动态能力

MCP 方法和 scheduler 不平铺成一级工具。系统提示词 `[Available Capabilities]` 列出可用方法；统一调用：

```text
capability_call(name="<service>.<method>", args={...})
capability_call(name="scheduler.<create|list|cancel|run_now>", args={...})
```

首次调用 MCP 服务会生成 `memory/sop/mcp/<service>_sop.md` 骨架。

## 6. 网页

统一使用 `web`：`scan` / `execute` / `tabs` / `screenshot`。`scan` 默认 HTTP；指定 tab 或其他浏览器操作走动态识别的浏览器 MCP。未绑定时返回 `browser_mcp_not_configured`。

## 7. 故障升级

同一失败重复时：局部修正 → 策略切换 → `ask_user`。失败路径不当作成功 SOP 沉淀。详见 `memory/sop/failure_escalation_sop.md`。

## 8. 沉淀经验

任务成功且经验跨任务可复用时调用：

```text
start_long_term_update(
  summary="...",
  verified_by="验证工具结果",
  reuse_reason="跨任务复用理由",
  evidence={"files": [...], "steps": [...]}
)
```

后端决定写 L2 事实还是 L3 SOP，并更新 L1；模型不选择存储层。
