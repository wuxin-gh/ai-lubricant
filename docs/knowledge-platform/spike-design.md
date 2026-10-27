# 知识库维度 · 阶段一 Spike 设计（2026-10-25）

> 定案组合：自建 RAG（pgvector）+ 自建 Wiki（Tiptap）+ LangGraph 作工作流底座。
> 本文档定义**第一个 spike 的范围、可执行清单、验收标准**——一次性验证三件事：
> ① LangGraph 换底座 5 个陷阱里最重的两个（OR-join、循环下 $ref）；
> ② pgvector 自建 RAG 的检索质量；
> ③ LangGraph 与现有 10 执行器的接缝。
> **行为证据才算完成**（[verify-behavior-not-types]），tsc/build 绿不算。

---

## 0. Spike 选定的场景

**知识库摄取 + agentic 检索问答**（一条循环，现有无环 DAG 表达不了，正好证明 LangGraph 价值，且不碰存量工作流）：

```
用户问题
  → 检索 kb.search(kb_id, q, top_k)        [pgvector + FTS + RRF]
  → LLM 评估：命中的片段够不够回答？         [agent_loop / workflow node]
  → 不够 → 改写查询（query rewrite）        [回到检索 = 循环]
  → 够   → 出答案 + source_ref 引用
```

这条循环里有 **检索节点**（pgvector，自建）、**判断节点**（LLM）、**改写节点**（LLM）、**终止节点**——覆盖 OR-join（多条入边到"出答案"）、循环下 $ref（判断节点读检索节点的上一迭代结果）两个最重陷阱，同时跑通 pgvector 检索质量。

---

## 1. 数据模型（四张新表，DDL 唯一入口）

**建表入口**：`user_platform/database.py`（见 [testing-platform-startup-migration-path]，`_ensure_additive_columns`/启动建表唯一入口）。

| 表 | 关键字段 |
|---|---|
| `mc_kb` | id, code, name, description, status, owner_user_id, visibility(private\|shared\|public), created_by, created_at, updated_at |
| `mc_kb_source` | id, kb_id, kind(upload\|web\|api\|agent), adapter_type(md\|docx\|html\|url), name, config(JSONB), sync_policy, last_synced_at, status |
| `mc_kb_doc` | id, kb_id, source_id, title, content(Tiptap JSON), text(纯文本投影), folder_id, version, status, created_by, created_at, updated_at |
| `mc_kb_chunk` | id, kb_id, doc_id, source_id, **embedding**(vector), **tokens**(tsvector——jieba 预分词), chunk_index, text, anchor(JSONB 溯源), status(candidate\|confirmed), model, dim, created_at |

> 向量列先 **float[] + numpy 算余弦** 起步（pgvector 是否可装待部署环境确认；不可装就先用这路，接口不变）。embedding 列记 `model`+`dim`，换模型全量重建。

---

## 2. 后端检索闭环（Spike-A，零前端，先做）

### 2.1 摄入
- A 轨 upload：`POST /api/v1/kb/{id}/docs`（multipart）→ md/docx/html 解析（复用 `testing_platform/surface/requirement_import.py` 的 docx→Tiptap + `beautifulsoup4`）。
- 分块：结构感知（标题层级/代码块切）——先用 `langchain-text-splitters` 的 `MarkdownHeaderTextSplitter` + 字符兜底；docx 先转 Tiptap 再按节点切。
- embedding：新增 AI 配置 `embedding` 用途（复用 `taskflow` purpose 机制），走网关 OpenAI 兼容 `/v1/embeddings`（网关已确认能路由 embedding 模型，`task_service.py:4189`）。
- 入库：`mc_kb_chunk` + embedding + tokens（jieba 预分词进 tsvector）。

### 2.2 检索
- hybrid：pgvector 余弦（语义）+ tsvector FTS（关键词，含错误码/函数名）→ RRF 融合。
- 入口：能力面方法 `kb.search(kb_id, q, top_k=8)` → 返回 `[{doc_id, chunk_id, text, score, source_ref}]`。
- 同时注册为 MCP 工具（复用现有 MCP runtime），外部 agent 第一接入路径。

### 2.3 验收（Spike-A）
- 准备 10~20 条「问题→期望命中的 doc/chunk」评估集（团队真实文档片段）。
- `kb.search` 返回 top-8，**召回率（期望 chunk 在 top-8）≥ 70%** 作为 spike 通过线；不达标就调 chunk 大小/top_k/embedding 模型——调参是预期内的迭代。
- 每条结果带 `source_ref`（doc + 锚点），无引用视为失败。

---

## 3. LangGraph 底座（Spike-B，独立于 A，可并行）

### 3.1 新模块：`agent/graph_workflow.py`
- 读取现有 JSON 定义（inputs/nodes/edges/triggers/end）→ 编译成 LangGraph `StateGraph`。
- **执行器不重写**：10 种 kind 各包一个薄 node 函数，内部调现有 `WorkflowStepExecutors.run_X(node, ctx, params)`（接缝在 `agent/workflow.py:1053-1066` 的 `NodeExecutors` Protocol）。
- state 结构：`{node_outputs: dict[node_id, output], input: {...}, turn: int}`；$ref 解析从 state 重建 `WorkflowContext` shim。
- checkpointer：`langgraph-checkpoint-postgres` 的 `AsyncPostgresSaver`，连现有 PG，`thread_id = run_id`。
- 触发器/通知/账号扇出/失败重试 Agent：**原样保留**（在 `workflow_service.py`，图外）。

### 3.2 5 个陷阱在 spike 里的处置（先降级，后置补全）
| 陷阱 | spike 处置 |
|---|---|
| OR-join | 每节点生成聚合 router（求值全部出边 when）；谓词求值失败返回空集（never-fatal 包装），复刻"不取永不炸图" |
| foreach 收集 | **spike 降级**：只在 join 节点拿列表，放弃"体内中间节点数组化"——确认这个降级对存量工作流够不够（见验收） |
| 循环 $ref | 显式定义"上一迭代快照"语义；判断节点读检索节点上一迭代输出；UI 标注循环 |
| 审批载体 | **spike 不做 interrupt**——只验证循环/断点，审批另立阶段 |
| 双状态 | spike 阶段 checkpoint 与 `workflow_runs` **双写**；UI 读路径仍读 run.nodes（checkpoint→run.nodes 翻译层后置） |

### 3.3 验收（Spike-B，行为等价 + 循环新增）
- **等价性**：挑 3~5 张存量工作流 JSON（含 foreach/select），在**新旧两个底座**各跑一遍，逐节点对比：节点状态、output_schema 校验结果、终态（ok/partial/failed）、通知触发。**行为完全一致**才算等价（不是"跑通了"）。
- **循环新增**：写一条旧引擎无法表达的带循环工作流（就是 §0 那条检索→判断→改写），在新底座跑通，断点续跑验证（跑到一半 kill 进程，重启后从 checkpoint 继续）。

---

## 4. 前端（最小，Spike-B 验收后）
- 复用 `flow-editor.tsx`（@xyflow/react 12.12，画布↔JSON 同构），加一个**新模式开关**：允许环（关掉前端 `wouldCycle` 检查）+ 循环边渲染（layerMap 层式布局失效，换 force/环布局）。
- 进度：先轮询 `getWorkflowRun`（现有），`useStream` 流式后置。
- 知识库页面：`/kb` 列表 + `/kb/:id` 文档页（复用 Tiptap + 目录树 CatalogTreePanel）。

---

## 5. 工作量与顺序

| # | 内容 | 依赖 | 预计 |
|---|---|---|---|
| 1 | `mc_kb_*` 四表 DDL 进 `user_platform/database.py` + 启动建表 | 无 | 0.5d |
| 2 | Spike-A：upload + 分块 + embedding + hybrid 检索 + `kb.search` + MCP 工具 | 1 | 3~4d |
| 3 | Spike-A 验收：评估集 + 召回率 ≥70% | 2 | 1d（含调参） |
| 4 | Spike-B：`graph_workflow.py` 编译器 + 10 执行器包装 + checkpointer | 无 | 5~7d |
| 5 | Spike-B 验收：存量等价（3~5 张）+ 循环新增 + 断点续跑 | 4 | 2d |
| 6 | 前端最小：KB 页面 + workflow 新模式开关 | 2,5 | 2~3d |

**Spike-A 和 Spike-B 可并行**（A 在 `kb/` 包，B 在 `agent/graph_workflow.py`，不撞文件）。

---

## 6. 不做的事（spike 边界）
- ❌ 不动存量 `agent/workflow.py` 引擎（spike-B 是新模块并存，存量工作流仍走旧引擎）。
- ❌ 不做 interrupt/审批载体（第 4 个陷阱，另立阶段）。
- ❌ 不做对外访问层（API key + REST/MCP 多租户，spike 后）。
- ❌ 不做记忆沉淀闸门（memory→KB candidate，后置）。
- ❌ 不升 Python（spike 用 3.11/3.12 均可；LangGraph 只要 ≥3.10）。
- ❌ 不接 RAGFlow、不外接 wiki。

---

## 7. 部署/重启提示
- 后端代码改动（DDL、`kb/` 包、`graph_workflow.py`、能力面方法注册）**需重启 Python 服务**才生效（FastAPI 进程 + dsh 子进程都加载改动前模块）——重启前会按 [restart-needs-user-approval] 先问你。
- 向量存储定版（2026-10-25）：现网 PG（`postgres:16-alpine` 裸镜像 + 远端实测 `extension "vector" is not available`）**无 pgvector** → `mc_kb_chunk.embedding` 用 `DOUBLE PRECISION[]` + numpy 余弦；上 pgvector 时换 `pgvector/pgvector:pg16` 镜像 + 改列类型 + HNSW 索引，`kb.search` 签名不变。
- embedding 定版（2026-10-25）：**走平台网关** `/v1/embeddings`（用户定的"做成通用配置加到供应商"）——`embeddings_path` 渠道字段可配（同 chat_path 模式）、按模型元数据 `output_modalities` 含 `embedding` 选路（`_MEDIA_OPERATION_CONFIG` + `_route_supports_operation`）、`_embedding_with_retry` 两层重试照 TTS 同构、真实提取 usage。`kb.embed()` 读 `KB_EMBEDDING_BASE_URL`（本机网关）+ `KB_EMBEDDING_API_KEY`（平台 key）+ `KB_EMBEDDING_MODEL`。
- 不 `git commit` 除非你要求。

---

## 8. Spike-B 验收标准（可执行版，2026-10-25 补）

**等价性验收**（对 3~5 张存量工作流 JSON，新旧底座各跑一遍）：

| 对比项 | 怎么比 | 通过线 |
|---|---|---|
| 节点状态 | 逐节点对比 `run.nodes[nid].status` | 完全一致 |
| 节点输出 | 逐节点对比 output（JSON 深比较；时间戳/UUID 类字段白名单跳过） | 完全一致 |
| 输出 schema 校验 | 每节点 output_schema 校验结果 | 一致（通过/失败同向） |
| 终态 | `run.status`（ok/partial/failed） | 一致 |
| 失败传播 | 故意让一个节点失败，看下游边是否同样失活 | 一致 |
| 通知 | `end.notify_*` 触发与否 | 一致 |

**循环新增验收**（旧引擎无法表达的那条）：
1. 「检索→判断→改写→再检索」跑通，$ref 读上一迭代快照，`recursion_limit` 护栏生效。
2. **断点续跑**：跑到一半 kill 进程 → 重启 → 从 checkpoint 继续（不是从头）。
3. 双写：checkpoint 落 `AsyncPostgresSaver` 表，`workflow_runs.nodes` 同步更新（读路径仍读 run.nodes）。

**LangGraph 依赖**：`langgraph==1.2.17` + `langgraph-checkpoint-postgres==3.2.0`（均 `>=3.10`，当前 3.12 venv 直接装）。
**PG DSN**：`user_platform/config.py:349` `settings.database_url`（`AI_LUBRICANT_DATABASE_URL` 或派生），AsyncPostgresSaver 用它。

## 下一步等你确认
1. **Spike-A 和 Spike-B 并行**还是**先 A 后 B**？
2. embedding 模型用哪个（走网关，建议 BGE-M3 或 Qwen-embedding，中文强）——你定一个我挂 `embedding` 用途。
3. pgvector 部署环境能装扩展吗？不确定的话我先按 float[]+numpy 退路写，接口留好升级位。

确认这三点，我开始按 §5 顺序落代码。
