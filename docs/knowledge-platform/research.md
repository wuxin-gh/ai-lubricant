# 调研：知识库（KB）维度 —— "LangGraph · RAG · LLM-Wiki" 的落地形态

> 触发：用户要做一个**团队知识库**维度的调研——类似「测试」这样的项目维度。
> 定位（用户原话）：给**不同的 agent 干活时用**（需求评审、测试用例生成、代码开发），
> 同时每个 agent 还有自己的记忆库——本文一并回答「记忆库是否包含在知识库里」。
> 日期：2026-10-24

---

## 0. 一句话结论（TL;DR）

1. **定位**：做一个新的项目维度「知识库（KB）」，与「测试」维度平级。一个 KB = 一个团队知识容器；wiki 页面是人读的，RAG 检索是 agent 读的，两者是**同一份语料的两个入口**。
2. **Agent 记忆库 ≠ 知识库，不包含在内。** 它们是两种数据（团队策展 vs 实例私有），用「沉淀闸门」桥接：记忆里反复出现、被验证有效的知识 → 升格进 KB。
3. **"LangGraph" 是模式，不是依赖。** 本仓已具备 LangGraph 在这类系统里扮演的两种角色——`agent/agent_loop.py`（agentic RAG：agent 自主决定查不查、查什么、够不够）与 `agent/workflow.py`（确定性 DAG 摄取流水线）。**不引入 LangGraph 运行时**，与「不引入 CodeGraph」是同一决策谱系。
4. **RAG 层是净新建**（平台现有向量命中全在 vendored 第三方库，自研栈为零）：`pgvector` + PG FTS hybrid + 复用平台 AI 配置新增 embedding 用途。

---

## 1. 需求对齐（用户回答拆解）

| 用户诉求 | 落点 |
|---|---|
| "给团队使用的知识库" | KB 是**团队级**资产，非个人、非 agent 私有 |
| "给不同 agent 干活"——需求评审 / 测试用例生成 / 代码开发 | KB 通过 **MCP 工具 + 能力面方法**暴露给 agent，作为它们工作时的检索源 |
| "每个 agent 有自己的记忆库" | 见 §4：记忆库已存在（文件式 L1/L2/L3 + ClickHouse 归档），**不并入 KB** |

这和一个成熟品类对齐：**Onyx / RAGFlow / Dify 的知识库 + 一个多 agent 宿主**。区别在于，通用产品把 KB 作为独立 SaaS，而我们要把 KB 做成平台里的**一个维度**——复用「项目容器 → 源适配器 → 能力面 → 前端单壳」这套现成骨架。

---

## 2. 业界调研：KB / RAG 类产品地图

### 2.1 对标矩阵

| 产品 | 形态 | 强项 | 对本设计可借鉴 |
|---|---|---|---|
| [Onyx（原 Danswer）](https://github.com/onyx-dot-app/onyx) | 企业检索 + RAG | 40+ 连接器（Confluence/Notion/Slack…）、hybrid 检索（BM25+向量+rerank）、权限感知、时刻带引用 | 「连接器 = 源适配器」即我们的 A/B 轨；hybrid 检索；引用一等公民 |
| [RAGFlow](https://github.com/infiniflow/ragflow) | 开源 RAG 引擎 | 深度文档理解（布局/表格/图片）、**结构感知分块**、中文生态好 | 结构感知分块（标题/表格/代码块），不是固定窗口 |
| [Dify](https://github.com/langgenius/dify) | LLM 应用平台 | 知识库是其中一环，与工作流/agent 编排**内聚** | 「KB 作为 agent 工具」而非独立产品——正是我们的形态 |
| [AnythingLLM](https://github.com/Mintplex-Labs/anything-llm) / [Khoj](https://github.com/khoj-ai/khoj) / [Quivr(Mind)](https://github.com/Quivr/Mind) | 轻量个人/团队 KB | 门槛低、上传即用 | 验证「团队 KB + RAG 问答」需求成立 |
| [DeepWiki](https://deepwiki.com)（Cognition） | 仓库 → wiki 页面自动生成 | agent 读源码产出结构化 wiki 页 | 测试域已具备同类能力（Graphify 图谱 + LLM 摘要），KB 维度可复用其「AI 生成页面 → 人审」形态 |
| [Microsoft GraphRAG](https://github.com/microsoft/graphrag) / [LightRAG](https://github.com/HKUDS/LightRAG) | 图增强 RAG | 社区摘要 + 全局性问答（向量答不了的「整体说了啥」类问题） | v1 纯检索可后置；图分层是阶段 5 升级项，LightRAG 是轻量替代 |
| [STORM](https://github.com/stanford-oval/storm)（Stanford） | LLM 写带引用的维基式文章 | 多轮检索 + 交叉提问 → 长文 + 引用 | 与「agent 研究沉淀成 wiki 页」同构；其「引用必须可回溯」是闸门原语 |

### 2.2 从产品提炼的 5 条技术共识

1. **检索 = hybrid，不是纯向量。** FTS/BM25 管关键词与术语，向量管语义，rerank 精排。共识性地用 RRF 融合。
2. **分块 = 结构感知。** 按标题层级 / 表格 / 代码块切，保住语义边界；固定窗口已公认为次优。
3. **引用/溯源是一等公民。** 回答不带来源 = 无法评估 = 不可信。我们测试域已有 `source_ref` + `provenance` + 三级置信度（EXTRACTED/INFERRED/candidate），直接复用这套词汇。
4. **写入过闸，KB 不是垃圾场。** 未经审视的 agent 产出不能直接进检索池（见 §4.3 污染风险）。
5. **GraphRAG 补「全局性问题」。** 向量检索答不了「这个方向整体上怎么回事」，但成本高；LightRAG 轻量、可后置。

---

## 3. "LangGraph" 怎么落地：模式而非依赖

LangGraph 在「KB + RAG + Wiki」类教程里通常承担两种角色的编排：

| LangGraph 的角色 | 本仓等价物（已核实） |
|---|---|
| 多步 agentic RAG：检索 → 判断够不够 → 改写查询 → 再检 → 出答案 | **`agent/agent_loop.py`**——agent 已经把检索当成普通工具，自主决定查几次、怎么改写 |
| 确定性摄取流水线（爬取 → 抽取 → 入库），定时/scheduled | **`agent/workflow.py`**——typed DAG + 边上条件路由 + 保存时静态校验 + `manual/cron/agent` 三触发 |
| `checkpointer`（状态持久化）/ `interrupt`（human-in-the-loop） | conversation 持久化 + 审批框架（能力面已具备）部分覆盖 |

**结论：不引入 LangGraph 运行时。** 理由：

1. Python 版本耦合 + 与自研 `conversation`/`workflow` 两套编排重复，维护成本翻倍。
2. 本设计需要的「agentic RAG + 确定性流水线」已由现有两模块覆盖。
3. 这与本仓既有决策同构：README 关键决策 #2「不引入 CodeGraph」、09 号文「Graphify 借鉴机制不直接用」。

**借鉴而非引入**：把 LangGraph 的**状态机 + checkpoint + interrupt 模式**用文档记下，作为将来 `workflow.py` 若需长程中断恢复时的增强指南——现在不实现。

---

## 4. Agent 记忆库 vs 知识库（用户核心疑问）

### 4.1 记忆库现状（已核实，已存在且完整）

| 层 | 落点 | 内容 | 性质 |
|---|---|---|---|
| L1 | `agent/file_memory.py` → `data/agents/<id>/memory/global_mem_insight.txt` | 场景关键词索引 | 文件式、**agent 私有**、非向量 |
| L2 | `global_mem.txt` | 已验证的环境事实 | 同上 |
| L3 | `memory/sop/*.md` | SOP 与稳定脚本 | 同上 |
| META | `agent/meta_memory.py` | 每轮注入的 always-on 块（角色/行动原则/工具集） | 同上 |
| L4 | ClickHouse `agent_conversations` / `agent_messages` | 完整会话归档 | 检索历史 |

**关键**：这套记忆是 agent 的**「操作记忆」**——"这个环境要 `sudo -E`"、"上次这样改崩了"、"我的 SOP 是什么"。它是**私有的、自动写、会衰减**的，**不是团队知识**。

### 4.2 分界标准（业界共识：Mem0 / Letta / Zep / LangMem 的 memory 分层）

| 维度 | 知识库 KB | 记忆 Memory |
|---|---|---|
| 归属 | **团队** | agent 实例 / 用户 |
| 性质 | 显性、策展（curated） | 隐性、自动 |
| 写入 | 过闸（审核 / 置信度） | 自动、低置信 |
| 生命周期 | 长期、版本化 | 短期、可衰减 / 遗忘 |
| 消费方 | 所有 agent 检索注入 | 仅该实例注入 |
| 例子 | 团队规范、ADR、评审结论 | "这个环境要 sudo -E"、"上次改崩了" |

对标：

- [Mem0](https://github.com/mem0ai/mem0)——agent 的长短期记忆 API，明确**不含**团队知识库（它管的是 user/agent 层记忆）。
- [Letta](https://github.com/letta-ai/letta)（原 MemGPT）——memory 的块管理与编辑，仍是**实例级**。
- [Zep](https://github.com/getzep/zep)——会话记忆 + 知识图谱，仍是 agent/用户维度。
- [LangMem](https://github.com/langchain-ai/langmem)——让你自己决定记忆提示与何时沉淀，不替你定义 KB。

**结论一致**：Memory 与 KB 是**两个不同的数据生命周期**，业界没有任何成熟产品把两者混成一张表。混在一起 = 检索池被未经审视的 agent 产出污染。

### 4.3 结论：不包含，桥接

- **记忆不进 KB。** 防止 RAG 语料被未审视的 agent 产出污染 → 检索质量崩塌 → 自我强化退化（model collapse 风险）。
- **桥接 =「沉淀闸门」**：记忆里反复出现、经一次真实任务验证有效的知识 → 生成 **KB 候选条目（candidate，低置信，provenance 注明来源 agent）》→ 人审 → confirmed 进检索池。**
- 这正是测试平台设计理念 #5「一切皆可沉淀」在知识维度的映射——但**加了闸门**，因为知识是团队级别的、要被所有人信任的。
- **共享的只有基础设施**：将来记忆若要语义检索，走同一个 embedding provider / retriever；数据隔离开（记忆仍文件式，KB 是 `mc_kb_*` 表）。

---

## 5. 落地方案：知识库维度（仿「测试」维度骨架）

### 5.1 维度骨架对照

| 测试维度（已建成） | 知识库维度（拟建） |
|---|---|
| `mc_test_project` 测试项目 | **`mc_kb` 知识库**（容器：name/desc/status/可用agent） |
| `mc_test_project_source` 源配置（A/B 轨） | **`mc_kb_source`**（复用同款 A/B 轨：A=md/docx/pdf/html/网页，B=agent 通道 fetch URL/飞书/禅道） |
| `mc_test_catalog` 目录树 | **KB 目录树**（复用 `CatalogTreePanel` / `CatalogTreeSelect`） |
| `mc_test_requirement` 需求（Tiptap 文档 + mindmap） | **`mc_kb_page` wiki 页面**（Tiptap，支持 AI 生成 → 人审） |
| `mc_knowledge_item` / `edge`（项目级图谱） | **`mc_kb_chunk`（分块 + 向量，净新建）** + 可选图谱分层（后置） |
| 能力面 `project.*` / `case.*` + MCP | 能力面 **`kb.*` + MCP 工具** |

> 命名沿用 `mc_` 前缀 + Tortoise 模型 + 裸 DDL 双轨（同 `knowledge/models.py` 的写法），建表唯一入口走 `user_platform/database`（见测试域迁移路径记忆）。

### 5.2 RAG 检索服务（净新建的核心）

```
上传文档 → 解析(entity→Tiptap/纯文本) → 结构感知分块 → embedding → mc_kb_chunk(含向量)
查询   → FTS(关键词) + pgvector(语义) → RRF 融合 → [rerank] → 返回 + source_ref 引用
```

| 环节 | 选型 | 说明 |
|---|---|---|
| 向量存储 | **`pgvector`**（PostgreSQL 扩展） | 服务端已 PG，零新增运行时；若部署环境装不了扩展，退路是 jieba 预分词 + 自存 `float[]` 列 + numpy 算余弦（pgvector 非硬依赖） |
| 分块 | 结构感知（标题层级/表格/代码块） | markdown 用 AST 切；docx 先 → Tiptap → 再切 |
| embedding | 复用平台 AI 配置，新增 **`embedding` 用途** | 走 `taskflow` 现成的 purpose 分用途机制；chunk 记 `model` + `dim`，换模型后台全量重建 |
| 中文 FTS | 优先 jieba 预分词进 `tokens` 列 | 无 PG 扩展依赖；zhparser 作为可选增强 |
| 检索入口 | 能力面 `kb.search(kb_id, q, top_k)` + **MCP 工具** | agent 干活时经 `capability_call`/MCP 调 |
| Agentic RAG | `agent_loop` 里 `kb.search` 是普通工具 | agent 自主多轮检索，无需专门编排 |

### 5.3 三个 agent 场景的接线

| agent | 检索什么 | 写回什么（都 → candidate） |
|---|---|---|
| **需求评审** | 团队规范 / 历史需求 / ADR / 评审结论 | 评审结论、发现的规则 |
| **测试用例生成** | 团队测试规范 / SOP + **测试域 `mc_knowledge`（项目级）双源** | 复用的方法论、新沉淀的踩坑 |
| **代码开发** | 团队规范 / ADR / 踩坑 / 接口清单 | 踩坑、设计决策 |

> 「测试用例生成」agent 同时吃两个源：团队级 KB（通用方法） + 测试域的 `mc_knowledge`（项目级代码/规则图谱）——这正是 09 号文「知识是公共资产，测试在上加一层派生视图」的兑现。

### 5.4 agent 写回闸门（防污染）

- 所有 agent 写回 = **`candidate`**，低置信，`provenance` 记「来源 agent + source_ref」。**进检索池前必须人审（或交叉验证）升 `confirmed`。**
- 复用测试域的词汇：`confidence` / `provenance` / 锚点闸·去重闸·可测闸的「闸门」思想。
- 这是 KB 和 Memory 的本质分界之一：Memory 写回免审，KB 写回过闸。

### 5.5 分期（每期可独立落地、可验证）

| 阶段 | 内容 | 验证标准 |
|---|---|---|
| **1** | `mc_kb` + 页面 + 目录 + A 轨上传（md/docx/pdf/html）+ 结构感知分块入库 | 能建库、传文档、看到分块 |
| **2** | `pgvector` + hybrid 检索 + `kb.search` 能力面 + MCP 工具 | 提问返回带 `source_ref` 引用的结果 |
| **3** | 三角色 agent 接线 + 写回闸门（candidate） | agent 干活能检索、能回写候选 |
| **4** | 「沉淀闸门」：Memory → KB candidate，引用溯源前端展示 | 记忆升格成知识 |
| **5** | AI 生成/保鲜 wiki 页面（DeepWiki 式）+ staleness 标记 + 可选 LightRAG 图分层 | 页面自动生成、过期标红 |

---

## 6. 风险与决策点

| 风险 / 决策 | 缓解 / 结论 |
|---|---|
| 中文分词 FTS 效果 | jieba 预分词进 token 列（零 PG 扩展依赖）；zhparser 作增强 |
| embedding 换模型 | chunk 记 model+dim，换模型走后台全量重建任务 |
| pgvector 是否可装 | 需确认部署环境；退路 f32[] 自存 + numpy 余弦，pgvector 非硬依赖 |
| 知识污染 | §5.4 闸门强制 candidate→人审 |
| 向量层与图谱层重复建设 | 图谱分层后置（阶段 5，LightRAG 可选），v1 纯 hybrid 检索 |

---

## 7. 待产品方拍板（1 条）

- **embedding 来源**：用平台已有模型渠道自产 embedding（零新增外部依赖，推荐） vs 接专用 embedding 服务（质量更稳、多一项外部依赖）。

> 原则：设计层只留「要什么」的取舍；「怎么做」由各阶段计划文给出（与测试域同规）。