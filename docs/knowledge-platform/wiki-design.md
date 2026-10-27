# Wiki 型知识库页面设计（wiki-design.md）

> 目标：在现有 KB（mc_kb / mc_kb_source / mc_kb_doc / mc_kb_chunk + hybrid 检索）之上补齐「Wiki 型页面」能力：页面树 + 富文本编辑 + 保存后检索同步生效。
> 定位：KB（kb）维度为平台级项目维度，与 testing 平级；`/kb` 工作台、`/kb/manage` 管理页、侧栏 KbSwitcher 已定案，本文不推翻。
> 约束：本文档是唯一交付物，不改任何业务代码，避免与并行的 KB agent 冲突。

---

## 0. 现状盘点（本仓已有能力）

| 资产 | 位置 | 说明 |
|---|---|---|
| 四表 | mc_kb / mc_kb_source / mc_kb_doc / mc_kb_chunk | chunk 已是「文档→分块→向量→hybrid 检索」 |
| 能力面 | kb.* 6 个方法 | 平台能力面方法（具体签名以实际 surface 为准） |
| 前端 | kb-page.tsx（工作台） / kb-manage-page.tsx / kb-shell.tsx | 3 个文件；无页面编辑器 |
| mc_kb_doc 列 | id, kb_id, source_id, title, content(JSONB, 留了 Tiptap), text(纯文本投影), folder_id(UUID, 孤儿列), status, version(int 计数), created_by, created_at, updated_at | 目前只能粘贴纯文本摄入 |
| 可复用·编辑器 | `user-frontend/src/pages/console/user/testing/rich-text-editor.tsx` | Tiptap 编辑器 |
| 可复用·导入 | `testing_platform/surface/requirement_import.py` 的 `docx_to_tiptap()` | docx→Tiptap JSON |
| 可复用·目录树 | catalog-tree*.tsx / catalog-dialogs.tsx / catalog-picker.tsx | 绑定 mc_test_catalog |
| 可复用·脑图 | @xyflow/react | 组织视图（P2 可选） |
| 统一目录表 | mc_test_catalog | type 字段区分四类；folder_id 裸 UUID 无 FK；module 双写 |

> 行号级定位与确切的 surface 文件路径需实现者自查；本文给出的是机制与坐标级别。

---

## 1. 业界 Wiki 页面模型调研

沿用可核实的开源项目机制（Outline / Docmost / Notion / Confluence / Wiki.js）。不引用 star 数等易变数据。

| 产品 | 页面组织 | 编辑器 | 版本 | 双链/反链 | 评论 | 附件 | 模板 | 发布机制 | 权限 |
|---|---|---|---|---|---|---|---|---|---|
| **Outline** | Collection → 嵌套 Page 树，侧栏可拖拽排序 | 文档级富文本 | Recent changes + 文档修订可回看 | 有 backlinks 面板 | 有（后期版本） | 作为独立文档/文件存在 | document templates | 草稿即私有，无强发布流 | Collection 级共享/私有 |
| **Docmost** | Space → Page 树 | **Tiptap 文档级编辑器**（与本文映射最接近的参照） | 有页面历史 | 有 backlinks | 有页面评论 | 有 | 有 | 草稿/发布两态 | Space + 角色 |
| **Notion** | 无限嵌套 Page | **纯块编辑器**（block 一等公民） | Page history（付费档） | 链接即引用，可生成 backlink 视图 | 内联/整页评论 | 文件块 | 模板按钮/模板库 | 分享链接即发布 | 页面级细粒度 |
| **Confluence** | Space → Page 树（可挂多树） | 富文本（文档级） | **完整版本历史 + diff 对比** | 链接面板 | 页面评论 + 行内评论 | 一流附件体系 | 模板体系成熟 | 草稿→发布，未发布编辑不污染已发布 | 页面 restrictions（查看/编辑分开） |
| **Wiki.js** | 基于 locale+path 的页面路径树 | Markdown | 有修订历史 | 链接管理 | 无原生评论（第三方） | assets 管理 | 有 | 发布/未发布状态 | 组→页面级 |

### 值得抄（含理由）

- **页面树 + 拖拽排序**（五家全有）：知识组织的最小共识，成本收益比最高。
- **文档级富文本编辑器**（Outline / Docmost / Confluence 路线）：本仓已有 Tiptap 编辑器与 docx→Tiptap 链路，沿用文档级模型可整体复用。
- **版本历史快照**（Confluence 简化版）：只做「每次保存留快照 + 恢复」，diff 对比放 P2。
- **附件**（Confluence / Docmost）：文档场景刚需，P1。
- **模板**（P2）：先用「从现有页面复制」过渡。

### 不必抄（含理由）

- **Notion 式块编辑器**：要自建块拖拽/聚合/权限模型，投入产出不匹配本仓现状（已有文档级 Tiptap）。**不抄。**
- **行内评论**（Confluence inline comment）：依赖锚点定位，Tiptap decoration 成本高，P2 再议。
- **草稿/发布双态 + 自动保存草稿**：P0 直接「保存即生效」，靠版本快照兜底。
- **页面级独立权限**：本仓权限粒度在 KB 级，页面级 restrictions 不做。

---

## 2. 页面与 Tiptap 的映射

- **content 列**：直接存 **Tiptap / ProseMirror 文档 JSON** 全量（`{ type: "doc", content: [...] }`）。标题**不进** content 顶层 node，仍用 `title` 列——标题元数据化，便于树展示、URL、搜索投影（与业界一致）。
- **表格 / 代码块 / 图片**：Tiptap `table` / `codeBlock` 节点原样入库；图片 P1 走附件 URL 节点（`image` node 的 src 指向附件接口），P0 先允许外链图片。
- **text 纯文本投影**：保存时由 Tiptap JSON **序列化派生**，是**幂等纯函数** `tiptap_json_to_text(node)`：
  - 按叶子节点顺序拼接；
  - `paragraph` / `heading` 追加换行；
  - `table` 按行列拼接（含分隔）；
  - `codeBlock` 原文拼接（必要时加围栏标记）。
  - 放在与 `docx_to_tiptap()` **同层**（surface 层），RAG 分块只消费 `text`，不感知 Tiptap。
- **关系**：`content` 是权威源（编辑态），`text` 是派生投影（检索态）。派生是单向的：只从 content→text，永不从 text 反推 content。

---

## 3. 页面树（目录）设计

**决策：复用 mc_test_catalog，`type='kb'`，不新建 mc_kb_folder。**

理由：
1. 本仓既定约定是「统一目录表 + type 区分 + folder_id 裸 UUID 无 FK + module 双写」，`mc_kb_doc.folder_id` 这个孤儿列**正是为此预留**的；
2. 目录树组件（catalog-tree*.tsx / catalog-dialogs.tsx / catalog-picker.tsx）已绑定该表，新建表意味着树组件要抽象出双数据源，纯增成本；
3. 文档树没有目录级独有属性（无需 description / 额外元数据），新表无收益。

具体：
- 目录节点 = mc_test_catalog 一行，`type='kb'`；kb 维度用 **module 双写**区分（按既有约定写 kb_id 或 'kb' 标识）。
- 页面挂目录：`mc_kb_doc.folder_id = mc_test_catalog.id`（裸 UUID，无 FK，与现状一致）。
- **排序**：catalog 表若无 `sort` 列则加 `sort int`（裸列，四类共用）；同层拖拽改 sort；跨目录移动只改 `folder_id` + 目标层 sort 重排（取目标层 `max(sort)+1` 插入，或批量重写）。
- 根级页面：folder_id 为 NULL（或按本仓统一目录约定的根值）。

---

## 4. 版本历史设计

**决策：新建快照表 `mc_kb_doc_version`**，不用 comments / 审计模式（审计只记动作不存可恢复内容）。

```
mc_kb_doc_version:
  id          UUID   pk
  doc_id      UUID        -- 无 FK，约定
  kb_id       UUID
  version     int         -- 与 doc.version 同值快照
  title       varchar
  content     JSONB
  text        text
  created_by  UUID
  created_at  timestamptz
```

- **保存策略**：每次「内容有实质变更」的保存（content 哈希或 text 哈希变化）**先插一条 version 快照**，再 bump `doc.version`。不做自动保存快照（防抖稀释历史）。
- **恢复语义**：恢复 = 用旧快照 content 走一遍「保存」流程（生成**新** version 快照），**不是**回滚 version 指针——与 Confluence 语义一致，避免版本号回退导致 chunk 缓存键/检索口径混乱。
- **保留策略**：P0 不清理；后续按「每 doc 保留最近 N 条」定时清理。

### 「改了页面 → 检索跟上」同步链路（wiki + RAG 同源核心）

```
保存页面(content JSON)
  → tiptap_json_to_text() 生成 text，写 doc.text
  → 触发 rechunk_task(doc_id)（进程内任务，沿用本仓定时/任务闸门惯例）
      1. 对 text 跑既有 chunk 分块器 → 新 chunk 列表
      2. 每个 chunk 计算 hash
      3. 与 mc_kb_chunk 现有该 doc 的 chunk 按 hash 比对：
         - hash 未变   → 保留原向量，不重嵌入
         - hash 变化/新增 → 重新嵌入
         - 消失的       → 删除
      4. chunk 顺序号更新，保持 doc 内锚定（doc_id + chunk_index）
  → 事务收口：doc.version 递增、快照落库、chunk 写入、hybrid 检索立即可见
```

- **局部 vs 全量**：页面级文档一般 < 数十 KB，全量分块成本可忽略；「局部重嵌入」靠 **chunk 内容哈希去重**实现，比解析 Tiptap diff 位置做局部重建**更简单且更鲁棒**（位置锚定在编辑插入时会整体漂移，哈希法天然免疫）。
- **失败语义**：嵌入失败 → 任务标记失败，但页面保存本身成功（内容已落库），检索侧保持旧 chunk——**页面可用性优先于检索新鲜度**，任务可重试。

---

## 5. 页面 ↔ RAG 同源：审核闸门

- 既有 candidate / confirmed 审核闸门作用于 chunk：**页面保存生成的 chunk 默认按所在 KB 的闸门配置走**：
  - KB 开启审核 → 新/变更 chunk 以 candidate 入库，confirmed 集合延迟一拍更新；
  - 检索默认只在 confirmed 上。
- 版本恢复、批量导入同理走同一闸门，**不做旁路**。
- chunk 行新增溯源字段（若无）：`origin = 'wiki_doc' | 'source'`，便于「页面删除 → 其 wiki 源 chunk 级联清理，source 源 chunk 不动」。

---

## 6. 前端页面布局

参照 testing 的「需求文档页」（左树 + 右 Tiptap + 附件 + 导入）。

- **路由**：
  - `/kb/docs/:docId` —— 页面编辑视图；
  - `/kb/docs` —— 无 docId 时定位到树 + 欢迎态。
  - 挂在现有 `kb-shell.tsx` 壳内，侧栏 KbSwitcher 不动。
- **布局**：左侧 `CatalogTreePanel`（type=kb 过滤，含新建目录/重命名/拖拽排序，来自 catalog-tree*.tsx + catalog-dialogs.tsx）；右侧：
  - 顶栏：标题输入、保存按钮、（P1）版本历史入口、（P1）导入 docx 按钮、删除；
  - 编辑区：复用 `testing/rich-text-editor.tsx`（Tiptap），初始值 = `doc.content` JSON，保存回调整棵 doc JSON。
- **与 /kb 工作台、/kb/manage 的关系**：`/kb` 工作台（kb-page.tsx）加「文档」入口跳 `/kb/docs`；`kb-manage-page.tsx` 不改；`kb-shell.tsx` 只加路由注册点。
- **不改的现有文件**：kb-page.tsx 主体、kb-manage-page.tsx、既有 chunk/检索链路、testing 目录树组件本体（只消费）。

### 新增文件清单

前端（`user-frontend/src/pages/console/user/kb/`，具体目录以现状为准）：
- `kb-docs-page.tsx`（树 + 编辑器容器）
- `kb-doc-editor.tsx`（编辑器封装 + 保存逻辑）
- `kb-doc-version-dialog.tsx`（P1）
- 路由注册小改（kb-shell.tsx）

后端：
- kb doc 的 surface 扩展（新建 `surface/kb_doc.py` 或按本仓惯例并入既有 kb surface——以实际目录结构为准）：
  `list_doc` / `get_doc` / `create_doc` / `update_doc`（保存触发同步链）/ `move_doc` / `delete_doc` / `restore_version` / `import_docx`(P1)。

---

## 7. 落地分期

### P0：能写页面 + 目录树 + 保存后检索生效

改动：
- DB：mc_test_catalog 增 kb type 数据约定（+ `sort` 列如缺）；建表 `mc_kb_doc_version`（P0 可只建不暴露 UI，防 P1 改口径）；
- 后端：doc CRUD + `tiptap_json_to_text` + 保存触发 rechunk（hash 去重重嵌入）；
- 前端：`kb-docs-page.tsx`、`kb-doc-editor.tsx`、路由、工作台入口。

验收（**行为证据，非 build 绿**）：
1. 在 `/kb/docs` 新建目录 → 新建页面 → 粘贴文字 → 保存；
2. 回到 `/kb` 工作台对该页内容关键词提问，hybrid 检索能召回该页 chunk 且引用 doc_id / title 正确；
3. 编辑该页后再次提问，返回**新内容**；未编辑的其他页 chunk 数量与向量**不变**（验证 hash 去重）；
4. 删除页面，其 chunk 从检索消失，source 型 chunk 不受影响。

### P1：版本历史 + 附件 + docx 导入

改动：版本快照写读 UI（列表 + 恢复）；附件上传接口 + Tiptap image/附件节点；`requirement_import.py` 的 `docx_to_tiptap()` 复用为 docx 导入（导入即走同一保存链）。

验收：
- 编辑两次 → 版本列表出现两条快照 → 恢复第一条 → 页面内容回退且**检索返回旧内容**、version 号继续递增；
- docx 导入后表格在编辑器与 text 投影中均正确；
- 附件图片在页面内可见且导出的 text 不含二进制噪音。

### P2：双向链接 / 评论 / 模板

改动：Tiptap link node 约定 `[[docId]]` 协议（自定义 mark/node）+ 反链查询接口；页面评论表；模板 = 「从页面另存为模板 + 新建时选择」。

验收：
- A 页链接 B 页，B 页反链面板列出 A；
- 删 B 时 A 页内链接呈失效态；
- 评论落库并在页脚渲染；
- 模板新建页面初始 content 正确且独立于模板页。

---

## 8. 开放问题（实现前需确认）

1. mc_test_catalog 是否已有 `sort` 列，若无则本方案需加列（影响四类共用表）。
2. `kb.*` 6 个能力面方法的确切文件与签名，决定 doc 方法并入还是新开 `surface/kb_doc.py`。
3. 现有 chunk 行是否已有 `origin` 溯源字段，若无需补迁移。
4. 既有分块器是否支持「按标题层级」智能切分（影响 text 投影时是否保留 heading 结构信息）。
5. candidate/confirmed 闸门在 KB 上的字段名与查询口径，决定页面 chunk 落库时的默认 status。