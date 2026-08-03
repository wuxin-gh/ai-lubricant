# 渠道弹窗按 ID 收敛重构计划

## 结论先行（已在代码中验证）

- 渠道的 `id` **就是** `name`：`admin.py:2951` `"id": name`。请求日志的 `provider_name` 就是这个 id。
- 因此 `RequestLogs.tsx:2000` 的 `providers.find(it => it.id === record.provider_name)` 是纯多余反查——拿着 id 去找一个只为再拿回同一个 id 的对象。
- 弹窗被迫收 `ProviderLite` 对象的真正原因：`isCustom`/tab 门控读的是 `provider.custom_channel`（`Channels.tsx:2730`），标题读 `provider.remark`（`3247`），删除读 `provider.remark/id`（`3112`）。这些字段在 `getProviderDetail` 返回的 `detail`（ProviderBaseConfig）里全都有。ModelRouting 甚至写了注释承认这点（`ModelRouting.tsx:1006-1008`）。
- 6 处调用点：Channels(2处)、RequestLogs、ModelRouting、ModelMetadata、Notifications、NotificationsDialog。其中只有 Channels 和 ModelMetadata 传了 `onDelete`。

## 目标

弹窗以 `providerId` 为唯一真相；打开只需 id；create/edit 两态清晰；保存/删除/刷新是弹窗内部能力，不依赖父页面注入。父页面只收「数据已变化」的旁路通知用于刷新自己的列表。

---

## 阶段 1：弹窗内部去 `provider` 对象依赖，门控迁到 `detail`

文件：`web/user-frontend/src/pages/manager/platform/Channels.tsx`（`UnifiedProviderModal`，2650 起）

1. 新增/统一入参：`providerId?: string`（edit 态唯一标识）、`mode`、create 态相关入参保留。删除对 `provider: ProviderLite` 的**内部依赖**（暂保留 prop 以兼容旧调用点，阶段 3 再清）。
2. 把内部所有 `provider.id` 读取改为 `providerName`（已存在，`2729`）或统一的 `resolvedId`。
3. 门控字段改为读 `detail`：
   - `isCustom`：`detail?.custom_channel ?? false`（替换 `2730` 读 `provider`）。
   - `title`：`detail?.remark || detail?.name || '渠道'`（替换 `3247`）。
   - `protocolBuiltinType` 等已读 `detail`，确认无回退到 `provider` 的分支。
4. `loadData()`（`2813`）edit 态改为 `if (!resolvedId) return` → `getProviderDetail(resolvedId)`，其余 models/policy 调用同步改用 `resolvedId`。
5. 首屏 tab 门控问题：当前内置渠道在 detail 到位前会因 `isCustom` 默认值渲染错 tab。解决：detail 未加载完（`loading && !detail`）时，tab 区显示占位/骨架，不提前按 `isCustom` 决定 tab 集；detail 到位后再渲染真实 tab。这样就不需要调用方"提前带准 custom_channel"。

## 阶段 2：删除/保存变为弹窗内部能力 + 旁路通知

同文件。

1. `handleDeleteProvider`（`3110`）：不再 `if (!onDelete) return`。改为弹窗**自己**调 `deleteProvider(resolvedId)`（`api/providers.ts` 已有），成功后 `onChanged?.({ type: 'deleted', id: resolvedId })` + `onClose()`；失败设 error。
2. `handleSave` 成功后同样 `onChanged?.({ type: 'saved', id })`。
3. 新增 prop `onChanged?: (e: { type: 'saved' | 'deleted' | 'created'; id: string }) => void`，**可选**。父页面不传也能删/存，只是不自动刷新列表。
4. 保留 `onRefresh?` 作为兼容别名：内部在 `onChanged` 后也调一次 `onRefresh?.()`，阶段 3 再决定是否统一到 `onChanged`。
5. 删除按钮渲染条件：仅在 `mode==='edit' && resolvedId` 时显示（create 态本就无可删）。

## 阶段 3：create → edit 态干净切换

同文件，`handleSave` create 分支（`2983` 起）。

1. create 成功拿到 `name` 后，不再长期靠 `createdName` + 合成 `effectiveProvider` 维持半创建态。改为：
   - 设 `resolvedId = name`、`mode` 视作 edit；
   - 调用与普通 edit 完全相同的 `loadData()`，用服务端返回重渲染整个弹窗；
   - `onChanged?.({ type: 'created', id: name })`。
2. `effectiveProvider`（`2739`）随之删除或降级为 `detail` 派生（accounts/stats/test tab 改吃 `resolvedId` + `detail`，不再吃合成对象）。
   - `AccountsTab`/`ProviderStatsTab`/`AccountTestTab` 目前吃 `ProviderSummary/ProviderLite`：改为吃 `providerId`（`AccountsTab` 内部已大量用 `provider.id`，`1194+`，改成 `providerId` 成本可控）；stats 已经只用 `.name`（`3827`），直接传 id。
3. 若后端 create 能顺带返回完整 base（可选优化）：`create_custom_provider`（`admin.py:4092`）在写库后返回 `_provider_base_response(name, cfg)`，前端 create 成功即拿到 detail，省一次往返。**本次可先不改后端**，用「create 后调 loadData」达到同等效果。

## 阶段 4：改调用方，删掉反查与合成对象

1. **RequestLogs.tsx**：删 `providers.find(...)`（`2000-2001`）与 `editingProvider: ProviderLite` 状态。点渠道标签时 `setEditingProviderId(record.provider_name)`。弹窗改为：
   ```tsx
   <UnifiedProviderModal open providerId={editingProviderId} onClose={..} onChanged={refreshProviders} />
   ```
   （`refreshProviders` 是否需要视日志页是否展示渠道派生数据；不需要可省。）
2. **ModelRouting.tsx**：删 `openChannelEditor` 里合成 ProviderLite 的整段（`1009-1020`），直接 `setEditorProviderId(providerName)`；弹窗传 `providerId`。注释（`1006-1008`）随之删除。
3. **ModelMetadata / Notifications / NotificationsDialog**：同样把 `provider={obj}` 改 `providerId={id}`，`onDelete` 合并到 `onChanged`（ModelMetadata 的 `2994` 内联删除逻辑收进弹窗）。
4. **Channels.tsx 自身 2 处**（`5165`/`5191`）：edit 弹窗传 `providerId`，create 弹窗保持 `mode='create'`；`onDelete={deleteProviderConfirmed}` → `onChanged`（内部刷新 loadProviders）。

## 阶段 5：清理 & 验证

1. 删除 `provider` prop、`effectiveProvider`、`createdName` 长期态、`onDelete`（若全部调用点已迁 `onChanged`）。
2. 类型：`UnifiedProviderModal` props 收敛为 `{ open; mode?; providerId?; initialTab?; initialBuiltinType?; presetData?; onClose; onChanged? }`。
3. 验证：
   - 前端类型检查/构建（tsc / vite build）。
   - 手动路径：渠道页 增/删/改；日志页点渠道→改→删；ModelRouting/ModelMetadata/Notifications 打开编辑；已删除渠道的旧日志点击时的 404 处理（详情接口报"渠道不存在"，弹窗显示错误而非白屏）。
   - 内置渠道首屏 tab 不再错渲（阶段1.5）。

---

## 风险 / 取舍

- `AccountsTab` 等 tab 组件签名从对象改 id 是本次最大改动面，但都是机械替换 `provider.id → providerId`、`provider.name → providerId`。
- 首屏 tab 门控依赖 detail：需保证 detail 未到位时不误渲 tab 集（骨架态），否则内置渠道会闪现错误 tab。
- 后端 create 返回完整 detail 是可选加速项，不做也能靠 loadData 达成正确性，建议本次先不动后端，降低回归面。
- 兼容期可先保留 `onRefresh`/`provider` 作为 deprecated 别名，分两步合并，避免一次性改 6 个调用点引入回归。
