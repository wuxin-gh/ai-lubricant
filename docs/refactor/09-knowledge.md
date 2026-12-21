# D9 知识库/Wiki 草稿→发布

> 域：草稿→发布→产物；知识库只吃已发布。
> 依赖：无（kb 表已建）。

## 1. 现状坐标

- kb 四表：`mc_kb` / `mc_kb_source` / `mc_kb_doc` / `mc_kb_chunk` + hybrid 检索（`kb/` 包 + `testing_platform/knowledge/`）。
- `mc_kb_doc` 有 `content(JSONB Tiptap)` / `text(纯文本投影)` / `version`，但**只粘贴纯文本摄入，无草稿/发布双态**。
- wiki-design 设计过 `mc_kb_doc_version` 快照表（未建）。
- chunk 有 `status(candidate|confirmed)` 摄取闸门。

## 2. 目标

草稿 → 发布 → 产物；**知识库只吃已发布**；下游读**当前已发布版本**（不钉型号）。

## 3. 改动清单

1. **双态字段**：`mc_kb_doc` 加 `status(draft/published)` + `current_version_id`。
2. **快照表**：建 `mc_kb_doc_version`（wiki-design 已设计：id/doc_id/kb_id/version/title/content/text/created_by/created_at）。
3. **发布动作** = 快照落库 + `status→published` + `current_version_id` 更新 + **chunk 直进 `confirmed`**（发布即人审，不再过 candidate 闸）。
4. **硬约束**：草稿绝不进 `confirmed`。
5. **失效传播**：当前版本推进（vN→vN+1）→ 溯源到 vN 的下游产物自动标"**待复核**"；来源记录仅作溯源不参与读取。
6. **前端**：草稿/发布按钮 + 草稿态徽标；**打回意见 = 页面批注**（agent 迭代读批注作输入）。
7. **rechunk 同步链**：保存 → `tiptap_json_to_text` → rechunk（hash 去重重嵌入）→ hybrid 立即可见。

## 4. 风险

| 风险 | 级 | 对策 |
|---|---|---|
| 草稿污染知识库 | 高 | 硬约束：草稿绝不进 confirmed；检索只在 confirmed |
| 版本推进导致下游静默过期 | 中 | 失效传播标"待复核"（不自动改下游，只标记） |
| embedding 存储（pgvector 不可用） | 低 | 已定退路 `DOUBLE PRECISION[]` + numpy，接口留升级位 |

## 5. 验收

- 写草稿页 → 检索**不召回** → 发布 → 检索**召回** → 改页面发新版 v2 → 溯源 v1 的下游产物标"待复核"。
- chunk 只在 confirmed 可见；草稿的 chunk 不存在于检索池。

## 6. 分期与工作量

双态字段 + 快照表（2-3d）→ 发布动作 + chunk 直进（2d）→ 失效传播（2-3d）→ 前端按钮（1-2d）≈ **7-10 人天**。