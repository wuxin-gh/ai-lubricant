# D11 权限与成员模型

> 域：Access 三档 + owner 制 + runtime 私有。
> 依赖：D6（环境/runtime 模型）；Q6（权限模型）拍板。

## 1. 现状坐标

- 现有角色体系：admin / member（`server/db.py` agents 表 user_id / team_id / is_team_shared）。
- agent 归 owner（user_id），is_team_shared 决定同 team 可见。

## 2. 目标

对齐 Multica 三档 Access（**Only me / Entire workspace / Specific people**）+ runtime 私有默认 + agent owner 制。

## 3. 改动清单

1. **Access 三档**：agent / runtime 创建默认 **Only me**；可设 Entire workspace / Specific people。
2. **agent owner 制**：只有 owner 改 Access；admin **不能用角色越权**跑未授予的 agent。
3. **runtime 私有**：只有 owner 在上面建 agent；可显式设 public 或分享给指定成员；**收回访问 → 取消相关 queued/dispatched/running run** + 暂停 autopilot。
4. **角色映射**：现有 admin/member 映射到 Workspace 档。

## 4. 风险

| 风险 | 级 | 对策 |
|---|---|---|
| 现有 admin 越权历史行为冲突 | 中 | 迁移时显式标注；admin 保留管理权但跑 agent 受 Access 约束 |
| runtime 收回时的 run 取消一致性 | 中 | 收回即取消 + 通知（沿用 axisting run 取消语义） |

## 5. 验收

- 建 agent 默认 Only me → 别人看不到 → 设 Workspace → 全员可用 → 收回 runtime → 相关 run 取消。
- admin 不能跑未授予给自己的 agent。

## 6. 分期与工作量

Access 三档 + owner 制（2-3d）→ runtime 私有（1-2d）≈ **3-5 人天**。