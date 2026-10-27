# 知识库维度（Knowledge Platform）

面向团队的**知识库维度**——与「测试」维度平级的项目维度，服务多个干活的 agent
（需求评审 / 测试用例生成 / 代码开发），并回答 agent 记忆库与知识库的分界。

## 文档

| 文档 | 内容 |
|---|---|
| [`research.md`](./research.md) | **调研（2026-10-24）**：业界对标（Onyx/RAGFlow/Dify/Mem0/GraphRAG/STORM）、LangGraph 模式落点、Memory vs KB 分界、维度骨架、RAG 检索选型、分期 |

## 一句话

```
知识库 KB  = 团队级知识容器（人读 wiki 页面 + agent 读 RAG 检索，同一份语料）
记忆 Memory = agent 私有操作记忆（已存在：文件式 L1/L2/L3 + ClickHouse 归档）——不并入 KB
桥接      = 沉淀闸门（记忆 → candidate → 人审 → confirmed 进检索池）
```

## 关键结论

1. **不引入 LangGraph 运行时**——`agent/agent_loop.py` 覆盖 agentic RAG，`agent/workflow.py` 覆盖确定性摄取流水线。
2. **RAG 层净新建**：`pgvector` + hybrid（FTS+向量+RRF）+ 平台 AI 配置新增 `embedding` 用途。
3. **复用测试域骨架**：项目容器 / A-B 轨源适配器 / 目录树 / Tiptap 页面 / 能力面 + MCP。
4. **agent 写回必须过闸**（candidate → 人审 → confirmed），防检索池污染。