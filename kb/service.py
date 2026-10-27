"""知识库维度（kb）服务层：摄入（解析/分块/embedding）+ 混合检索。

Spike-A 范围（``docs/knowledge-platform/spike-design.md`` §2）：

* **摄入**：A 轨 upload（md/docx/html）→ 解析（复用 ``requirement_import.docx_to_tiptap``
  + markdown 直读）→ 结构感知分块 → embedding → 入 ``mc_kb_chunk``。
* **检索**：hybrid = PG FTS（tsvector，关键词/错误码/函数名）+ 向量余弦
  （float[] + numpy）→ RRF 融合 → 带 ``source_ref`` 返回。
* **embedding 定案（2026-10-25 用户拍板）**：**项目制**——每个 KB 在管理页
  单独选 embedding 模型（存 ``mc_kb.embedding_model``，只存模型名）；调用走
  网关 ``/v1/embeddings``（供应商区已配该模型的渠道/key/协议）；网关服务凭证
  （API key）是**部署级**环境变量，不属于项目。

不依赖 LangGraph（那是 Spike-B 的事）；本模块只给 ``kb.*`` 能力面 + MCP 调用。
"""
from __future__ import annotations

import json
import re
import uuid
from hashlib import sha256
from typing import Any

from loguru import logger

from .models import CHUNK_STATUSES

# 不在模块顶层 import db.PostgresClient——那是平台运行时约定（主服务 sys.path
# 含根目录），纯 import（如能力面注册）时未必能解析。照 testing_platform/engine/
# executor.py:241 的模式，在真正用池时局部 import。

# 检索默认参数（spike 调优起点，见 spike-design §2.3 验收）。
DEFAULT_TOP_K = 8
DEFAULT_CHUNK_CHARS = 800  # 结构感知分块的目标字符数；标题边界优先切。
DEFAULT_CHUNK_OVERLAP = 120

# mc_kb_doc.status —— 文档生命周期（人读面）。chunk 闸门 candidate|confirmed 在 models。
DOC_STATUSES = ("draft", "active", "archived")


# ── 分块 ────────────────────────────────────────────────────────
def chunk_text(text: str, *, size: int = DEFAULT_CHUNK_CHARS, overlap: int = DEFAULT_CHUNK_OVERLAP) -> list[str]:
    """结构感知分块：按段落边界切，目标 ``size`` 字符、``overlap`` 重叠。

    spike 起步用字符级 + 段落边界（不引 langchain-text-splitters，先零依赖）；
    调优阶段再换 MarkdownHeaderTextSplitter / 语义切。空串返回空列表。
    """
    if not text or not text.strip():
        return []
    paragraphs = [p for p in re.split(r"\n\s*\n", text) if p.strip()]
    chunks: list[str] = []
    buf: list[str] = []
    buf_len = 0
    for para in paragraphs:
        plen = len(para)
        if buf_len + plen > size and buf:
            chunks.append("\n\n".join(buf).strip())
            # 重叠：保留尾部若干段
            tail: list[str] = []
            tail_len = 0
            for p in reversed(buf):
                if tail_len + len(p) > overlap:
                    break
                tail.insert(0, p)
                tail_len += len(p)
            buf = tail
            buf_len = tail_len
        buf.append(para)
        buf_len += plen
    if buf:
        chunks.append("\n\n".join(buf).strip())
    return [c for c in chunks if c]


# ── Tiptap/ProseMirror JSON → 纯文本投影（wiki-design.md §2）────────
# 幂等纯函数：只从 content→text 单向派生，永不从 text 反推 content。
# RAG 分块只消费 text，不感知 Tiptap；标题不进 content 顶层（用 doc.title 元数据化）。
# 容错优先：非法结构（None / 非 dict / 缺字段）跳过不抛——编辑器产出的 JSON 可能
# 带未知节点（自定义 mark/node、未来扩展），投影层不能因此炸掉保存。

def _tiptap_inline_text(node: Any) -> str:
    """取一个行内节点的文本（text 叶子 / hardBreak / image 占位 / 递归 content）。"""
    if node is None:
        return ""
    if isinstance(node, str):  # 容错：直接给了裸字符串
        return node
    if not isinstance(node, dict):
        return ""
    ntype = node.get("type")
    if ntype == "text":
        return str(node.get("text") or "")
    if ntype == "hardBreak":
        return "\n"
    if ntype in ("image", "attachment"):
        # 图片/附件 → 占位标记（P0 允许外链图片；二进制噪音不进检索文本）。
        return "[图片]"
    content = node.get("content")
    if isinstance(content, (list, tuple)):
        return "".join(_tiptap_inline_text(c) for c in content)
    return ""


def _tiptap_list_item_texts(item: Any, prefix: str) -> list[str]:
    """列表项 → 行文本：首行加 ``prefix``，后续行（含嵌套子列表）缩进对齐。"""
    blocks = _tiptap_block_texts(item)
    out: list[str] = []
    for i, line in enumerate(blocks):
        out.append((prefix + line) if i == 0 else (" " * len(prefix) + line))
    if not out:
        out.append(prefix.rstrip())
    return out


def _tiptap_block_texts(node: Any) -> list[str]:
    """把块级节点摊平成「行文本列表」（doc 顶层 / 递归都走这里）。"""
    if node is None:
        return []
    if isinstance(node, str):
        return [node] if node.strip() else []
    if isinstance(node, (list, tuple)):
        out: list[str] = []
        for child in node:
            out.extend(_tiptap_block_texts(child))
        return out
    if not isinstance(node, dict):
        return []
    ntype = node.get("type")
    content = node.get("content")

    if ntype == "doc":
        return _tiptap_block_texts(content)

    if ntype in ("paragraph", "heading"):
        # heading 不加 "#" / "##" 前缀——是否保留标题层级由分块器决定（§8 开放问题 4），
        # 投影层只给纯文本行，标题语义靠块边界体现。
        return [_tiptap_inline_text(node)]

    if ntype == "codeBlock":
        # 代码块：原文拼接（不加 ``` 围栏——围栏符号会污染检索关键词）。
        return ["".join(_tiptap_inline_text(c) for c in (content or []))]

    if ntype == "blockquote":
        return _tiptap_block_texts(content)

    if ntype in ("bulletList", "orderedList"):
        attrs = node.get("attrs") if isinstance(node.get("attrs"), dict) else {}
        start = int((attrs or {}).get("start") or 1)
        out: list[str] = []
        for i, item in enumerate(content or []):
            prefix = "- " if ntype == "bulletList" else f"{start + i}. "
            out.extend(_tiptap_list_item_texts(item, prefix))
        return out

    if ntype == "table":
        lines: list[str] = []
        for row in content or []:
            if not isinstance(row, dict):
                continue
            cells: list[str] = []
            for cell in row.get("content") or []:
                # 单元格内可能有多段；拼成一行，空格分隔。
                cell_text = " ".join(_tiptap_block_texts(cell)).strip()
                if cell_text:
                    cells.append(cell_text)
            if cells:
                lines.append(" | ".join(cells))
        return lines

    if ntype in ("horizontalRule", "tableRow", "tableCell", "tableHeader", "listItem"):
        return _tiptap_block_texts(content)

    if ntype in ("image", "attachment"):
        return ["[图片]"]

    # 未知块类型：有 content 就继续下钻（前向兼容），否则当空行丢弃。
    if isinstance(content, (list, tuple)):
        return _tiptap_block_texts(content)
    if ntype is None and node.get("text") is not None:  # 无 type 的文本叶子兜底
        return [str(node.get("text"))]
    return []


def tiptap_json_to_text(node: Any) -> str:
    """Tiptap/ProseMirror 文档 JSON → 纯文本投影（幂等纯函数，容错不抛）。

    - ``doc`` 顶层递归展平；``paragraph`` / ``heading`` 各占一行；
    - ``table`` 按行拼接、单元格用 ``" | "`` 分隔（同 docx→text 口径）；
    - ``codeBlock`` 原文拼接；
    - ``bulletList`` / ``orderedList`` 项加 ``"- "`` / ``"N. "`` 前缀；
    - ``image`` / ``attachment`` → ``[图片]``（二进制不进检索文本）；
    - 非法结构（None / 非 dict / 缺 content）跳过不抛。

    空行过滤：连续空段不产生空白行（避免污染分块器与检索）。
    """
    lines = _tiptap_block_texts(node)
    return "\n".join(ln for ln in lines if ln and ln.strip())


# ── embedding（项目制，2026-10-25 定案）────────────────────────────
# 完全项目制：每个 KB 存自己的 embedding_model（模型名）+ embedding_api_key
# （平台 API key）。base_url 默认本机网关（http://127.0.0.1:8001/v1），不属项目。
# 调用走网关 /v1/embeddings → 限流/计费/请求日志/候选回退/账号冻结全复用主链路。
# 首次调用自动回填 mc_kb.embedding_dim。换模型时 update_embedding_config 清 dim。
_EMBED_BATCH = 64  # 单次请求最多几条文本（端点常有上限，分批稳）。
_GATEWAY_BASE = "http://127.0.0.1:8001/v1"  # 本机网关；可被 KB_GATEWAY_BASE 覆盖


def _gateway_endpoint() -> str:
    """网关 /v1/embeddings 端点。base_url 是部署级（本机网关），不属项目。"""
    import os

    base = (os.getenv("KB_GATEWAY_BASE") or _GATEWAY_BASE).rstrip("/")
    return base + "/embeddings"


async def _kb_embedding_creds(kb_id: str) -> tuple[str, str]:
    """读项目级 embedding 配置；KB 不存在/未配模型/未配 key → 明确报错。"""
    from db import PostgresClient

    if PostgresClient.pool is None:
        raise RuntimeError("PG pool 未初始化")
    async with PostgresClient.pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT k.embedding_model, k.embedding_api_key_id, a.key "
            "FROM mc_kb k "
            "LEFT JOIN api_keys a ON k.embedding_api_key_id = a.id "
            "WHERE k.id = $1",
            kb_id,
        )
    if row is None:
        raise RuntimeError(f"知识库不存在: {kb_id}")
    model = (row["embedding_model"] or "").strip()
    key = row["key"] or ""
    if not model:
        raise RuntimeError(
            f"知识库 {kb_id} 未配置 embedding 模型：在 KB 设置页选择"
            "（前提：供应商区已有 output_modalities 含 embedding 的模型）。"
        )
    if not key:
        raise RuntimeError(f"知识库 {kb_id} 未配置 API key：在 KB 设置页填入平台 API key。")
    return model, key


async def _save_embedding_dim(kb_id: str, dim: int) -> None:
    """首次调用回填维度（仅当 NULL；换模型时由配置方法清 NULL 再自动学习）。"""
    from db import PostgresClient

    if PostgresClient.pool is None:
        return
    async with PostgresClient.pool.acquire() as conn:
        await conn.execute(
            "UPDATE mc_kb SET embedding_dim = $2, updated_at = now() "
            "WHERE id = $1 AND embedding_dim IS NULL",
            kb_id, dim,
        )


async def _embed_batch(texts: list[str], endpoint: str, api_key: str, model: str) -> list[list[float]]:
    """一次 POST 网关 /embeddings（OpenAI 兼容），返回与 texts 等长的向量列表。"""
    import asyncio

    import aiohttp

    from providers.base import make_insecure_connector

    body = {"model": model, "input": texts}
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    timeout = aiohttp.ClientTimeout(total=60)
    last_err: Exception | None = None
    for attempt in range(3):  # 瞬时失败退避重试 2 次
        try:
            async with aiohttp.ClientSession(timeout=timeout, connector=make_insecure_connector()) as sess:
                async with sess.post(endpoint, json=body, headers=headers) as resp:
                    if resp.status != 200:
                        txt = (await resp.text())[:300]
                        raise RuntimeError(f"embeddings HTTP {resp.status}: {txt}")
                    data = await resp.json()
            items = data.get("data") or []
            if len(items) != len(texts):
                raise RuntimeError(f"embeddings 返回 {len(items)} 条，期望 {len(texts)}")
            # 按 index 对齐（多数端点已有序，稳妥起见按 index 排）。
            ordered = sorted(items, key=lambda x: x.get("index", 0))
            return [it["embedding"] for it in ordered]
        except (aiohttp.ClientError, asyncio.TimeoutError, RuntimeError) as exc:
            last_err = exc
            if attempt < 2:
                await asyncio.sleep(0.5 * (2 ** attempt))
    raise RuntimeError(f"embedding 调用失败（重试 3 次）：{last_err}")


async def embed_for_kb(kb_id: str, texts: list[str]) -> tuple[list[list[float]], str]:
    """按 KB 的项目级 embedding 配置算向量（ingest/search 都走这里）。

    返回 ``(vectors, model)``——model 供 chunk.model 记录（换模型后可检出旧向量）。
    首次成功自动回填 ``mc_kb.embedding_dim``。未配置模型/key → 明确报错。
    """
    if not texts:
        return [], ""
    model, api_key = await _kb_embedding_creds(kb_id)
    endpoint = _gateway_endpoint()
    out: list[list[float]] = []
    for i in range(0, len(texts), _EMBED_BATCH):
        out.extend(await _embed_batch(texts[i : i + _EMBED_BATCH], endpoint, api_key, model))
    if out and out[0]:
        await _save_embedding_dim(kb_id, len(out[0]))
    return out, model


# ── 摄入 ────────────────────────────────────────────────────────
async def ingest_doc(kb_id: str, doc_id: str, text: str, *, source_id: str | None = None,
                     status: str = "candidate", replace: bool = False) -> int:
    """把一份文档的纯文本切块、向量化、入 ``mc_kb_chunk``。返回写入条数。

    embedding 模型取该 KB 的项目级配置（``embed_for_kb``）。
    ``status='candidate'`` 默认——agent 写回必须过闸（人审升 confirmed 才进检索池）；
    人工上传可直接 ``status='confirmed'``。

    ``replace=True`` 时在**同一连接**里先删该 doc 的旧 chunk 再写新——更新文本
    时调用（``kb.doc.update`` 传新 text），避免删/写跨连接让中间态暴露。
    """
    chunks = chunk_text(text)
    if not chunks:
        return 0
    vectors, model = await embed_for_kb(kb_id, chunks)
    if len(vectors) != len(chunks):
        raise RuntimeError(f"embedding 数量不匹配：{len(vectors)} != {len(chunks)}")
    from db import PostgresClient

    pool = PostgresClient.pool
    if pool is None:
        raise RuntimeError("PG pool 未初始化")
    async with pool.acquire() as conn:
        if replace:
            await conn.execute("DELETE FROM mc_kb_chunk WHERE doc_id = $1", doc_id)
        for i, (chunk, vec) in enumerate(zip(chunks, vectors)):
            # tsvector 用 simple 配置（中文切词后置调优）；float[] 直接传 list。
            # created_at/updated_at 必须显式给 now()——Tortoise 建这两列是 NOT NULL
            # 无 DEFAULT（auto_now_add 是 Python 层，裸 SQL INSERT 不会自动填）。
            await conn.execute(
                """
                INSERT INTO mc_kb_chunk (id, kb_id, doc_id, source_id, chunk_index, text, embedding, tokens, model, status, created_at, updated_at)
                VALUES (gen_random_uuid(), $1, $2, $3, $4, $5, $6, to_tsvector('simple', $5), $7, $8, now(), now())
                """,
                kb_id, doc_id, source_id, i, chunk, vec, model, status,
            )
    logger.info("[kb] ingest doc={} chunks={} model={} replace={}", doc_id, len(chunks), model, replace)
    return len(chunks)


# ── 混合检索 ────────────────────────────────────────────────────
async def search(kb_id: str, q: str, *, top_k: int = DEFAULT_TOP_K) -> list[dict[str, Any]]:
    """hybrid 检索：FTS（关键词）+ 向量余弦（语义）→ RRF 融合。

    只返回 ``status='confirmed'`` 的 chunk（candidate 不进检索池，见闸门）。
    每条带 ``source_ref``（doc_id + chunk_index）与 ``signals``（两路排名/相似度 +
    ``via`` 命中来源，供前端检索可视化——不改动其余返回结构）。
    """
    from db import PostgresClient

    pool = PostgresClient.pool
    if pool is None:
        raise RuntimeError("PG pool 未初始化")
    vecs, _model = await embed_for_kb(kb_id, [q])
    if not vecs:
        raise RuntimeError("embedding 返回空向量")
    q_vec = vecs[0]
    async with pool.acquire() as conn:
        # FTS 路：ts_rank_cd 排序，取 top_k*2 候选。
        fts_rows = await conn.fetch(
            """
            SELECT id, doc_id, chunk_index, text,
                   ts_rank_cd(tokens, plainto_tsquery('simple', $2)) AS score
            FROM mc_kb_chunk
            WHERE kb_id = $1 AND status = 'confirmed' AND tokens @@ plainto_tsquery('simple', $2)
            ORDER BY score DESC LIMIT $3
            """,
            kb_id, q, top_k * 2,
        )
        # 向量路：float[] 无 pgvector 算子 → 拉回候选在 numpy 算余弦。
        # spike 量级（几百~几千 chunk）可接受；上 pgvector 后换内联 SQL（`<=>` /
        # HNSW 索引），此分支退场。
        vec_rows = await conn.fetch(
            """
            SELECT id, doc_id, chunk_index, text, embedding
            FROM mc_kb_chunk
            WHERE kb_id = $1 AND status = 'confirmed' AND embedding IS NOT NULL
            """,
            kb_id,
        )
    scored_vec: list[tuple[float, Any]] = []
    if vec_rows:
        import numpy as np

        q_arr = np.asarray(q_vec, dtype=float)
        q_norm = float(np.linalg.norm(q_arr))
        for r in vec_rows:
            e = np.asarray(r["embedding"], dtype=float)
            if len(e) != len(q_arr):
                continue  # 换过模型的旧向量维度不符，跳过（重建后消失）
            e_norm = float(np.linalg.norm(e))
            if q_norm == 0.0 or e_norm == 0.0:
                continue
            cos = float(np.dot(q_arr, e) / (q_norm * e_norm))
            scored_vec.append((cos, r))
    scored_vec.sort(key=lambda x: -x[0])
    vec_top = scored_vec[: top_k * 2]
    # RRF 融合（k=60，业界默认）。融合前先记下两路各自的排名与相似度——融合后只
    # 剩总分，检索可视化（前端徽标「关键词 #2 / 语义 0.83 / 双路命中」）需要它们。
    rrf_k = 60
    # cid → (1-based 排名, cos)。fts 路无 cos（ts_rank_cd 分值不展示）。
    fts_ranks: dict[str, int] = {str(r["id"]): i + 1 for i, r in enumerate(fts_rows)}
    vec_ranks: dict[str, int] = {str(r["id"]): i + 1 for i, (_, r) in enumerate(vec_top)}
    vec_sims: dict[str, float] = {str(r["id"]): cos for cos, r in vec_top}
    scores: dict[str, dict[str, Any]] = {}
    for rank, r in enumerate(fts_rows):
        cid = str(r["id"])
        scores.setdefault(cid, {"chunk_id": cid, "doc_id": str(r["doc_id"]), "chunk_index": r["chunk_index"],
                                "text": r["text"], "score": 0.0})
        scores[cid]["score"] += 1.0 / (rrf_k + rank + 1)
    for rank, (_, r) in enumerate(vec_top):
        cid = str(r["id"])
        scores.setdefault(cid, {"chunk_id": cid, "doc_id": str(r["doc_id"]), "chunk_index": r["chunk_index"],
                                "text": r["text"], "score": 0.0})
        scores[cid]["score"] += 1.0 / (rrf_k + rank + 1)
    ranked = sorted(scores.values(), key=lambda x: -x["score"])[:top_k]
    for item in ranked:
        cid = item["chunk_id"]
        in_fts = cid in fts_ranks
        in_vec = cid in vec_ranks
        item["signals"] = {
            "fts_rank": fts_ranks.get(cid),   # None = 没进 FTS 路
            "vec_rank": vec_ranks.get(cid),   # None = 没进向量路
            "vec_sim": vec_sims.get(cid),     # 向量余弦（负值/None 表示不在向量路）
            "via": "both" if in_fts and in_vec else ("fts" if in_fts else "vector"),
        }
        item["source_ref"] = {"doc_id": item["doc_id"], "chunk_id": item["chunk_id"],
                              "chunk_index": item["chunk_index"]}
    return ranked


# ── 文档 CRUD（mc_kb_doc）───────────────────────────────────────
# 与 methods.py 同一 idiom：函数内局部 import db.PostgresClient（纯 import 注册
# 时未必能解析）。chunk 计数/检索走内联 SQL（embedding/tokens 列不在 ORM）。

def _pool():
    """取平台 PG 池；未初始化即明确报错（boot 期/测试期防呆）。"""
    from db import PostgresClient

    if PostgresClient.pool is None:
        raise RuntimeError("PG pool 未初始化")
    return PostgresClient.pool


async def _require_kb(conn, kb_id: str) -> dict:
    row = await conn.fetchrow("SELECT id, name FROM mc_kb WHERE id = $1", kb_id)
    if row is None:
        raise LookupError(f"知识库不存在: {kb_id}")
    return dict(row)


async def get_kb(kb_id: str) -> dict | None:
    """KB 详情 + 统计（``kb.get`` 能力面 / 工作台头部统计行用）。

    一条 SQL 三个 count：文档数 / chunk 总数（含 candidate）/ 已向量化
    （status='confirmed'，与检索池口径一致）。不存在返回 None（由方法层翻
    ``MethodNotFoundError``，与 doc CRUD 的 LookupError 分流口径不同）。
    """
    pool = _pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            SELECT k.id, k.code, k.name, k.description, k.visibility, k.status,
                   k.embedding_model, k.embedding_dim, k.embedding_api_key_id,
                   k.version, k.created_at, k.updated_at,
                   (SELECT count(*) FROM mc_kb_doc d WHERE d.kb_id = k.id) AS doc_count,
                   (SELECT count(*) FROM mc_kb_chunk c WHERE c.kb_id = k.id) AS chunk_count,
                   (SELECT count(*) FROM mc_kb_chunk c WHERE c.kb_id = k.id AND c.status = 'confirmed') AS confirmed_count
            FROM mc_kb k WHERE k.id = $1
            """,
            kb_id,
        )
    if row is None:
        return None
    return {**dict(row), "id": str(row["id"])}


def _doc_summary(r) -> dict:
    """mc_kb_doc 行 → JSON 文档（不含 text 全文/content，列表用）。"""
    return {
        "id": str(r["id"]),
        "kb_id": str(r["kb_id"]),
        "source_id": str(r["source_id"]) if r.get("source_id") else None,
        "title": r["title"],
        "folder_id": str(r["folder_id"]) if r.get("folder_id") else None,
        "status": r["status"],
        "text_length": r.get("text_length"),
        "chunk_count": int(r.get("chunk_count") or 0),
        "candidate_count": int(r.get("candidate_count") or 0),
        "confirmed_count": int(r.get("confirmed_count") or 0),
        "version": r.get("version"),
        "created_at": r.get("created_at"),
        "updated_at": r.get("updated_at"),
    }


def _text_hash(text: str | None) -> str:
    """稳定的内容指纹（sha256，UTF-8）。``None`` 与 ``""`` 同 hash——便于空/无差异判等。"""
    return sha256((text or "").encode("utf-8")).hexdigest()


def _json_obj(value: Any) -> dict:
    """JSONB 列 → dict 归一。

    asyncpg 对 JSONB 的返回形态按连接 codec 配置可能是 ``str``（未设 json decoder）
    或 ``dict``（设了），本仓既有代码一律 ``isinstance(x, str)`` 兜底（见 server/db.py
    :3404 / server/admin.py :3515 同型写法）。``content`` 列给前端 Tiptap 必须是对象，
    故读侧统一走这里；非对象/解析失败 → ``{}``（空文档，编辑器自会兜底）。
    """
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except (ValueError, TypeError):
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def _json_for_db(value: Any) -> str:
    """写侧统一：dict/对象 → JSON 字符串（asyncpg jsonb 参数按本仓 idiom 传 str）。"""
    return json.dumps(value if isinstance(value, dict) else {"type": "doc", "content": []})


def _doc_version_summary(r) -> dict:
    """mc_kb_doc_version 行 → 列表用 JSON（不含 content/text 全文，恢复时再取大字段）。"""
    return {
        "id": str(r["id"]),
        "doc_id": str(r["doc_id"]),
        "kb_id": str(r["kb_id"]) if r.get("kb_id") else None,
        "version": r["version"],
        "title": r["title"],
        "text_length": r.get("text_length"),
        "created_by": str(r["created_by"]) if r.get("created_by") else None,
        "created_at": r.get("created_at"),
    }


_DOC_LIST_SELECT = """
    SELECT d.id, d.kb_id, d.source_id, d.title, d.folder_id, d.status, d.version,
           d.created_at, d.updated_at,
           length(coalesce(d.text, '')) AS text_length,
           (SELECT count(*) FROM mc_kb_chunk c WHERE c.doc_id = d.id) AS chunk_count,
           (SELECT count(*) FROM mc_kb_chunk c WHERE c.doc_id = d.id AND c.status = 'candidate') AS candidate_count,
           (SELECT count(*) FROM mc_kb_chunk c WHERE c.doc_id = d.id AND c.status = 'confirmed') AS confirmed_count
    FROM mc_kb_doc d
"""


async def create_doc(
    kb_id: str,
    *,
    title: str | None = None,
    text: str | None = None,
    content: dict | None = None,
    status: str = "draft",
    folder_id: str | None = None,
    source_id: str | None = None,
    created_by: str | None = None,
    chunk_status: str = "confirmed",
) -> dict:
    """写 ``mc_kb_doc`` 一行；有文本则直接分块入库（人工入口默认 confirmed）。

    返回 ``{doc 字段..., chunks, ingest_error?}``。**embedding 未配置等摄入失败
    不回滚文档行**——文档是人读面（先落住），``ingest_error`` 带回给调用方提示，
    配好 embedding 后 ``kb.doc.update`` 同文本重分块即可补 chunk。
    """
    if status not in DOC_STATUSES:
        status = "draft"
    if chunk_status not in CHUNK_STATUSES:
        chunk_status = "confirmed"
    if text is None and content is not None:
        # 建文档带了 Tiptap content 没带 text → 投影派生（与 update 同口径，
        # 建出来即可检索）；text 显式给了就尊重调用方（docx 解析的 text 更准）。
        text = tiptap_json_to_text(content) or None
    pool = _pool()
    async with pool.acquire() as conn:
        await _require_kb(conn, kb_id)
        row = await conn.fetchrow(
            """
            INSERT INTO mc_kb_doc (id, kb_id, source_id, title, content, text, folder_id, status, version, created_by, created_at, updated_at)
            VALUES (gen_random_uuid(), $1, $2, $3, $4::jsonb, $5, $6, $7, 1, $8, now(), now())
            RETURNING id
            """,
            kb_id, source_id, title, json.dumps(content or {"type": "doc", "content": []}),
            text, folder_id, status, created_by,
        )
        doc_id = str(row["id"])
    chunks, ingest_error = await _ingest_quiet(kb_id, doc_id, text or "", source_id=source_id,
                                               status=chunk_status)
    doc = await get_doc(doc_id)
    doc["chunks"] = chunks
    if ingest_error:
        doc["ingest_error"] = ingest_error
    return doc


async def _ingest_quiet(kb_id: str, doc_id: str, text: str, *, source_id: str | None,
                        status: str, replace: bool = False) -> tuple[int, str | None]:
    """分块入库；失败不抛（文档行已落住），返回 ``(chunks, ingest_error)``。

    ``replace=True`` 时 ``ingest_doc`` 先删旧 chunk 再写；embedding 调用在删之前，
    失败则旧 chunk 原样保留（不丢数据）。
    """
    if not (text or "").strip():
        return 0, None
    try:
        return await ingest_doc(kb_id, doc_id, text, source_id=source_id, status=status,
                                replace=replace), None
    except Exception as exc:  # noqa: BLE001 —— embedding 未配置/网关失败都归入 ingest_error
        logger.warning("[kb] ingest doc={} failed: {}", doc_id, exc)
        return 0, str(exc)


async def get_doc(doc_id: str, *, with_text: bool = True) -> dict | None:
    """取单文档（默认带 text 全文与 content）。不存在返回 None。"""
    pool = _pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT d.id, d.kb_id, d.source_id, d.title, d.content, d.text, d.folder_id, d.status,"
            "       d.version, d.created_at, d.updated_at,"
            "       length(coalesce(d.text, '')) AS text_length,"
            "       (SELECT count(*) FROM mc_kb_chunk c WHERE c.doc_id = d.id) AS chunk_count,"
            "       (SELECT count(*) FROM mc_kb_chunk c WHERE c.doc_id = d.id AND c.status = 'candidate') AS candidate_count,"
            "       (SELECT count(*) FROM mc_kb_chunk c WHERE c.doc_id = d.id AND c.status = 'confirmed') AS confirmed_count"
            " FROM mc_kb_doc d WHERE d.id = $1",
            doc_id,
        )
    if row is None:
        return None
    doc = _doc_summary(row)
    doc["content"] = _json_obj(row["content"])
    if with_text:
        doc["text"] = row["text"]
    return doc


async def list_docs(
    kb_id: str,
    *,
    folder_id: str | None = None,
    status: str | None = None,
    q: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> dict:
    """按 KB 列文档（含 chunk 计数）。``folder_id`` **精确匹配**（子树过滤前端做，
    同 bug 目录口径）；``q`` 对 title ILIKE。返回 ``{items, total}``。
    """
    pool = _pool()
    where = ["d.kb_id = $1"]
    args: list[Any] = [kb_id]
    if folder_id:
        args.append(folder_id)
        where.append(f"d.folder_id = ${len(args)}")
    if status:
        args.append(status)
        where.append(f"d.status = ${len(args)}")
    if q:
        args.append(f"%{q}%")
        where.append(f"d.title ILIKE ${len(args)}")
    where_sql = " AND ".join(where)
    limit = max(1, min(int(limit or 50), 200))
    offset = max(0, int(offset or 0))
    args.extend([limit, offset])
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            f"{_DOC_LIST_SELECT} WHERE {where_sql} ORDER BY d.updated_at DESC LIMIT ${len(args) - 1} OFFSET ${len(args)}",
            *args,
        )
        total = await conn.fetchval(f"SELECT count(*) FROM mc_kb_doc d WHERE {where_sql}", *args[:-2])
    return {"items": [_doc_summary(r) for r in rows], "total": int(total or 0)}


async def update_doc(
    doc_id: str,
    *,
    title: str | None = None,
    text: str | None = None,
    content: dict | None = None,
    status: str | None = None,
    folder_id: str | None = None,
    chunk_status: str = "confirmed",
    created_by: str | None = None,
) -> dict:
    """改文档（wiki-design.md §4「保存→检索同步」核心链路）。

    * **content 权威、text 投影**：给了 ``content``（Tiptap JSON）就以
      :func:`tiptap_json_to_text` 派生 text（显式传的 ``text`` 被忽略——两路都收
      只是兼容旧纯文本入口）；只给 ``text`` 则按纯文本保存（content 不动）。
    * **哈希不变不重嵌入**：``_text_hash(new) == _text_hash(old)`` 时只 UPDATE
      元数据（title/status/folder_id…），不碰 chunk、不 bump version、不落快照。
    * **哈希变了才重嵌入**：``_ingest_quiet(replace=True)`` 先删该 doc 旧 chunk
      再分块+嵌入+写新（embedding 失败在删之前抛出 → 旧 chunk 保留，页面可用性
      优先于检索新鲜度）；同时 ``version`` +1 并落一条 ``mc_kb_doc_version`` 快照
      （人工保存链路 chunk 默认 ``confirmed``，同 create 口径）。

    返回更新后的文档（带 chunks/ingest_error）。
    """
    pool = _pool()
    content_given = content is not None
    if content_given:
        # text 参数被忽略：投影只从 content 单向派生（wiki-design §2「单向」）。
        new_text: str | None = tiptap_json_to_text(content)
    elif text is not None:
        new_text = text
    else:
        new_text = None  # 没动内容

    async with pool.acquire() as conn:
        old = await conn.fetchrow(
            "SELECT id, kb_id, text, content, title, version FROM mc_kb_doc WHERE id = $1", doc_id
        )
        if old is None:
            raise LookupError(f"文档不存在: {doc_id}")
        kb_id = str(old["kb_id"])
        text_changed = new_text is not None and _text_hash(new_text) != _text_hash(old["text"])
        sets: list[str] = ["updated_at = now()"]
        args: list[Any] = []
        if title is not None:
            args.append(title)
            sets.append(f"title = ${len(args)}")
        if content_given:
            args.append(json.dumps(content))
            sets.append(f"content = ${len(args)}::jsonb")
        if status is not None:
            if status not in DOC_STATUSES:
                raise ValueError(f"status={status!r} 不在允许集合 {list(DOC_STATUSES)}")
            args.append(status)
            sets.append(f"status = ${len(args)}")
        if folder_id is not None:
            args.append(folder_id or None)
            sets.append(f"folder_id = ${len(args)}")
        if new_text is not None:
            args.append(new_text)
            sets.append(f"text = ${len(args)}")
        if text_changed:
            sets.append("version = version + 1")
        row = await conn.fetchrow(
            f"UPDATE mc_kb_doc SET {', '.join(sets)} WHERE id = ${len(args) + 1} RETURNING version",
            *args, doc_id,
        )
        if row is None:
            raise LookupError(f"文档不存在: {doc_id}")
        new_version = int(row["version"] or 1)
        if text_changed:
            # 快照 = 本次保存后的完整形态（version 与 doc.version 同值，Confluence 语义：
            # 恢复 = 用旧快照重走保存链生成**新** version，不回滚指针）。
            snap_title = title if title is not None else old["title"]
            snap_content = content if content_given else _json_obj(old["content"])
            await conn.execute(
                "INSERT INTO mc_kb_doc_version (id, doc_id, kb_id, version, title, content, text, created_by, created_at) "
                "VALUES (gen_random_uuid(), $1, $2, $3, $4, $5::jsonb, $6, $7, now())",
                doc_id, kb_id, new_version, snap_title,
                _json_for_db(snap_content),
                new_text, created_by,
            )
    chunks, ingest_error = 0, None
    if text_changed:
        if (new_text or "").strip():
            # replace=True：ingest_doc 在同一连接里先删旧 chunk 再写新（embedding
            # 失败则在删之前就抛了，旧 chunk 保留）。
            chunks, ingest_error = await _ingest_quiet(kb_id, doc_id, new_text or "", source_id=None,
                                                       status=chunk_status, replace=True)
        else:
            # 清空文本 → 删掉全部 chunk（不留孤儿）。
            async with pool.acquire() as conn:
                await conn.execute("DELETE FROM mc_kb_chunk WHERE doc_id = $1", doc_id)
    doc = await get_doc(doc_id)
    doc["chunks"] = chunks
    doc["version_changed"] = text_changed
    if ingest_error:
        doc["ingest_error"] = ingest_error
    return doc


async def delete_doc(doc_id: str) -> int:
    """删文档 + 其全部 chunk + 版本快照。返回 1（删了）/0（没这行）。"""
    pool = _pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            deleted = await conn.fetchval("DELETE FROM mc_kb_doc WHERE id = $1 RETURNING id", doc_id)
            if deleted is None:
                return 0
            await conn.execute("DELETE FROM mc_kb_chunk WHERE doc_id = $1", doc_id)
            await conn.execute("DELETE FROM mc_kb_doc_version WHERE doc_id = $1", doc_id)
    logger.info("[kb] delete doc={} (chunks + versions purged)", doc_id)
    return 1


# ── 版本快照（wiki-design.md §4）──────────────────────────────────
async def list_doc_versions(doc_id: str, *, limit: int = 50, offset: int = 0) -> dict:
    """列某 doc 的版本快照（不含 content/text 大字段，列表展示用）。

    按 ``version DESC``（最新在前）；``limit`` 封顶 200、``offset`` 防负。
    """
    pool = _pool()
    limit = max(1, min(int(limit or 50), 200))
    offset = max(0, int(offset or 0))
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT id, doc_id, kb_id, version, title, "
            "       length(coalesce(text, '')) AS text_length, created_by, created_at "
            "FROM mc_kb_doc_version WHERE doc_id = $1 "
            "ORDER BY version DESC LIMIT $2 OFFSET $3",
            doc_id, limit, offset,
        )
        total = await conn.fetchval(
            "SELECT count(*) FROM mc_kb_doc_version WHERE doc_id = $1", doc_id
        )
    return {"items": [_doc_version_summary(r) for r in rows], "total": int(total or 0)}


async def get_doc_version(doc_id: str, version: int) -> dict | None:
    """取某版本快照的全量内容（content + text）——恢复用，不对外注册。"""
    pool = _pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT id, doc_id, kb_id, version, title, content, text, created_by, created_at "
            "FROM mc_kb_doc_version WHERE doc_id = $1 AND version = $2",
            doc_id, int(version),
        )
    if row is None:
        return None
    return {
        "id": str(row["id"]),
        "doc_id": str(row["doc_id"]),
        "kb_id": str(row["kb_id"]) if row.get("kb_id") else None,
        "version": row["version"],
        "title": row["title"],
        "content": _json_obj(row["content"]),
        "text": row["text"],
        "created_by": str(row["created_by"]) if row.get("created_by") else None,
        "created_at": row.get("created_at"),
    }


async def restore_doc_version(
    doc_id: str, version: int, *, chunk_status: str = "confirmed",
    created_by: str | None = None,
) -> dict:
    """恢复到某版本 = 用该快照 content 走一遍保存链路（生成**新** version 快照）。

    语义与 Confluence 一致：恢复不回滚 version 指针（避免 chunk 缓存键/检索口径混乱），
    而是把旧内容当一次新保存——会 ``version + 1``、落一条新快照、按需重嵌入。
    快照不存在 → ``LookupError``。

    通道选择：快照 content 有块 → 走 content（派生 text，编辑态无损恢复）；
    否则（历史上传文档 content={} 仅 text）→ 走 text 通道，**不可**用空 content
    派生空 text（那会把恢复变成清空）。
    """
    snap = await get_doc_version(doc_id, version)
    if snap is None:
        raise LookupError(f"版本不存在: doc {doc_id} v{version}")
    content = snap["content"]
    if isinstance(content, dict) and content.get("content"):
        return await update_doc(
            doc_id,
            title=snap["title"],
            content=content,
            chunk_status=chunk_status,
            created_by=created_by,
        )
    return await update_doc(
        doc_id,
        title=snap["title"],
        text=snap["text"] or "",
        chunk_status=chunk_status,
        created_by=created_by,
    )


# ── chunk 审核闸门（candidate → confirmed / 驳回删除）────────────
async def list_chunks(
    kb_id: str | None = None,
    doc_id: str | None = None,
    *,
    status: str | None = None,
    limit: int = 100,
    offset: int = 0,
) -> dict:
    """列 chunk（按 doc 或 kb；含 status 与所属文档标题，供审核面板展示）。"""
    if not kb_id and not doc_id:
        raise ValueError("kb_id / doc_id 至少给一个")
    pool = _pool()
    where: list[str] = []
    args: list[Any] = []
    if doc_id:
        args.append(doc_id)
        where.append(f"c.doc_id = ${len(args)}")
    if kb_id:
        args.append(kb_id)
        where.append(f"c.kb_id = ${len(args)}")
    if status:
        if status not in CHUNK_STATUSES:
            raise ValueError(f"status={status!r} 不在允许集合 {list(CHUNK_STATUSES)}")
        args.append(status)
        where.append(f"c.status = ${len(args)}")
    where_sql = " AND ".join(where) or "TRUE"
    limit = max(1, min(int(limit or 100), 500))
    offset = max(0, int(offset or 0))
    args.extend([limit, offset])
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            f"""
            SELECT c.id, c.kb_id, c.doc_id, c.chunk_index, c.text, c.model, c.status, c.created_at,
                   d.title AS doc_title
            FROM mc_kb_chunk c LEFT JOIN mc_kb_doc d ON d.id = c.doc_id
            WHERE {where_sql}
            ORDER BY c.created_at DESC, c.doc_id, c.chunk_index
            LIMIT ${len(args) - 1} OFFSET ${len(args)}
            """,
            *args,
        )
        total = await conn.fetchval(
            f"SELECT count(*) FROM mc_kb_chunk c WHERE {where_sql}", *args[:-2]
        )
    items = [
        {
            "id": str(r["id"]),
            "kb_id": str(r["kb_id"]),
            "doc_id": str(r["doc_id"]) if r["doc_id"] else None,
            "doc_title": r["doc_title"],
            "chunk_index": r["chunk_index"],
            "text": r["text"],
            "model": r["model"],
            "status": r["status"],
            "created_at": r["created_at"],
        }
        for r in rows
    ]
    return {"items": items, "total": int(total or 0)}


async def review_chunks(
    chunk_ids: list[str],
    action: str,
    *,
    doc_id: str | None = None,
    kb_id: str | None = None,
) -> dict:
    """批量审 chunk：``confirm`` 升 confirmed / ``reject`` 删。只动 **candidate**。

    ``chunk_ids`` 可空但 ``doc_id``（该 doc 全部 candidate）必给其一；返回
    ``{confirmed|deleted: n}``。
    """
    if action not in ("confirm", "reject"):
        raise ValueError(f"action={action!r} 只支持 confirm|reject")
    if not chunk_ids and not doc_id and not kb_id:
        raise ValueError("chunk_ids / doc_id / kb_id 至少给一个")
    pool = _pool()
    where = ["status = 'candidate'"]
    args: list[Any] = []
    if chunk_ids:
        try:
            uuids = [uuid.UUID(str(c)) for c in chunk_ids]
        except (ValueError, TypeError, AttributeError) as exc:
            raise ValueError(f"chunk_ids 含非法 UUID: {exc}") from exc
        args.append(uuids)
        where.append(f"id = ANY(${len(args)}::uuid[])")
    if doc_id:
        args.append(doc_id)
        where.append(f"doc_id = ${len(args)}")
    if kb_id:
        args.append(kb_id)
        where.append(f"kb_id = ${len(args)}")
    where_sql = " AND ".join(where)
    async with pool.acquire() as conn:
        if action == "confirm":
            # CTE 包数据修改 + count（``RETURNING count(*)`` 不是便携写法；CTE 稳）。
            n = await conn.fetchval(
                f"WITH aff AS (UPDATE mc_kb_chunk SET status = 'confirmed', updated_at = now() "
                f"WHERE {where_sql} RETURNING 1) SELECT count(*) FROM aff",
                *args,
            )
        else:
            n = await conn.fetchval(
                f"WITH aff AS (DELETE FROM mc_kb_chunk WHERE {where_sql} RETURNING 1) "
                f"SELECT count(*) FROM aff",
                *args,
            )
    return {("confirmed" if action == "confirm" else "deleted"): int(n or 0)}


# ── KB 目录（复用 mc_test_catalog，type='kb'，project_id 存 kb_id）──
# catalog 服务用 Tortoise（TestCatalog），树逻辑照用：父同 type 校验、防循环、
# 删目录级联 + 实体归根（assets.delete_catalog 的 kb 分支置 mc_kb_doc.folder_id=NULL）。
_UNSET: Any = object()  # 区分「没传 parent_id」与「传 null 归根」


async def list_folders(kb_id: str) -> list[dict]:
    from testing_platform.assets.service import list_catalogs

    rows = await list_catalogs(kb_id, "kb")
    return [_folder_document(r) for r in rows]


async def create_folder(kb_id: str, name: str, parent_id: str | None = None) -> dict:
    from testing_platform.assets.service import create_catalog

    folder = await create_catalog(project_id=kb_id, type="kb", name=name, parent_id=parent_id)
    return _folder_document(folder)


async def update_folder(folder_id: str, *, name: str | None = None,
                        parent_id: Any = _UNSET, order: int | None = None) -> dict:
    """改 KB 目录。``parent_id`` 用哨兵区分「没传」（_UNSET=不动）与「传 null」（归根）。"""
    from testing_platform.assets.service import update_catalog

    kwargs: dict[str, Any] = {}
    if name is not None:
        kwargs["name"] = name
    if parent_id is not _UNSET:
        kwargs["parent_id"] = parent_id
    if order is not None:
        kwargs["order"] = int(order)
    folder = await update_catalog(folder_id, **kwargs)
    return _folder_document(folder)


async def delete_folder(folder_id: str) -> int:
    from testing_platform.assets.service import delete_catalog

    return await delete_catalog(folder_id)


def _folder_document(folder: Any) -> dict:
    """TestCatalog 行（type=kb）→ JSON 文档（同 testing 的 _catalog_document）。"""
    return {
        "id": str(folder.id),
        "kb_id": str(folder.project_id),  # 复用列：type=kb 时 project_id 即 kb_id
        "type": folder.type,
        "parent_id": str(folder.parent_id) if folder.parent_id else None,
        "name": folder.name,
        "order": folder.order,
        "created_at": folder.created_at,
        "updated_at": folder.updated_at,
    }


__all__ = ["chunk_text", "embed_for_kb", "ingest_doc", "search",
           "tiptap_json_to_text",
           "create_doc", "get_doc", "list_docs", "update_doc", "delete_doc",
           "list_doc_versions", "get_doc_version", "restore_doc_version",
           "list_chunks", "review_chunks", "list_folders", "create_folder",
           "update_folder", "delete_folder",
           "DEFAULT_TOP_K", "DEFAULT_CHUNK_CHARS", "DEFAULT_CHUNK_OVERLAP"]
