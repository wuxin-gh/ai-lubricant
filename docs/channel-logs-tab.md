# 渠道编辑弹窗「请求日志」Tab

对应文件：

- `user-frontend/src/pages/manager/platform/request-logs-panel.tsx`（共享面板）
- `user-frontend/src/pages/manager/platform/RequestLogs.tsx`（请求日志页壳）
- `user-frontend/src/pages/manager/platform/Channels.tsx`（渠道编辑弹窗 Tab 接入）

## 需求

渠道编辑弹窗（`UnifiedProviderModal`）在「测试」Tab 之后增加「请求日志」Tab：

- 自动按当前渠道筛选（`provider_name` 恒等于当前供应商 id），不需要用户再选供应商；
- 筛选项与「请求日志」页面保持一致：时间、模型、客户端、API Key、状态、会话 ID、请求日志 ID、Editor ID、Editor Session；
- 表格、分页、详情弹窗与请求日志页完全一致。

## 实现

1. 把请求日志页的筛选栏、表格、分页、详情弹窗抽成 `RequestLogsPanel`，请求日志页只保留页面壳（标题 + 顶栏刷新）。
2. `RequestLogsPanel` 新增 `lockedProvider`：
   - 查询强制带 `provider_name = lockedProvider.name`；
   - 供应商筛选项替换为只读文案（渠道备注/名称）；
   - 模型筛选项使用渠道「模型列表」Tab 的同一份模型数据；
   - 不传 `onOpenProvider` 时表格里的渠道名不可点击，避免在渠道弹窗里再套一层渠道弹窗。
3. `Channels.tsx` 的 `ProviderTab` 增加 `logs`，Tab 顺序在「测试」之后；模板模式不显示（模板没有运行数据）。
4. 日志 Tab 只读：加入 `CURRENT_TAB_SAVE_DISABLED` 与 `TAB_PAYLOAD_KEYS.logs = []`，不参与供应商配置保存；`TAB_FIELDS.logs = []` 表示不随市场模板同步。
5. 渠道弹窗是自绘 `Modal`（`zIndex: 1000`），面板内 portal 出去的 Popover / Select / Tooltip / 详情 Dialog 通过 `OverlayZContext` 统一抬到 `1100`，否则会被弹窗盖住。
6. 弹窗顶栏「刷新」在日志 Tab 下同时调用 `logsPanelRef.current?.refresh()`，与请求日志页顶栏刷新语义一致。

## 边界

- 新建供应商尚未落库（`resolvedId` 为空）时显示「供应商创建后才能查看请求日志。」；
- 切换渠道时 `RequestLogsPanel` 以 `key={resolvedId}` 重新挂载，筛选与分页重置；
- 日志 Tab 不改变供应商配置，也不触发 `handleSave` 的任何 payload。

## 验证

- `node --test test/channel-logs-tab.test.ts test/channel-copy-code-provider.test.ts` 通过；
- `vite build --mode offline` 通过；
- `tsc -b` 仅剩仓库既有错误（`Channels.tsx` 的 `saveCdpAccess` / `cdpAllowedClients` / `v1UsersMembersList` 等，与本次改动无关）。
