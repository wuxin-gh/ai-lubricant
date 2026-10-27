# D12 通知与收件箱

> 域：Inbox + 订阅 + @mention。
> 依赖：D4（任务）/ D7（小队）。

## 1. 现状坐标

- `user_platform/notify_*`（notify_core / notify_service / notify_dispatch / notify_push）已有钉钉/飞书/企微/webhook 四通道 + Expo 推送。
- `attach-session` 通知已存在。

## 2. 目标

Inbox：成员通知中心（订阅 issue 活动、@mention、assignee）+ 通道推送。

## 3. 改动清单

1. **订阅模型**：成员订阅 issue → 活动（评论/状态变更/会话/assignee 变更）进收件箱。
2. **@mention**：评论里 @agent 触发 run；@member 进收件箱。
3. **收件箱页** `/inbox`：按 订阅/mention/assignee 分组；未读标记。
4. **agent 不用收件箱**（无 inbox）。
5. 通道推送复用 `notify_dispatch` / `notify_push`。

## 4. 风险

| 风险 | 级 | 对策 |
|---|---|---|
| 订阅爆炸（高活跃 issue 刷屏） | 中 | 分级 + 摘要 |

## 5. 验收

- 订阅 issue → 状态变更/评论 → 收件箱出现未读 → 标已读 → 通道推送（按配置）。
- @agent → 起 run；@member → 进收件箱。

## 6. 分期与工作量

订阅模型 + 收件箱页（3-4d）→ @mention（1-2d）≈ **4-6 人天**。