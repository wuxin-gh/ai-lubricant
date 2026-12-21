---
name: feishu-bug-board
version: 1.0.0
description: 飞书 bug 管理多维表格：查询/统计/新建/分诊/流转 bug 记录，维护版本表与字段结构。固定坐标=谁事科技 wiki「bug」内嵌多维表格（base V6I8bSL99adF4ksslFxcQOX8nOg，含 1.1.0=tblzpXL1qI8nwqgh、1.0.6=tblgHbiOVYVfkLtM）。所有读写只走 lark-cli base 命令，先按 lark-cli 技能完成登录。
---

# 飞书 bug 管理表（feishu-bug-board）

## 前置：登录与自检

```bash
lark-cli --version                     # 未安装 → npm install -g @larksuite/cli
lark-cli auth status                   # user identity 应为 ready；needs_refresh 会自动刷新
lark-cli auth login --recommend        # 未授权/刷新过期时执行，把输出里的授权链接交人工完成
lark-cli doctor                        # config / auth / 连通性体检
```

- 身份一律用 `--as user` 或默认 user（机器人身份看不到个人表权限）。
- 凭据留在执行机本地，**绝不要**把 token / secret / 授权码写进回复或记忆文件。
- 遇到权限类报错先 `lark-cli skills read lark-shared`；Base 语义问题先 `lark-cli skills read lark-base`。

## 资源坐标（固定）

| 资源 | 值 |
|---|---|
| Wiki 节点（标题「bug」） | `K9MzwTatGiAkXzkJKc8cuqSXntg`（space_id `7624029016818748640`） |
| 外层电子表格 | `Vrtzs2AblhUlhBt41PgcO1aLnC1`（sheet `fjYDXP`=1.1.0，`4d4df8`=1.0.6） |
| 内嵌多维表格 base | `V6I8bSL99adF4ksslFxcQOX8nOg` |
| 表 1.1.0 | `tblzpXL1qI8nwqgh`（约 153 条） |
| 表 1.0.6 | `tblgHbiOVYVfkLtM` |
| 1.1.0 视图 | `vew0Hdqxak` 任务状态看板 / `vewW3PVko0` 任务优先级看板 / `vewrBWhLep` 任务进度看板(kanban) / `vewYx27QXH` 提交bug(表单) |
| 1.0.6 视图 | `vewP2B92zv` 任务状态看板 / `vewwU2eGZH` 任务优先级看板 |

> 这是「电子表格里内嵌的多维表格」：读写一律走 `lark-cli base`（不是 `sheets`）。新建版本表用 `+table-create`，不要动外层 sheet 结构。

## 字段 schema

两张表字段基本一致（1.0.6 无「备注」）：

| 字段 | 类型 | 取值/说明 |
|---|---|---|
| bug描述 | text（**主字段**） | 一句话缺陷现象，新建时必填 |
| 严重程度 | select 单选 | `S0` `S1` `S2` `S3` |
| 优先级 | select 单选 | `P0` `P1` `P2` |
| bug类型 | select 单选 | `功能问题` `ui问题` `数据问题` `其他问题` `性能问题` |
| 客户端 | select 多选 | `Android` `IOS` `服务端` |
| 状态 | select 单选 | `待修复` `已修复` `延期` `已验证` `待产品确认` `设计如此` `不是bug` |
| 指派给 | user 多选 | `[{"id":"ou_..."}]`，必须先解析 open_id |
| 估时（天） | number | 1.5 这类数字 |
| 任务截止日期 | datetime | `"2026-12-01"` / `"2026-12-01 10:00"` |
| 复现步骤 | text | 可多行，写清入口/操作/期望/实际 |
| bug原因 | text | 根因或「iOS已修复」这类沉淀说明 |
| 备注 | text | 仅 1.1.0 有 |
| 附件 | attachment | 只能通过上传接口写，不能当普通文本 CellValue 写 |

## 状态机（只按这条链路走）

```
待修复 → 已修复 → 已验证
   ↘ 延期（写明原因 + 新截止日期）
   ↘ 待产品确认（是否算 bug / 预期不明时）
   ↘ 设计如此 / 不是bug（需要依据）
```

- 不要跳步把 `待修复` 直接改 `已验证`；验证动作由人/测试确认后由人授权再改。
- `已修复` 必须同时填 `bug原因`（根因）。
- 改状态、改指派属于「对外可见的写操作」：任务里没明确要求时，先把拟变更列成清单等人确认。

## 常用命令配方

读（默认 ndjson 落文件，避免长文本灌进上下文）：

```bash
BASE=V6I8bSL99adF4ksslFxcQOX8nOg
# 读 1.1.0 状态看板全部
lark-cli base +record-list --base-token $BASE --table-id tblzpXL1qI8nwqgh --view-id vew0Hdqxak --output ./bugs_110.ndjson
# 按条件筛（状态 + 严重程度 + 客户端）
lark-cli base +record-list --base-token $BASE --table-id tblzpXL1qI8nwqgh \
  --filter-json '{"logic":"and","conditions":[["状态","intersects",["待修复"]],["严重程度","intersects",["S1"]]]}' \
  --sort-json '[{"field":"严重程度","desc":true}]' --format json --limit 100
# 关键字搜索
lark-cli base +record-search --base-token $BASE --table-id tblzpXL1qI8nwqgh \
  --keyword 支付 --search-field bug描述 --field-id bug描述 --field-id 状态 --limit 20
# 取单条（含附件 file_token）
lark-cli base +record-get --base-token $BASE --table-id tblzpXL1qI8nwqgh --record-id recXXXX
# 统计聚合（先读 lark-cli skills read lark-base，再按其中 SOP 用 +data-query）
```

写：

```bash
# 新建（一次 ≤200 条）——只写普通字段，主字段必填
lark-cli base +record-batch-create --base-token $BASE --table-id tblzpXL1qI8nwqgh --json '{"create_records":[{
  "bug描述":"商品详情页价格显示 -",
  "bug类型":["数据问题"],"严重程度":["S2"],"优先级":["P2"],"客户端":["服务端"],
  "状态":["待修复"],"复现步骤":"进入商品页 → 价格显示 - → 点入详情实际有价"
}]}'
# 批量改（键是 record_id）
lark-cli base +record-batch-update --base-token $BASE --table-id tblzpXL1qI8nwqgh \
  --json '{"update_records":{"recXXXX":{"状态":["已修复"],"bug原因":"价格接口未做多币种转换"}}}'
# 单条改/建
lark-cli base +record-upsert --base-token $BASE --table-id tblzpXL1qI8nwqgh --record-id recXXXX --json '{"优先级":["P1"]}'
# 删除（high-risk-write，必须人工确认后加 --yes）
lark-cli base +record-delete --base-token $BASE --table-id tblzpXL1qI8nwqgh --json '{"record_id_list":["recXXXX"]}'
# 附件下载
lark-cli base +record-download-attachment --base-token $BASE --table-id tblzpXL1qI8nwqgh \
  --record-id recXXXX --file-token boxcnXXXX --output ./downloads/
```

结构与新表：

```bash
lark-cli base +field-list --base-token $BASE --table-id tblzpXL1qI8nwqgh
lark-cli base +field-create --base-token $BASE --table-id tblzpXL1qI8nwqgh \
  --json '{"name":"回归版本","type":"text"}'
# 新建版本表：第一个字段即主字段，架构照抄现有表
lark-cli base +table-create --base-token $BASE --name "1.2.0" --fields '[
  {"name":"bug描述","type":"text"},
  {"name":"严重程度","type":"select","multiple":false,"options":[{"name":"S0"},{"name":"S1"},{"name":"S2"},{"name":"S3"}]},
  {"name":"优先级","type":"select","multiple":false,"options":[{"name":"P0"},{"name":"P1"},{"name":"P2"}]},
  {"name":"bug类型","type":"select","multiple":false,"options":[{"name":"功能问题"},{"name":"ui问题"},{"name":"数据问题"},{"name":"其他问题"},{"name":"性能问题"}]},
  {"name":"客户端","type":"select","multiple":true,"options":[{"name":"Android"},{"name":"IOS"},{"name":"服务端"}]},
  {"name":"状态","type":"select","multiple":false,"options":[{"name":"待修复"},{"name":"已修复"},{"name":"延期"},{"name":"已验证"},{"name":"待产品确认"},{"name":"设计如此"},{"name":"不是bug"}]},
  {"name":"指派给","type":"user","multiple":true},
  {"name":"估时（天）","type":"number"},
  {"name":"任务截止日期","type":"datetime"},
  {"name":"复现步骤","type":"text"},
  {"name":"bug原因","type":"text"},
  {"name":"备注","type":"text"},
  {"name":"附件","type":"attachment"}
]'
lark-cli base +view-list --base-token $BASE --table-id tblzpXL1qI8nwqgh
```

指派人姓名 → open_id（**不猜**）：

```bash
lark-cli contact +search-user --query "张帅" --as user    # 取返回的 open_id，再写 [{"id":"ou_..."}]
```

## 写操作纪律（硬约束）

1. 写前 `+field-list` 确认真实字段名/类型；系统字段、公式、lookup、附件不能当普通值写。
2. 批量接口每次 ≤200 条；大批量先 `--dry-run` 看请求体，再分批执行。
3. 先写后读：接口成功以返回体为准；需要验收时等本轮全部写完再统一 `+record-get` 回读。
4. 删除记录/表/字段、改视图配置 = 破坏性操作，必须拿到人的明确确认才加 `--yes`。
5. 用户字段必须是真实 open_id；拿不到就留空并说明，不要编造。
6. 记录 id 一律从读结果里取，不要拼造；汇报时带上 `record_id` 作为证据。
7. ndjson 读到 `has_more=true` 时用 `--offset=next_offset` 续读，别当作已读全。
