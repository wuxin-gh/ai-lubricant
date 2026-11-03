"""Wiki 维度（kb 包）服务层：页面 CRUD + AI 属性生成 + 两段式 pgvector 检索。

一次到位重做（2026-10-31）：

* **绑项目**（``project_id``），无容器（``mc_kb``）/无目录树。一个项目一份 wiki。
* **状态机沿用**：draft ⇄ checking（查稿）→ 发布 generating（异步向量）→ published
  （进检索池）→ archived。保存是保存，发布跟着版本走（每次发布落快照）。
* **AI 属性独立按钮**（与保存/发布解耦）：``enrich_doc`` 经主链路
  ``main.dispatch_entry('/v1/chat/completions')`` 一次性生成
  {summary, tags, keywords, function_points, ownership}，写回后合成
  ``ai_tsvector`` + 算 ``summary_embedding``（doc 级锚向量）。
* **检索两段式**：Stage A（元数据索引 + 锚向量 HNSW 圈 ≤N 篇）→ Stage B（候选篇内
  chunk HNSW + FTS → RRF）。向量列 ``halfvec(2048)``，走 HNSW，不再拉全量算余弦。

embedding / AI 配置**项目级**（``mc_projects.wiki_*`` 列）；调用走本机网关。
"""
from __future__ import annotations

import asyncio
import json
import re
from hashlib import sha256
from typing import Any

from loguru import logger

from .models import WIKI_EMBEDDING_DIM, AI_STATUSES

# 不在模块顶层 import db.PostgresClient——那是平台运行时约定（主服务 sys.path
# 含根目录），纯 import（如能力面注册）时未必能解析。用到时局部 import。

DEFAULT_TOP_K = 8
DEFAULT_CHUNK_CHARS = 800
DEFAULT_CHUNK_OVERLAP = 120
#: Stage A 圈出的候选篇数硬上界（Stage B 只在这 ≤N 篇内精排）。
STAGE_A_LIMIT = 50
#: RRF 融合常数（业界默认 60）。
RRF_K = 60

# mc_wiki_doc.status —— 页面生命周期（人读面 + 检索池闸门）。
#   draft 草稿 / checking 查稿 / generating 向量生成中 / published 生效 / archived 归档。
#   active = 兼容别名（≈published，旧数据迁移用）。
DOC_STATUSES = ("draft", "checking", "generating", "published", "active", "archived")
PUBLISHED_STATUSES = ("published", "active")
EDITABLE_STATUSES = ("draft", "checking")
REVIEW_NEEDED = "review_needed"
#: 版本作用域：doc 挂的 mc_version 处于这些状态时命中检索池（released=全局，active=当前）。
SCOPE_VERSION_STATUSES = ("active", "released")


# ── 纯文本投影（幂等，与 Tiptap 无关；RAG 只消费 text）────────────────
def chunk_text(text: str, *, size: int = DEFAULT_CHUNK_CHARS,
               overlap: int = DEFAULT_CHUNK_OVERLAP) -> list[str]:
    """结构感知分块：按段落边界切，目标 ``size`` 字符、``overlap`` 重叠。空串返回空列表。"""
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


def _tiptap_inline_text(node: Any) -> str:
    """取行内节点文本（text 叶子 / hardBreak / image 占位 / 递归 content）。容错不抛。"""
    if node is None:
        return ""
    if isinstance(node, str):
        return node
    if not isinstance(node, dict):
        return ""
    ntype = node.get("type")
    if ntype == "text":
        return str(node.get("text") or "")
    if ntype == "hardBreak":
        return "\n"
    if ntype in ("image", "attachment"):
        return "[图片]"
    content = node.get("content")
    if isinstance(content, (list, tuple)):
        return "".join(_tiptap_inline_text(c) for c in content)
    return ""


def _tiptap_list_item_texts(item: Any, prefix: str) -> list[str]:
    """列表项 → 行文本：首行加 ``prefix``，续行缩进对齐。"""
    blocks = _tiptap_block_texts(item)
    out: list[str] = []
    for i, line in enumerate(blocks):
        out.append((prefix + line) if i == 0 else (" " * len(prefix) + line))
    if not out:
        out.append(prefix.rstrip())
    return out


def _tiptap_block_texts(node: Any) -> list[str]:
    """块级节点摊平成行文本列表（doc 顶层 / 递归都走这里）。"""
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
        return [_tiptap_inline_text(node)]
    if ntype == "codeBlock":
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
    if isinstance(content, (list, tuple)):
        return _tiptap_block_texts(content)
    if ntype is None and node.get("text") is not None:
        return [str(node.get("text"))]
    return []


def tiptap_json_to_text(node: Any) -> str:
    """Tiptap/ProseMirror 文档 JSON → 纯文本投影（幂等纯函数，容错不抛）。"""
    lines = _tiptap_block_texts(node)
    return "\n".join(ln for ln in lines if ln and ln.strip())


# ── helpers ──────────────────────────────────────────────────────
def _pool():
    from db import PostgresClient

    if PostgresClient.pool is None:
        raise RuntimeError("PG pool 未初始化")
    return PostgresClient.pool


#: 向量列是否存在（pgvector 不可用时为 False）。模块级缓存：每进程探测一次。
_VECTOR_COLS_READY: bool | None = None


async def vector_ready(conn=None) -> bool:
    """探测 ``mc_wiki_doc.summary_embedding`` 列是否存在（= pgvector 可用）。

    缺 pgvector 时该列不会建（见 ``kb/models.py ensure_wiki_columns``），此时检索/写入
    自动降级为纯文字路径。结果缓存到模块级 ``_VECTOR_COLS_READY``。
    """
    global _VECTOR_COLS_READY
    if _VECTOR_COLS_READY is not None:
        return _VECTOR_COLS_READY
    pool = _pool()
    async with pool.acquire() as c:
        row = await c.fetchval(
            "SELECT count(*) FROM information_schema.columns "
            "WHERE table_name = 'mc_wiki_doc' AND column_name = 'summary_embedding'"
        )
    _VECTOR_COLS_READY = bool(row)
    return _VECTOR_COLS_READY


def _has_vec_expr(ready: bool) -> str:
    """``has_summary_embedding`` 选列表达式：有列就查，没列给 constant false。"""
    return "(d.summary_embedding IS NOT NULL)" if ready else "false"


def _text_hash(text: str | None) -> str:
    """稳定内容指纹（sha256）。``None`` 与 ``""`` 同 hash。"""
    return sha256((text or "").encode("utf-8")).hexdigest()


def _chunk_hash(text: str | None) -> str:
    """chunk 内容哈希（增量重嵌入判等）。"""
    return sha256((text or "").encode("utf-8")).hexdigest()


def _json_obj(value: Any) -> dict:
    """JSONB 列 → dict 归一（asyncpg 返回 str/dict 都可能）。"""
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except (ValueError, TypeError):
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def _json_list(value: Any) -> list:
    """JSONB 列 → list 归一（tags/keywords/function_points）。"""
    if isinstance(value, list):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except (ValueError, TypeError):
            return []
        return parsed if isinstance(parsed, list) else []
    return []


def _json_for_db(value: Any) -> str:
    """写侧统一：对象 → JSON 字符串（asyncpg jsonb 参数传 str）。"""
    return json.dumps(value if isinstance(value, dict) else {"type": "doc", "content": []})


def _list_for_db(value: Any) -> str:
    """列表 → JSON 字符串（jsonb 数组）。"""
    return json.dumps(value if isinstance(value, list) else [])


def _vec_literal(vec: Any) -> str:
    """向量 → pgvector 文本字面量 ``[a,b,c]``（配合 ``$n::halfvec(dim)`` 参数）。"""
    return "[" + ",".join(repr(float(x)) for x in vec) + "]"


# ── 项目级 embedding / AI 配置（mc_projects.wiki_*）────────────────
def _gateway_base() -> str:
    import os

    return (os.getenv("KB_GATEWAY_BASE") or "http://127.0.0.1:8001/v1").rstrip("/")


async def _project_config(conn, project_id: str) -> dict:
    """读项目级 wiki 配置（embedding + AI chat 模型 + 各自 API key 明文）。"""
    row = await conn.fetchrow(
        """
        SELECT p.id, p.wiki_embedding_model, p.wiki_embedding_api_key_id,
               p.wiki_ai_model, p.wiki_ai_api_key_id,
               ke.key AS embed_key, ka.key AS ai_key
        FROM mc_projects p
        LEFT JOIN api_keys ke ON p.wiki_embedding_api_key_id = ke.id
        LEFT JOIN api_keys ka ON p.wiki_ai_api_key_id = ka.id
        WHERE p.id = $1
        """,
        project_id,
    )
    if row is None:
        raise LookupError(f"项目不存在: {project_id}")
    return dict(row)


def _require_embed_creds(cfg: dict) -> tuple[str, str]:
    model = (cfg.get("wiki_embedding_model") or "").strip()
    key = cfg.get("embed_key") or ""
    if not model:
        raise RuntimeError("项目未配置 wiki embedding 模型：在项目设置选择（须为 output_modalities 含 embedding 的模型）")
    if not key:
        raise RuntimeError("项目未配置 wiki embedding API key")
    return model, key


def _require_ai_creds(cfg: dict) -> tuple[str, str]:
    model = (cfg.get("wiki_ai_model") or "").strip()
    key = cfg.get("ai_key") or ""
    if not model or not key:
        raise RuntimeError("项目未配置 wiki AI 模型/API key（用于生成页面属性）")
    return model, key


# ── embedding（走网关 /v1/embeddings）─────────────────────────────
_EMBED_BATCH = 64


async def _embed_batch(texts: list[str], api_key: str, model: str) -> list[list[float]]:
    """一次 POST 网关 /embeddings（OpenAI 兼容），返回与 texts 等长的向量列表。"""
    import aiohttp

    from providers.base import make_insecure_connector

    endpoint = _gateway_base() + "/embeddings"
    body = {"model": model, "input": texts}
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    timeout = aiohttp.ClientTimeout(total=60)
    last_err: Exception | None = None
    for attempt in range(3):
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
            ordered = sorted(items, key=lambda x: x.get("index", 0))
            return [it["embedding"] for it in ordered]
        except (aiohttp.ClientError, asyncio.TimeoutError, RuntimeError) as exc:
            last_err = exc
            if attempt < 2:
                await asyncio.sleep(0.5 * (2 ** attempt))
    raise RuntimeError(f"embedding 调用失败（重试 3 次）：{last_err}")


async def embed_for_project(project_id: str, texts: list[str]) -> tuple[list[list[float]], str]:
    """按项目级配置算向量（ingest/search/enrich 共用）。返回 ``(vectors, model)``。"""
    if not texts:
        return [], ""
    pool = _pool()
    async with pool.acquire() as conn:
        cfg = await _project_config(conn, project_id)
    model, api_key = _require_embed_creds(cfg)
    out: list[list[float]] = []
    for i in range(0, len(texts), _EMBED_BATCH):
        out.extend(await _embed_batch(texts[i: i + _EMBED_BATCH], api_key, model))
    return out, model


# ── AI 一次性对话（走主链路 dispatch_entry，同进程直连）────────────
_AI_SYSTEM = """\
You are a knowledge-base librarian. Given one wiki page's text, output ONE strict
JSON object with exactly these keys:
  "summary": one Chinese sentence (<=60 chars) capturing the page's main point;
  "tags": 2-6 short Chinese business tags (array of strings);
  "keywords": 3-10 search terms incl. exact identifiers/error codes (array of strings);
  "function_points": 1-6 Chinese feature/function names the page concerns (array of strings);
  "ownership": the owning module/team in Chinese (single string, may be empty).
Return ONLY the JSON object, no prose, no code fence."""


async def _ai_chat_json(project_id: str, user_prompt: str, *, max_tokens: int = 700) -> dict:
    """经主链路一次性非流式生成 JSON 对象（严格 JSON 契约，失败抛异常）。

    解析复用 ``testing_platform.generation.reviewer.extract_json_object``（容 ```json
    围栏 + 花括号兜底）。
    """
    from testing_platform.generation.reviewer import extract_json_object

    pool = _pool()
    async with pool.acquire() as conn:
        cfg = await _project_config(conn, project_id)
    model, api_key = _require_ai_creds(cfg)

    import config as _config_mod
    import main as _main

    body = {
        "model": model,
        "messages": [
            {"role": "system", "content": _AI_SYSTEM},
            {"role": "user", "content": user_prompt},
        ],
        "stream": False,
        "max_tokens": max_tokens,
    }
    provider_whitelist, provider_blacklist = await _config_mod.Config.get_api_key_provider_filter(api_key)
    dispatch = await _main.dispatch_entry(
        endpoint="/v1/chat/completions",
        body=body,
        headers=None,
        api_key=api_key,
        api_key_name="wiki-enrich",
        provider_whitelist=provider_whitelist,
        provider_blacklist=provider_blacklist,
        request_protocol="openai",
        chat_method="chat",
        client_type="wiki-enrich",
    )
    result = await _main._collect_non_stream_result(dispatch["generator"])
    text = ""
    if isinstance(result, dict):
        choices = result.get("choices") or []
        if choices:
            text = ((choices[0].get("message") or {}).get("content")) or ""
    obj = extract_json_object(text)
    if not obj:
        raise RuntimeError(f"AI 未返回合法 JSON（原文前 200 字：{text[:200]!r}）")
    return obj


def _norm_str_list(value: Any, *, cap: int) -> list[str]:
    """AI 返回的列表归一：接受 list / 逗号串；去空、去长、限量。"""
    if value is None:
        return []
    if isinstance(value, str):
        parts = re.split(r"[,，\n]+", value)
    elif isinstance(value, (list, tuple)):
        parts = [str(v) for v in value]
    else:
        parts = [str(value)]
    out: list[str] = []
    for p in parts:
        p = p.strip().strip("#").strip()
        if p and p not in out:
            out.append(p[:64])
        if len(out) >= cap:
            break
    return out


# ── 摄入（切块 + 向量 + tsvector → mc_wiki_chunk）──────────────────
async def ingest_doc(project_id: str, doc_id: str, text: str, *, replace: bool = False,
                     model_hint: str = "") -> int:
    """把文档纯文本切块、向量化、入 ``mc_wiki_chunk``。返回写入条数。

    ``replace=True`` 时先删该 doc 旧 chunk 再写（embedding 在删之前调，失败则旧 chunk 保留）。
    缺 pgvector 时降级为**只写文字块**（text/hash/tokens，embedding 留 NULL）——
    文字检索（FTS）仍可用，语义检索不可用。
    """
    chunks = chunk_text(text)
    if not chunks:
        return 0
    has_vec = await vector_ready()
    vectors: list[list[float]] = []
    model = ""
    if has_vec:
        vectors, model = await embed_for_project(project_id, chunks)
        if len(vectors) != len(chunks):
            raise RuntimeError(f"embedding 数量不匹配：{len(vectors)} != {len(chunks)}")
    pool = _pool()
    async with pool.acquire() as conn:
        if replace:
            await conn.execute("DELETE FROM mc_wiki_chunk WHERE doc_id = $1", doc_id)
        for i, chunk in enumerate(chunks):
            if has_vec:
                await conn.execute(
                    """
                    INSERT INTO mc_wiki_chunk
                        (id, doc_id, project_id, chunk_index, text, hash, embedding, tokens, model, created_at, updated_at)
                    VALUES
                        (gen_random_uuid(), $1, $2, $3, $4, $5, $6::halfvec(%d), to_tsvector('simple', $4), $7, now(), now())
                    ON CONFLICT (doc_id, chunk_index) DO UPDATE
                        SET text = EXCLUDED.text, hash = EXCLUDED.hash, embedding = EXCLUDED.embedding,
                            tokens = EXCLUDED.tokens, model = EXCLUDED.model, updated_at = now()
                    """ % WIKI_EMBEDDING_DIM,
                    doc_id, project_id, i, chunk, _chunk_hash(chunk), _vec_literal(vectors[i]), model,
                )
            else:
                # 无 pgvector：只写文字块（embedding 列不存在，不写）。
                await conn.execute(
                    """
                    INSERT INTO mc_wiki_chunk
                        (id, doc_id, project_id, chunk_index, text, hash, tokens, model, created_at, updated_at)
                    VALUES
                        (gen_random_uuid(), $1, $2, $3, $4, $5, to_tsvector('simple', $4), $6, now(), now())
                    ON CONFLICT (doc_id, chunk_index) DO UPDATE
                        SET text = EXCLUDED.text, hash = EXCLUDED.hash,
                            tokens = EXCLUDED.tokens, model = EXCLUDED.model, updated_at = now()
                    """,
                    doc_id, project_id, i, chunk, _chunk_hash(chunk), "fts-only",
                )
    logger.info("[wiki] ingest doc={} chunks={} model={} replace={} vec={}", doc_id, len(chunks), model, replace, has_vec)
    return len(chunks)


async def _ingest_quiet(project_id: str, doc_id: str, text: str, *, replace: bool = False) -> tuple[int, str | None]:
    """分块入库；失败不抛（文档行已落住），返回 ``(chunks, ingest_error)``。"""
    if not (text or "").strip():
        return 0, None
    try:
        return await ingest_doc(project_id, doc_id, text, replace=replace), None
    except Exception as exc:  # noqa: BLE001
        logger.warning("[wiki] ingest doc={} failed: {}", doc_id, exc)
        return 0, str(exc)


# ── AI 属性生成（独立按钮）────────────────────────────────────────
async def enrich_doc(doc_id: str) -> dict:
    """读页面 text → AI 生成五属性 → 写库 + 合成 ai_tsvector + 算 summary_embedding。

    ``ai_status``：running 中重复调用直接返回（防重）；生成失败置 failed（可重试）。
    """
    pool = _pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT id, project_id, title, text, ai_status FROM mc_wiki_doc WHERE id = $1", doc_id
        )
        if row is None:
            raise LookupError(f"页面不存在: {doc_id}")
        if row["ai_status"] == "running":
            return {"doc_id": doc_id, "ai_status": "running", "skipped": True}
        project_id = str(row["project_id"])
        title = row["title"] or ""
        text = row["text"] or ""
        if not text.strip():
            raise RuntimeError("页面无内容，无法生成属性")
        await conn.execute(
            "UPDATE mc_wiki_doc SET ai_status = 'running', updated_at = now() WHERE id = $1", doc_id
        )
    try:
        prompt = f"Title: {title}\n\nContent:\n{text[:6000]}"
        obj = await _ai_chat_json(project_id, prompt)
        summary = str(obj.get("summary") or "").strip()[:500]
        tags = _norm_str_list(obj.get("tags"), cap=12)
        keywords = _norm_str_list(obj.get("keywords"), cap=24)
        function_points = _norm_str_list(obj.get("function_points"), cap=12)
        ownership = (str(obj.get("ownership") or "").strip() or None)
        return await _write_ai_fields(
            doc_id, project_id, summary=summary, tags=tags, keywords=keywords,
            function_points=function_points, ownership=ownership,
            ai_text_hash=_text_hash(text), status="ready",
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("[wiki] enrich failed doc={}: {}", doc_id, exc)
        async with pool.acquire() as conn:
            await conn.execute(
                "UPDATE mc_wiki_doc SET ai_status = 'failed', ai_error = $2, updated_at = now() "
                "WHERE id = $1",
                doc_id, str(exc)[:1000],
            )
        raise


async def save_ai_fields(doc_id: str, *, summary: str | None = None, tags: Any = None,
                         keywords: Any = None, function_points: Any = None,
                         ownership: str | None = None) -> dict:
    """人就地改 AI 属性：不重跑生成，只重算 embedding/tsvector。

    ``tags``/``keywords``/``function_points`` 传 list（或 None=不动）；``ownership``/
    ``summary`` 传 str 或 None。更新后 ai_status 置 ready（人认可）。
    """
    pool = _pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT id, project_id, title, summary, tags, keywords, function_points, ownership, ai_text_hash "
            "FROM mc_wiki_doc WHERE id = $1", doc_id
        )
        if row is None:
            raise LookupError(f"页面不存在: {doc_id}")
        project_id = str(row["project_id"])
        new_summary = summary if summary is not None else (row["summary"] or "")
        new_tags = _norm_str_list(tags, cap=24) if tags is not None else _json_list(row["tags"])
        new_keywords = _norm_str_list(keywords, cap=32) if keywords is not None else _json_list(row["keywords"])
        new_fp = _norm_str_list(function_points, cap=24) if function_points is not None else _json_list(row["function_points"])
        new_owner = ownership if ownership is not None else (row["ownership"] or None)
        text_hash = row["ai_text_hash"]
    return await _write_ai_fields(
        doc_id, project_id, summary=new_summary, tags=new_tags, keywords=new_keywords,
        function_points=new_fp, ownership=new_owner, ai_text_hash=text_hash, status="ready",
    )


async def _write_ai_fields(doc_id: str, project_id: str, *, summary: str, tags: list,
                           keywords: list, function_points: list, ownership: str | None,
                           ai_text_hash: str | None, status: str) -> dict:
    """写五列 + 合成 ai_tsvector + 算 summary_embedding（有简述时）。返回 doc。

    分三条语句写：① 五列 + 状态；② ai_tsvector（从刚写的列合成，列引用无占位符风险）；
    ③ summary_embedding（有锚向量时）。锚向量失败不阻断属性写入。
    """
    # 锚向量：简述 + 关键词拼接。缺 pgvector 时跳过（纯文字检索仍可用）。
    anchor_src = " ".join([summary] + keywords).strip() or summary
    summary_vec: list[float] | None = None
    has_vec = await vector_ready()
    if has_vec and anchor_src.strip():
        try:
            vecs, _m = await embed_for_project(project_id, [anchor_src])
            summary_vec = vecs[0] if vecs else None
        except Exception as exc:  # noqa: BLE001
            logger.warning("[wiki] summary_embedding failed doc={}: {}", doc_id, exc)

    pool = _pool()
    async with pool.acquire() as conn:
        # ① 五列 + 状态
        row = await conn.fetchrow(
            """
            UPDATE mc_wiki_doc SET
                summary = $2, tags = $3::jsonb, keywords = $4::jsonb,
                function_points = $5::jsonb, ownership = $6, ai_status = $7,
                ai_error = NULL, ai_text_hash = $8, updated_at = now()
            WHERE id = $1 RETURNING id
            """,
            doc_id, summary, _list_for_db(tags), _list_for_db(keywords),
            _list_for_db(function_points), ownership, status, ai_text_hash,
        )
        if row is None:
            raise LookupError(f"页面不存在: {doc_id}")
        # ② ai_tsvector：从列合成（setweight 各档权重），列引用无参数风险。
        await conn.execute(
            """
            UPDATE mc_wiki_doc SET ai_tsvector =
                setweight(to_tsvector('simple', coalesce(title, '')), 'A') ||
                setweight(to_tsvector('simple', coalesce(summary, '')), 'A') ||
                setweight(to_tsvector('simple', coalesce(
                    (SELECT string_agg(t, ' ') FROM jsonb_array_elements_text(keywords) t), '')), 'B') ||
                setweight(to_tsvector('simple', coalesce(
                    (SELECT string_agg(t, ' ') FROM jsonb_array_elements_text(tags) t), '')), 'C') ||
                setweight(to_tsvector('simple', coalesce(
                    (SELECT string_agg(t, ' ') FROM jsonb_array_elements_text(function_points) t), '')), 'C') ||
                setweight(to_tsvector('simple', coalesce(ownership, '')), 'D')
            WHERE id = $1
            """,
            doc_id,
        )
        # ③ 锚向量
        if summary_vec is not None:
            await conn.execute(
                f"UPDATE mc_wiki_doc SET summary_embedding = $2::halfvec({WIKI_EMBEDDING_DIM}) "
                "WHERE id = $1",
                doc_id, _vec_literal(summary_vec),
            )
    return await get_doc(doc_id, with_text=False)


# ── 两段式检索（Stage A 圈篇 → Stage B 精排）──────────────────────
async def search(project_id: str, q: str, *, top_k: int = DEFAULT_TOP_K,
                 current_version_id: str | None = None,
                 tags: list[str] | None = None, keywords: list[str] | None = None,
                 function_points: list[str] | None = None, ownership: str | None = None,
                 stage_a_limit: int = STAGE_A_LIMIT) -> list[dict[str, Any]]:
    """hybrid 两段式检索：Stage A（元数据 + 锚向量圈篇）→ Stage B（chunk HNSW+FTS→RRF）。

    Stage A 候选是**并集**：facets（显式标签等，硬过滤）∪ ai_tsvector FTS ∪ 锚向量 HNSW，
    取 ≤``stage_a_limit`` 篇（硬上界——Stage B 绝不退化成全表扫）。
    """
    if not (q or "").strip() and not any([tags, keywords, function_points, ownership]):
        return []
    has_vec = await vector_ready()
    q_vec = None
    if has_vec:
        vecs, _model = await embed_for_project(project_id, [q or " "])
        q_vec = vecs[0] if vecs else None

    pool = _pool()
    _pub = list(PUBLISHED_STATUSES)
    _scope = list(SCOPE_VERSION_STATUSES)
    async with pool.acquire() as conn:
        # ── Stage A：圈篇 ──
        scope_pred = (
            "d.version_id IS NULL OR d.version_id IN "
            "(SELECT id FROM mc_version WHERE status = ANY($3::text[]))"
        )
        args: list[Any] = [project_id, list(_pub), list(_scope)]
        extra = ""
        if current_version_id:
            args.append(current_version_id)
            extra = f" OR d.version_id = ${len(args)}"
        # facet 硬过滤（GIN 包含）
        facet_parts: list[str] = []
        for col, vals in (("tags", tags), ("keywords", keywords), ("function_points", function_points)):
            vals = [v for v in (vals or []) if v]
            if vals:
                args.append(_list_for_db(vals))
                facet_parts.append(f"d.{col} @> ${len(args)}::jsonb")
        if ownership:
            args.append(ownership)
            facet_parts.append(f"d.ownership = ${len(args)}")
        facet_sql = f"({' OR '.join(facet_parts)})" if facet_parts else "FALSE"

        vec_a = _vec_literal(q_vec) if q_vec else None
        vec_arg = ""
        if vec_a is not None:
            args.append(vec_a)
            vec_arg = f"${len(args)}::halfvec({WIKI_EMBEDDING_DIM})"

        fts_a = ""
        if q:
            args.append(q)
            fts_a = f"d.ai_tsvector @@ plainto_tsquery('simple', ${len(args)})"
        if not fts_a:
            fts_a = "FALSE"

        sem_a = f"(d.summary_embedding <=> {vec_arg})" if vec_arg else "NULL"
        order_parts = [facet_sql, fts_a]
        if vec_arg:
            order_parts.append(f"d.summary_embedding IS NOT NULL")
        # Stage A 命中谓词：facet 命中 OR FTS 命中 OR 有锚向量（向量靠排序在前）。
        stage_a_rows = await conn.fetch(
            f"""
            SELECT d.id, d.title, d.summary, d.tags, d.keywords, d.function_points, d.ownership,
                   ({facet_sql}) AS facet_hit,
                   ({fts_a}) AS fts_hit,
                   {sem_a if vec_arg else 'NULL::float'} AS sem_dist
            FROM mc_wiki_doc d
            WHERE d.project_id = $1
              AND d.status = ANY($2::text[])
              AND ({scope_pred}{extra})
              AND (({facet_sql}) OR ({fts_a}){' OR d.summary_embedding IS NOT NULL' if vec_arg else ''})
            ORDER BY
              (CASE WHEN ({facet_sql}) THEN 0 ELSE 1 END),
              (CASE WHEN ({fts_a}) THEN 0 ELSE 1 END),
              {sem_a + ' ASC NULLS LAST' if vec_arg else 'd.updated_at DESC'}
            LIMIT ${len(args) + 1}
            """,
            *args, stage_a_limit,
        )
        doc_ids = [str(r["id"]) for r in stage_a_rows]
        if not doc_ids:
            return []
        doc_meta = {str(r["id"]): r for r in stage_a_rows}

        # ── Stage B：候选篇内精排（chunk HNSW + FTS → RRF）──
        b_args: list[Any] = [doc_ids]
        b_vec = ""
        if vec_a is not None:
            b_args.append(vec_a)
            b_vec = f"${len(b_args)}::halfvec({WIKI_EMBEDDING_DIM})"
        b_q = ""
        if q:
            b_args.append(q)
            b_q = f"${len(b_args)}"
        # FTS 路
        fts_rows = []
        if b_q:
            fts_rows = await conn.fetch(
                f"""
                SELECT c.id, c.doc_id, c.chunk_index, c.text,
                       ts_rank_cd(c.tokens, plainto_tsquery('simple', {b_q})) AS score
                FROM mc_wiki_chunk c
                WHERE c.doc_id = ANY($1::uuid[]) AND c.tokens @@ plainto_tsquery('simple', {b_q})
                ORDER BY score DESC LIMIT {top_k * 2}
                """,
                *b_args,
            )
        # 向量路（HNSW kNN）
        vec_rows = []
        if b_vec:
            vec_rows = await conn.fetch(
                f"""
                SELECT c.id, c.doc_id, c.chunk_index, c.text,
                       1 - (c.embedding <=> {b_vec}) AS sim
                FROM mc_wiki_chunk c
                WHERE c.doc_id = ANY($1::uuid[]) AND c.embedding IS NOT NULL
                ORDER BY c.embedding <=> {b_vec} LIMIT {top_k * 2}
                """,
                *b_args,
            )
    # RRF 融合
    fts_ranks = {str(r["id"]): i + 1 for i, r in enumerate(fts_rows)}
    vec_ranks = {str(r["id"]): i + 1 for i, r in enumerate(vec_rows)}
    vec_sims = {str(r["id"]): float(r["sim"]) for r in vec_rows}
    scores: dict[str, dict[str, Any]] = {}
    for rank, r in enumerate(fts_rows):
        cid = str(r["id"])
        scores.setdefault(cid, {"chunk_id": cid, "doc_id": str(r["doc_id"]),
                                "chunk_index": r["chunk_index"], "text": r["text"], "score": 0.0})
        scores[cid]["score"] += 1.0 / (RRF_K + rank + 1)
    for rank, r in enumerate(vec_rows):
        cid = str(r["id"])
        scores.setdefault(cid, {"chunk_id": cid, "doc_id": str(r["doc_id"]),
                                "chunk_index": r["chunk_index"], "text": r["text"], "score": 0.0})
        scores[cid]["score"] += 1.0 / (RRF_K + rank + 1)
    ranked = sorted(scores.values(), key=lambda x: -x["score"])[:top_k]
    for item in ranked:
        cid = item["chunk_id"]
        in_fts, in_vec = cid in fts_ranks, cid in vec_ranks
        item["signals"] = {
            "fts_rank": fts_ranks.get(cid),
            "vec_rank": vec_ranks.get(cid),
            "vec_sim": vec_sims.get(cid),
            "via": "both" if in_fts and in_vec else ("fts" if in_fts else "vector"),
        }
        item["source_ref"] = {"doc_id": item["doc_id"], "chunk_id": cid, "chunk_index": item["chunk_index"]}
        m = doc_meta.get(item["doc_id"])
        if m is not None:
            item["doc_title"] = m["title"]
            item["summary"] = m["summary"]
            item["tags"] = _json_list(m["tags"])
            item["keywords"] = _json_list(m["keywords"])
            item["function_points"] = _json_list(m["function_points"])
            item["ownership"] = m["ownership"]
    return ranked


# ── 页面 CRUD（mc_wiki_doc）───────────────────────────────────────
def _doc_summary(r) -> dict:
    """mc_wiki_doc 行 → JSON（列表用，不含 text/content 大字段）。"""
    return {
        "id": str(r["id"]),
        "project_id": str(r["project_id"]) if r.get("project_id") else None,
        "version_id": str(r["version_id"]) if r.get("version_id") else None,
        "title": r["title"],
        "summary": r.get("summary"),
        "tags": _json_list(r.get("tags")),
        "keywords": _json_list(r.get("keywords")),
        "function_points": _json_list(r.get("function_points")),
        "ownership": r.get("ownership"),
        "ai_status": r.get("ai_status"),
        "ai_text_hash": r.get("ai_text_hash"),
        "ai_error": r.get("ai_error"),
        "status": r["status"],
        "current_snap_id": str(r["current_snap_id"]) if r.get("current_snap_id") else None,
        "doc_version": r.get("doc_version"),
        "text_length": r.get("text_length"),
        "chunk_count": int(r.get("chunk_count") or 0),
        "has_summary_embedding": r.get("has_summary_embedding"),
        "created_at": r.get("created_at"),
        "updated_at": r.get("updated_at"),
    }


_DOC_LIST_SELECT = """
    SELECT d.id, d.project_id, d.version_id, d.title, d.summary, d.tags, d.keywords,
           d.function_points, d.ownership, d.ai_status, d.ai_text_hash, d.ai_error,
           d.status, d.current_snap_id, d.doc_version, d.created_at, d.updated_at,
           length(coalesce(d.text, '')) AS text_length,
           (SELECT count(*) FROM mc_wiki_chunk c WHERE c.doc_id = d.id) AS chunk_count,
           {has_vec} AS has_summary_embedding
    FROM mc_wiki_doc d
"""


async def get_doc(doc_id: str, *, with_text: bool = True) -> dict | None:
    """取单页面（默认带 text 全文与 content）。不存在返回 None。"""
    pool = _pool()
    ready = await vector_ready()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            f"""
            SELECT d.id, d.project_id, d.version_id, d.title, d.content, d.text, d.summary,
                   d.tags, d.keywords, d.function_points, d.ownership, d.ai_status,
                   d.ai_text_hash, d.ai_error, d.status, d.current_snap_id, d.doc_version,
                   d.created_at, d.updated_at,
                   length(coalesce(d.text, '')) AS text_length,
                   (SELECT count(*) FROM mc_wiki_chunk c WHERE c.doc_id = d.id) AS chunk_count,
                   {_has_vec_expr(ready)} AS has_summary_embedding
            FROM mc_wiki_doc d WHERE d.id = $1
            """,
            doc_id,
        )
    if row is None:
        return None
    doc = _doc_summary(row)
    doc["content"] = _json_obj(row["content"])
    if with_text:
        doc["text"] = row["text"]
    return doc


async def list_docs(project_id: str, *, status: str | None = None, q: str | None = None,
                    tag: str | None = None, limit: int = 50, offset: int = 0) -> dict:
    """按项目列页面（含 AI 属性与 chunk 计数）。``q`` 对 title/summary ILIKE；
    ``tag`` 命中 tags（GIN 包含）。"""
    pool = _pool()
    where = ["d.project_id = $1"]
    args: list[Any] = [project_id]
    if status:
        args.append(status)
        where.append(f"d.status = ${len(args)}")
    if q:
        args.append(f"%{q}%")
        where.append(f"(d.title ILIKE ${len(args)} OR d.summary ILIKE ${len(args)})")
    if tag:
        args.append(_list_for_db([tag]))
        where.append(f"d.tags @> ${len(args)}::jsonb")
    where_sql = " AND ".join(where)
    limit = max(1, min(int(limit or 50), 200))
    offset = max(0, int(offset or 0))
    args.extend([limit, offset])
    ready = await vector_ready()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            f"{_DOC_LIST_SELECT.format(has_vec=_has_vec_expr(ready))} WHERE {where_sql} "
            f"ORDER BY d.updated_at DESC LIMIT ${len(args) - 1} OFFSET ${len(args)}",
            *args,
        )
        total = await conn.fetchval(
            f"SELECT count(*) FROM mc_wiki_doc d WHERE {where_sql}", *args[:-2]
        )
    return {"items": [_doc_summary(r) for r in rows], "total": int(total or 0)}


async def create_doc(project_id: str, *, title: str | None = None, text: str | None = None,
                     content: dict | None = None, status: str = "draft",
                     version_id: str | None = None, created_by: str | None = None) -> dict:
    """建页面；有文本则直接分块入库。返回 ``{doc..., chunks, ingest_error?}``。

    embedding 未配置等摄入失败不回滚文档行（人读面先落住）。
    """
    if status not in DOC_STATUSES:
        status = "draft"
    if text is None and content is not None:
        text = tiptap_json_to_text(content) or None
    pool = _pool()
    async with pool.acquire() as conn:
        await _require_project(conn, project_id)
        row = await conn.fetchrow(
            """
            INSERT INTO mc_wiki_doc (id, project_id, version_id, title, content, text, status,
                                     tags, keywords, function_points,
                                     doc_version, created_by, created_at, updated_at)
            VALUES (gen_random_uuid(), $1, $2, $3, $4::jsonb, $5, $6,
                    '[]'::jsonb, '[]'::jsonb, '[]'::jsonb,
                    1, $7, now(), now())
            RETURNING id
            """,
            project_id, version_id, title, json.dumps(content or {"type": "doc", "content": []}),
            text, status, created_by,
        )
        doc_id = str(row["id"])
    chunks, ingest_error = await _ingest_quiet(project_id, doc_id, text or "")
    doc = await get_doc(doc_id)
    doc["chunks"] = chunks
    if ingest_error:
        doc["ingest_error"] = ingest_error
    return doc


async def update_doc(doc_id: str, *, title: str | None = None, text: str | None = None,
                     content: dict | None = None, status: str | None = None,
                     version_id: str | None = None, created_by: str | None = None) -> dict:
    """改页面。content 权威、text 投影；内容哈希不变→只改元数据；变了→重分块重嵌入 +
    doc_version+1 + 落快照。已发布文档改内容自动回落 checking。"""
    pool = _pool()
    content_given = content is not None
    if content_given:
        new_text: str | None = tiptap_json_to_text(content)
    elif text is not None:
        new_text = text
    else:
        new_text = None

    async with pool.acquire() as conn:
        old = await conn.fetchrow(
            "SELECT id, project_id, text, content, title, doc_version, status "
            "FROM mc_wiki_doc WHERE id = $1", doc_id
        )
        if old is None:
            raise LookupError(f"页面不存在: {doc_id}")
        project_id = str(old["project_id"])
        old_status = old["status"] or "draft"
        final_status = status if status is not None else old_status
        text_changed = new_text is not None and _text_hash(new_text) != _text_hash(old["text"])
        if text_changed and final_status in PUBLISHED_STATUSES:
            final_status = "checking"
            status = "checking"
        sets: list[str] = ["updated_at = now()"]
        args: list[Any] = []
        if title is not None:
            args.append(title); sets.append(f"title = ${len(args)}")
        if content_given:
            args.append(json.dumps(content)); sets.append(f"content = ${len(args)}::jsonb")
        if status is not None:
            if status not in DOC_STATUSES:
                raise ValueError(f"status={status!r} 不在允许集合 {list(DOC_STATUSES)}")
            args.append(status); sets.append(f"status = ${len(args)}")
        if version_id is not None:
            args.append(version_id or None); sets.append(f"version_id = ${len(args)}")
        if new_text is not None:
            args.append(new_text); sets.append(f"text = ${len(args)}")
        if text_changed:
            sets.append("doc_version = doc_version + 1")
            # 内容变了 → AI 属性过期（下次可重新生成）
            sets.append("ai_status = 'pending'")
        row = await conn.fetchrow(
            f"UPDATE mc_wiki_doc SET {', '.join(sets)} WHERE id = ${len(args) + 1} RETURNING doc_version",
            *args, doc_id,
        )
        new_version = int(row["doc_version"] or 1)
        if text_changed:
            snap_title = title if title is not None else old["title"]
            snap_content = content if content_given else _json_obj(old["content"])
            await conn.execute(
                "INSERT INTO mc_wiki_doc_version (id, doc_id, project_id, version, title, content, text, "
                "  summary, tags, keywords, function_points, ownership, created_by, created_at) "
                "VALUES (gen_random_uuid(), $1, $2, $3, $4, $5::jsonb, $6, "
                "        NULL, '[]'::jsonb, '[]'::jsonb, '[]'::jsonb, NULL, $7, now())",
                doc_id, project_id, new_version, snap_title,
                _json_for_db(snap_content), new_text, created_by,
            )
    chunks, ingest_error = 0, None
    if text_changed:
        if (new_text or "").strip():
            chunks, ingest_error = await _ingest_quiet(project_id, doc_id, new_text or "", replace=True)
        else:
            async with _pool().acquire() as conn:
                await conn.execute("DELETE FROM mc_wiki_chunk WHERE doc_id = $1", doc_id)
            # 正文清空 → 锚向量也清（无内容可锚）。缺 pgvector 时没有向量列，只清 tsvector。
            if await vector_ready():
                async with _pool().acquire() as conn:
                    await conn.execute(
                        "UPDATE mc_wiki_doc SET summary_embedding = NULL, ai_tsvector = NULL WHERE id = $1",
                        doc_id,
                    )
            else:
                async with _pool().acquire() as conn:
                    await conn.execute(
                        "UPDATE mc_wiki_doc SET ai_tsvector = NULL WHERE id = $1",
                        doc_id,
                    )
    doc = await get_doc(doc_id)
    doc["chunks"] = chunks
    doc["version_changed"] = text_changed
    if ingest_error:
        doc["ingest_error"] = ingest_error
    return doc


async def delete_doc(doc_id: str) -> int:
    """删页面 + 其全部 chunk + 版本快照 + 溯源。返回 1/0。"""
    pool = _pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            deleted = await conn.fetchval("DELETE FROM mc_wiki_doc WHERE id = $1 RETURNING id", doc_id)
            if deleted is None:
                return 0
            await conn.execute("DELETE FROM mc_wiki_chunk WHERE doc_id = $1", doc_id)
            await conn.execute("DELETE FROM mc_wiki_doc_version WHERE doc_id = $1", doc_id)
            await conn.execute("DELETE FROM mc_wiki_review_flag WHERE source_doc_id = $1", doc_id)
    logger.info("[wiki] delete doc={} (chunks + versions purged)", doc_id)
    return 1


async def _require_project(conn, project_id: str) -> dict:
    row = await conn.fetchrow("SELECT id, name FROM mc_projects WHERE id = $1", project_id)
    if row is None:
        raise LookupError(f"项目不存在: {project_id}")
    return dict(row)


async def project_wiki_stats(project_id: str) -> dict:
    """项目 wiki 统计（工作台头部）：页面数 / chunk 数 / 已发布数 / 配置。"""
    pool = _pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            SELECT p.id AS project_id, p.wiki_embedding_model, p.wiki_ai_model,
                   (SELECT count(*) FROM mc_wiki_doc d WHERE d.project_id = p.id) AS doc_count,
                   (SELECT count(*) FROM mc_wiki_doc d WHERE d.project_id = p.id
                      AND d.status = ANY($2::text[])) AS published_count,
                   (SELECT count(*) FROM mc_wiki_chunk c WHERE c.project_id = p.id) AS chunk_count
            FROM mc_projects p WHERE p.id = $1
            """,
            project_id, list(PUBLISHED_STATUSES),
        )
    if row is None:
        return {"project_id": project_id, "doc_count": 0, "published_count": 0,
                "chunk_count": 0, "wiki_embedding_model": None, "wiki_ai_model": None}
    return {**dict(row), "project_id": str(row["project_id"])}


# ── 版本快照 ─────────────────────────────────────────────────────
def _doc_version_summary(r) -> dict:
    return {
        "id": str(r["id"]),
        "doc_id": str(r["doc_id"]),
        "version": r["version"],
        "title": r["title"],
        "summary": r.get("summary"),
        "text_length": r.get("text_length"),
        "created_by": str(r["created_by"]) if r.get("created_by") else None,
        "created_at": r.get("created_at"),
    }


async def list_doc_versions(doc_id: str, *, limit: int = 50, offset: int = 0) -> dict:
    pool = _pool()
    limit = max(1, min(int(limit or 50), 200))
    offset = max(0, int(offset or 0))
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT id, doc_id, version, title, summary, length(coalesce(text, '')) AS text_length, "
            "       created_by, created_at FROM mc_wiki_doc_version WHERE doc_id = $1 "
            "ORDER BY version DESC LIMIT $2 OFFSET $3",
            doc_id, limit, offset,
        )
        total = await conn.fetchval("SELECT count(*) FROM mc_wiki_doc_version WHERE doc_id = $1", doc_id)
    return {"items": [_doc_version_summary(r) for r in rows], "total": int(total or 0)}


async def get_doc_version(doc_id: str, version: int) -> dict | None:
    pool = _pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT id, doc_id, version, title, content, text, summary, tags, keywords, "
            "       function_points, ownership, created_by, created_at "
            "FROM mc_wiki_doc_version WHERE doc_id = $1 AND version = $2",
            doc_id, int(version),
        )
    if row is None:
        return None
    return {
        "id": str(row["id"]),
        "doc_id": str(row["doc_id"]),
        "version": row["version"],
        "title": row["title"],
        "content": _json_obj(row["content"]),
        "text": row["text"],
        "summary": row["summary"],
        "tags": _json_list(row["tags"]),
        "keywords": _json_list(row["keywords"]),
        "function_points": _json_list(row["function_points"]),
        "ownership": row["ownership"],
        "created_by": str(row["created_by"]) if row.get("created_by") else None,
        "created_at": row.get("created_at"),
    }


async def restore_doc_version(doc_id: str, version: int, *, created_by: str | None = None) -> dict:
    """恢复到某版本 = 用该快照 content 走一遍保存链路（生成新 version），并恢复 AI 属性。"""
    snap = await get_doc_version(doc_id, version)
    if snap is None:
        raise LookupError(f"版本不存在: doc {doc_id} v{version}")
    content = snap["content"]
    if isinstance(content, dict) and content.get("content"):
        doc = await update_doc(doc_id, title=snap["title"], content=content, created_by=created_by)
    else:
        doc = await update_doc(doc_id, title=snap["title"], text=snap["text"] or "", created_by=created_by)
    # 属性一起回（快照存的 AI 属性）
    try:
        await save_ai_fields(
            doc_id, summary=snap.get("summary") or "", tags=snap.get("tags") or [],
            keywords=snap.get("keywords") or [], function_points=snap.get("function_points") or [],
            ownership=snap.get("ownership"),
        )
    except Exception as exc:  # noqa: BLE001 —— 属性恢复失败不回滚内容恢复
        logger.warning("[wiki] restore ai fields failed doc={}: {}", doc_id, exc)
    return await get_doc(doc_id)


# ── 发布：checking→generating（异步向量）→published ──────────────
async def _generate_vectors(doc_id: str) -> None:
    """异步向量生成：读 text → 切块 → 嵌入 → 覆盖写 chunk → 置 published。失败回 checking。"""
    try:
        pool = _pool()
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT id, project_id, text, status FROM mc_wiki_doc WHERE id = $1", doc_id
            )
        if row is None or row["status"] != "generating":
            return
        project_id = str(row["project_id"])
        chunks, ingest_error = await _ingest_quiet(project_id, doc_id, row["text"] or "", replace=True)
        async with pool.acquire() as conn:
            if ingest_error:
                await conn.execute(
                    "UPDATE mc_wiki_doc SET status = 'checking', updated_at = now() "
                    "WHERE id = $1 AND status = 'generating'", doc_id,
                )
                logger.warning("[wiki] publish embed failed doc={}: {}", doc_id, ingest_error)
            else:
                await conn.execute(
                    "UPDATE mc_wiki_doc SET status = 'published', updated_at = now() "
                    "WHERE id = $1 AND status = 'generating'", doc_id,
                )
                logger.info("[wiki] publish done doc={} chunks={}", doc_id, chunks)
    except Exception:  # noqa: BLE001 —— 后台任务不能把异常抛到事件循环
        logger.exception("[wiki] _generate_vectors crashed doc={}", doc_id)
        try:
            pool = _pool()
            async with pool.acquire() as conn:
                await conn.execute(
                    "UPDATE mc_wiki_doc SET status = 'checking', updated_at = now() "
                    "WHERE id = $1 AND status = 'generating'", doc_id,
                )
        except Exception:  # noqa: BLE001
            pass


_GEN_TASKS: set[asyncio.Task] = set()


def _spawn_generation(doc_id: str) -> None:
    task = asyncio.create_task(_generate_vectors(doc_id))
    _GEN_TASKS.add(task)
    task.add_done_callback(_GEN_TASKS.discard)


async def resume_generating() -> int:
    """启动兜底：把卡在 generating 的 doc 重新入队。返回条数。"""
    try:
        pool = _pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch("SELECT id FROM mc_wiki_doc WHERE status = 'generating'")
    except Exception:  # noqa: BLE001
        return 0
    for r in rows:
        _spawn_generation(str(r["id"]))
    if rows:
        logger.info("[wiki] resume_generating: requeued {} docs", len(rows))
    return len(rows)


async def publish_doc(doc_id: str, *, created_by: str | None = None) -> dict:
    """发布页面：落版本快照 + status→generating + 异步向量生成；成功→published，
    失败→checking。旧版溯源标 review_needed。"""
    pool = _pool()
    async with pool.acquire() as conn:
        old = await conn.fetchrow(
            "SELECT id, project_id, title, content, text, summary, tags, keywords, "
            "       function_points, ownership, doc_version, status, current_snap_id "
            "FROM mc_wiki_doc WHERE id = $1", doc_id,
        )
        if old is None:
            raise LookupError(f"页面不存在: {doc_id}")
        project_id = str(old["project_id"])
        cur_version = int(old["doc_version"] or 1)
        existing = await conn.fetchrow(
            "SELECT id FROM mc_wiki_doc_version WHERE doc_id = $1 AND version = $2",
            doc_id, cur_version,
        )
        if existing is not None:
            snap_id = existing["id"]
        else:
            row = await conn.fetchrow(
                "INSERT INTO mc_wiki_doc_version (id, doc_id, project_id, version, title, content, text, "
                "  summary, tags, keywords, function_points, ownership, created_by, created_at) "
                "VALUES (gen_random_uuid(), $1, $2, $3, $4, $5::jsonb, $6, $7, $8::jsonb, $9::jsonb, $10::jsonb, $11, $12, now()) "
                "RETURNING id",
                doc_id, project_id, cur_version, old["title"], _json_for_db(_json_obj(old["content"])),
                old["text"], old["summary"], _list_for_db(_json_list(old["tags"])),
                _list_for_db(_json_list(old["keywords"])), _list_for_db(_json_list(old["function_points"])),
                old["ownership"], created_by,
            )
            snap_id = row["id"]
        prev_version_id = old["current_snap_id"]
        await conn.execute(
            "UPDATE mc_wiki_doc SET status = 'generating', current_snap_id = $2, updated_at = now() WHERE id = $1",
            doc_id, snap_id,
        )
        flagged = 0
        if prev_version_id is not None and str(prev_version_id) != str(snap_id):
            flagged = await conn.fetchval(
                "WITH aff AS (UPDATE mc_wiki_review_flag SET state = $3, updated_at = now() "
                "WHERE source_doc_id = $1 AND source_version_id <> $2 AND state = 'ok' RETURNING 1) "
                "SELECT count(*) FROM aff",
                doc_id, snap_id, REVIEW_NEEDED,
            )
    _spawn_generation(doc_id)
    doc = await get_doc(doc_id)
    doc["current_snap_id"] = str(snap_id) if snap_id else None
    doc["published_version"] = cur_version
    doc["review_flagged"] = int(flagged or 0)
    return doc


async def unpublish_doc(doc_id: str) -> dict:
    """撤回发布：status→draft + current_snap_id 置空。chunk 不动。"""
    pool = _pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "UPDATE mc_wiki_doc SET status = 'draft', current_snap_id = NULL, updated_at = now() "
            "WHERE id = $1 RETURNING id", doc_id,
        )
        if row is None:
            raise LookupError(f"页面不存在: {doc_id}")
    return await get_doc(doc_id)


# ── 下游溯源 + 失效传播 ───────────────────────────────────────────
async def record_trace(*, project_id: str | None = None, source_doc_id: str,
                       source_version_id: str | None, target_type: str, target_id: str,
                       reason: str | None = None) -> dict:
    pool = _pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "INSERT INTO mc_wiki_review_flag (id, project_id, source_doc_id, source_version_id, "
            "target_type, target_id, state, reason, created_at, updated_at) "
            "VALUES (gen_random_uuid(), $1, $2, $3, $4, $5, 'ok', $6, now(), now()) RETURNING id",
            project_id, source_doc_id, source_version_id, target_type, target_id, reason,
        )
    return {"id": str(row["id"]), "state": "ok"}


async def list_review_needed(*, source_doc_id: str | None = None, target_type: str | None = None,
                             limit: int = 100, offset: int = 0) -> dict:
    pool = _pool()
    where = ["f.state = 'review_needed'"]
    args: list[Any] = []
    if source_doc_id:
        args.append(source_doc_id); where.append(f"f.source_doc_id = ${len(args)}")
    if target_type:
        args.append(target_type); where.append(f"f.target_type = ${len(args)}")
    where_sql = " AND ".join(where)
    limit = max(1, min(int(limit or 100), 500))
    offset = max(0, int(offset or 0))
    args.extend([limit, offset])
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            f"SELECT f.id, f.source_doc_id, f.source_version_id, f.target_type, f.target_id, "
            f"       f.state, f.reason, f.created_at, f.updated_at, d.title AS source_doc_title "
            f"FROM mc_wiki_review_flag f LEFT JOIN mc_wiki_doc d ON d.id = f.source_doc_id "
            f"WHERE {where_sql} ORDER BY f.updated_at DESC LIMIT ${len(args) - 1} OFFSET ${len(args)}",
            *args,
        )
        total = await conn.fetchval(f"SELECT count(*) FROM mc_wiki_review_flag f WHERE {where_sql}", *args[:-2])
    items = [
        {"id": str(r["id"]), "source_doc_id": str(r["source_doc_id"]),
         "source_version_id": str(r["source_version_id"]) if r["source_version_id"] else None,
         "source_doc_title": r["source_doc_title"],
         "target_type": r["target_type"], "target_id": r["target_id"],
         "state": r["state"], "reason": r["reason"],
         "created_at": r["created_at"], "updated_at": r["updated_at"]}
        for r in rows
    ]
    return {"items": items, "total": int(total or 0)}


async def resolve_trace(trace_id: str, *, state: str = "ok", reason: str | None = None) -> dict:
    if state not in ("ok", "review_needed", "dismissed"):
        raise ValueError(f"state={state!r} 不在允许集合")
    pool = _pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "UPDATE mc_wiki_review_flag SET state = $2, reason = $3, updated_at = now() "
            "WHERE id = $1 RETURNING id, state", trace_id, state, reason,
        )
    if row is None:
        raise LookupError(f"溯源行不存在: {trace_id}")
    return {"id": str(row["id"]), "state": row["state"]}


# ── chunk 列表（审核面板/调试）────────────────────────────────────
async def list_chunks(doc_id: str | None = None, *, limit: int = 100, offset: int = 0) -> dict:
    if not doc_id:
        raise ValueError("doc_id 必填")
    pool = _pool()
    limit = max(1, min(int(limit or 100), 500))
    offset = max(0, int(offset or 0))
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT c.id, c.doc_id, c.chunk_index, c.text, c.model, c.created_at, d.title AS doc_title "
            "FROM mc_wiki_chunk c LEFT JOIN mc_wiki_doc d ON d.id = c.doc_id "
            "WHERE c.doc_id = $1 ORDER BY c.chunk_index LIMIT $2 OFFSET $3",
            doc_id, limit, offset,
        )
        total = await conn.fetchval("SELECT count(*) FROM mc_wiki_chunk WHERE doc_id = $1", doc_id)
    items = [
        {"id": str(r["id"]), "doc_id": str(r["doc_id"]), "doc_title": r["doc_title"],
         "chunk_index": r["chunk_index"], "text": r["text"], "model": r["model"],
         "created_at": r["created_at"]}
        for r in rows
    ]
    return {"items": items, "total": int(total or 0)}


# ── 配置写入（项目级）─────────────────────────────────────────────
async def set_embedding_config(project_id: str, model: str, api_key_id: int) -> dict:
    """设项目 wiki embedding 模型/key。换模型 → 旧向量须全量重刷（同维度）或走新列迁移（异维度）。"""
    pool = _pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "UPDATE mc_projects SET wiki_embedding_model = $2, wiki_embedding_api_key_id = $3, "
            "wiki_embedding_dim = $4, updated_at = now() WHERE id = $1 "
            "RETURNING id, wiki_embedding_model, wiki_embedding_api_key_id",
            project_id, model, api_key_id, WIKI_EMBEDDING_DIM,
        )
    if row is None:
        raise LookupError(f"项目不存在: {project_id}")
    return {"project_id": str(row["id"]), "embedding_model": row["wiki_embedding_model"],
            "api_key_id": row["wiki_embedding_api_key_id"]}


async def set_ai_config(project_id: str, model: str, api_key_id: int) -> dict:
    """设项目 wiki AI（属性生成）chat 模型/key。"""
    pool = _pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "UPDATE mc_projects SET wiki_ai_model = $2, wiki_ai_api_key_id = $3, updated_at = now() "
            "WHERE id = $1 RETURNING id, wiki_ai_model, wiki_ai_api_key_id",
            project_id, model, api_key_id,
        )
    if row is None:
        raise LookupError(f"项目不存在: {project_id}")
    return {"project_id": str(row["id"]), "ai_model": row["wiki_ai_model"], "api_key_id": row["wiki_ai_api_key_id"]}


# ── 旧数据迁移（mc_kb_* → mc_wiki_*；boot 期幂等）──────────────────
async def migrate_kb_to_wiki() -> dict:
    """把旧 mc_kb_* 数据搬进 mc_wiki_*。幂等：新表已有数据 / 旧表不存在 → 跳过。

    返回 ``{"migrated": bool, "docs": n, "chunks": n, ...}``。
    """
    pool = _pool()
    async with pool.acquire() as conn:
        old_doc = await conn.fetchval("SELECT to_regclass('public.mc_kb_doc')")
        new_doc = await conn.fetchval("SELECT to_regclass('public.mc_wiki_doc')")
        if not old_doc or not new_doc:
            return {"migrated": False, "reason": "表缺失"}
        if await conn.fetchval("SELECT count(*) FROM mc_wiki_doc") > 0:
            return {"migrated": False, "reason": "新表已有数据"}
        old_count = await conn.fetchval("SELECT count(*) FROM mc_kb_doc")
        if not old_count:
            return {"migrated": False, "reason": "旧表无数据"}

        # doc：project_id = COALESCE(doc.project_id, kb.project_id, 首个项目)
        await conn.execute(f"""
            INSERT INTO mc_wiki_doc
                (id, project_id, version_id, title, content, text, summary, tags, keywords,
                 function_points, ownership, ai_status, status, doc_version, current_snap_id,
                 created_by, created_at, updated_at)
            SELECT
                d.id,
                COALESCE(d.project_id, k.project_id,
                         (SELECT id FROM mc_projects ORDER BY created_at LIMIT 1)),
                d.version_id, d.title, d.content, d.text, NULL, '[]'::jsonb, '[]'::jsonb,
                '[]'::jsonb, NULL, 'pending',
                CASE d.status WHEN 'active' THEN 'published' ELSE d.status END,
                COALESCE(d.version, 1), d.current_version_id, d.created_by, d.created_at, d.updated_at
            FROM mc_kb_doc d LEFT JOIN mc_kb k ON k.id = d.kb_id
            ON CONFLICT (id) DO NOTHING
        """)
        docs = await conn.fetchval("SELECT count(*) FROM mc_wiki_doc")

        # chunk：project_id 从新 doc 反查；有 pgvector 时 embedding float[]→halfvec
        # （维度不符留 NULL），无 pgvector 时只搬文字（不写 embedding 列）。
        if await vector_ready():
            await conn.execute(f"""
                INSERT INTO mc_wiki_chunk
                    (id, doc_id, project_id, chunk_index, text, hash, embedding, tokens, model, created_at, updated_at)
                SELECT
                    c.id, c.doc_id, td.project_id, c.chunk_index, c.text, md5(coalesce(c.text, '')),
                    CASE WHEN c.embedding IS NOT NULL AND array_length(c.embedding, 1) = {WIKI_EMBEDDING_DIM}
                         THEN ('[' || array_to_string(c.embedding, ',') || ']')::halfvec({WIKI_EMBEDDING_DIM})
                         ELSE NULL END,
                    c.tokens, c.model, c.created_at, c.updated_at
                FROM mc_kb_chunk c JOIN mc_wiki_doc td ON td.id = c.doc_id
                ON CONFLICT (doc_id, chunk_index) DO NOTHING
            """)
        else:
            await conn.execute("""
                INSERT INTO mc_wiki_chunk
                    (id, doc_id, project_id, chunk_index, text, hash, tokens, model, created_at, updated_at)
                SELECT
                    c.id, c.doc_id, td.project_id, c.chunk_index, c.text, md5(coalesce(c.text, '')),
                    c.tokens, c.model, c.created_at, c.updated_at
                FROM mc_kb_chunk c JOIN mc_wiki_doc td ON td.id = c.doc_id
                ON CONFLICT (doc_id, chunk_index) DO NOTHING
            """)
        chunks = await conn.fetchval("SELECT count(*) FROM mc_wiki_chunk")

        # 版本快照
        await conn.execute("""
            INSERT INTO mc_wiki_doc_version
                (id, doc_id, project_id, version, title, content, text, summary, tags, keywords,
                 function_points, ownership, created_by, created_at)
            SELECT v.id, v.doc_id, td.project_id, v.version, v.title, v.content, v.text,
                   NULL, '[]'::jsonb, '[]'::jsonb, '[]'::jsonb, NULL, v.created_by, v.created_at
            FROM mc_kb_doc_version v JOIN mc_wiki_doc td ON td.id = v.doc_id
            ON CONFLICT (id) DO NOTHING
        """)

        # 溯源
        await conn.execute("""
            INSERT INTO mc_wiki_review_flag
                (id, project_id, source_doc_id, source_version_id, target_type, target_id,
                 state, reason, created_at, updated_at)
            SELECT f.id, NULL, f.source_doc_id, f.source_version_id, f.target_type, f.target_id,
                   f.state, f.reason, f.created_at, f.updated_at
            FROM mc_kb_review_flag f
            ON CONFLICT (id) DO NOTHING
        """)
    logger.info("[wiki] migrated kb→wiki: docs={} chunks={}", docs, chunks)
    return {"migrated": True, "docs": int(docs or 0), "chunks": int(chunks or 0)}


__all__ = [
    "chunk_text", "tiptap_json_to_text",
    "embed_for_project",
    "ingest_doc", "search",
    "enrich_doc", "save_ai_fields",
    "create_doc", "get_doc", "list_docs", "update_doc", "delete_doc",
    "project_wiki_stats",
    "publish_doc", "unpublish_doc", "resume_generating",
    "list_doc_versions", "get_doc_version", "restore_doc_version",
    "record_trace", "list_review_needed", "resolve_trace", "list_chunks",
    "set_embedding_config", "set_ai_config",
    "migrate_kb_to_wiki",
    "DEFAULT_TOP_K", "DEFAULT_CHUNK_CHARS", "DEFAULT_CHUNK_OVERLAP",
    "STAGE_A_LIMIT", "DOC_STATUSES", "PUBLISHED_STATUSES", "REVIEW_NEEDED",
]