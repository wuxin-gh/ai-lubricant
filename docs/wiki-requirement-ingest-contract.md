# Wiki 需求入库契约（agent 必读）

> 检索面 = **纯元数据**：标题 / 简述 / 标签 / 关键词 / 功能点 / 模块名+路径 / 版本 / 来源 / 附件名 / 关联说明文档标题。
> **正文永不进检索面**——十万条量级下正文检索必然全表扫，简述等 AI 属性就是正文的检索代理。
> 这份文档是给 agent 的入库指引，也是给人查的字段说明。能力面方法描述与本契约同步。

## 1. 字段强制项（kb.doc.create）

| 字段 | 规则 | 缺了怎么办 |
|---|---|---|
| `summary` | 必填，非空，1~500 字中文一句话 | 拒绝创建（MethodParamError） |
| `version_id` | 强烈建议创建时给（检索条件） | 缺了先调 `version.create` 建版本，**不要留空** |
| `module_id` | 强烈建议创建时给（检索条件，从模块树上选节点，子模块的子模块也是普通节点） | 报错会返回可挂的模块口径；实在没有就先 `kb.module.create` |
| `tags` | 创建时尽量给 1~6 个业务标签（检索面权重最高的字段） | 空时先跑 `kb.doc.enrich` 让 AI 补 |
| `source` | `{type, url?, note?}`；type ∈ `figma\|feishu\|docx\|xmind\|manual` | **figma/feishu 必须有 url 或 note**（note 可写文档名/节点号等引用线索）；**manual 必须带 note**（一句话来源说明） |

`source` 校验规则（service 层 `_normalize_source`）：
- url 必须以 http(s) 开头；
- figma/feishu 允许「文档引用」形态：只有『飞书 02_卡册2.0.md#预览』或『Figma 29420:424812』
  这类线索、没有完整 URL 时，写进 `note`（存量迁移常见，禁止编造 URL）；
- docx/xmind 来源由上传链路自动写入，手工建页选 `manual`。

## 2. 说明文档（模块页 / 版本页 / 需求说明）

**模块/版本说明页**（`doc_kind=module|version`）：
- 每模块/每版本**至多一篇**（部分唯一索引兜底，先建者得）。
- 发现某模块/版本还没有说明文档时，**agent 应主动创建一篇**：
  - 标题惯例：`《模块名》模块说明` / `《版本号》版本说明`；
  - 内容写：模块职责 / 版本目标、使用说明、大纲——由 agent 问用户或读 PRD 汇总，**不是系统自动生成**；
  - module 页必须带 `module_id`，version 页必须带 `version_id`。
- 说明页是检索入口（搜模块/版本排最前，权重 +80），**不承载自动索引**——
  该模块/版本下的需求列表由 `kb.doc.list` 分页现拉，agent 翻页消费，系统不维护任何索引内容。

**需求说明文档**（普通页 + `requirement_id`）：
- 给需求写大纲/使用说明/设计决策时创建普通页并带 `requirement_id` 挂到那条需求（一对多）。
- 页面详情与检索都能反查：`kb.search` 的 `related_requirement_id` / `kb.doc.list` 的 `requirement_id`。

## 3. 检索姿势（kb.search）

```
kb.search(project_id, q?, version?, version_scope?, module_id?, tags?, keywords?,
          function_points?, source_type?, related_requirement_id?, status?, top_k?, offset?)
```

- **全部条件 AND**：q 逐词 AND，version/module/tags 等是独立收窄条件。
  「版本=v1.0.6 ∧ 模块=支付 ∧ 标签=登录」就是三个条件同时给。
- `q` 命中面（正文不在其中）：标题/简述/标签/关键词/功能点/模块名+路径/来源/附件名/关联说明文档标题。
- `version` 接受版本号/名称/UUID（如 `v1.0.6`，按 mc_version 解析；歧义报错列出候选）。
- `module_id` 是**子树**：本模块 + 全部子孙（`mc_wiki_module.path` 前缀）。
- **排序**（结果带 `score` + `matched`，agent 能知道为什么这条排前）：
  标签精准 100/个 > 说明页入口 80 > 标题整段 60 > 标题 40 > 简述 25 > 关键词 20 >
  功能点/模块路径 15 > 来源/附件名/关联文档 10 > 简述语义相似 0~30；同分新者优先。
- 找一个版本/模块下**全部**需求：不要反复 `kb.search`，用 `kb.doc.list(project_id,
  version_id=… / module_id=…, limit, offset)` 翻页（total 会返回总条数）。
- 拿到一条需求后想先读说明/大纲：`kb.search(related_requirement_id=<需求页id>)`。

## 4. 缓存语义（调用方须知）

- 检索结果缓存 30s（同条件）；模块树/版本列表缓存 5min。
- **任何写操作（kb.doc.* / kb.module.* / version.*）立即失效本项目全部缓存**——
  写后立即检索能读到新数据，不需要等待。
- 多进程部署时各进程缓存独立，正确性由「写时失效 + TTL 兜底」保证。

## 5. 模块树维护（kb.module.*）

- `mc_wiki_module` 是**唯一一棵树**（域→功能模块→子模块，子模块可继续嵌套任意深度）。
- `path`（物化路径「域 › 模块 › 子模块」）由 service 在建/改名/换父时自动重算，
  调用方不用管；`kb.module.list` 返回的行里有 `path`。
- 目录（文件夹）与模块已合并为一棵树——不要再建 `mc_test_catalog(type=requirement)` 目录。

## 6. 附件（kb.doc.attachment.*）

- 文件本体先传 OSS 拿 URL，再 `kb.doc.attachment.add(doc_id, name, url, kind)`。
- 附件名进检索面——起能识别的名字（如「PRD-预售计划-v1.0.6.docx」）。
- 删页面自动清理附件行（OSS 文件本体不动）。
