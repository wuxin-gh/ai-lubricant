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

from .models import (
    WIKI_EMBEDDING_DIM,
    AI_STATUSES,
    DOC_KINDS,
    MODULE_KINDS,
    REVIEW_STATUSES,
    SOURCE_TYPES,
)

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
#: 检索池状态：草稿/查稿/生成中/已发布都可被搜到（知识库编辑期也要能检索）；archived 排除。
SEARCHABLE_STATUSES = ("draft", "checking", "generating", "published", "active")
REVIEW_NEEDED = "review_needed"
#: 版本作用域：doc 挂的 mc_version 处于这些状态时命中检索池（released=全局，active=当前）。
SCOPE_VERSION_STATUSES = ("active", "released")
#: ``review_status`` 缺省值（待定）。
REVIEW_STATUS_DEFAULT = "pending"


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


def derive_summary(text: str, cap: int = 120) -> str:
    """从正文确定性派生简述（首个有意义段落，跳过标题/「优先级…」行；截 cap 字）。

    不调 AI：``summary`` 必填化后，工作流/上传等程序化建页入口用这个兜底派生，
    让元数据创建时就进检索面。空正文返回空串（调用方自己兜底）。
    """
    skip = (
        re.compile(r"^优先级\s"),
        re.compile(r"^(描述|验收标准|业务规则|依赖接口|需求清单)\s*$"),
        re.compile(r"^功能模块\s*｜\s*所属域："),
    )
    for para in (text or "").split("\n"):
        para = para.strip()
        if not para or any(p.match(para) for p in skip):
            continue
        return para[:cap]
    return ""


# 别名：backfill 脚本同名语义（保持一个实现两处引用）。
_first_paragraph_backfill = derive_summary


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
    _bump_generation(project_id)
    return await get_doc(doc_id, with_text=False)


# ── 缓存（进程内；写时主动失效）──────────────────────────────────
# 三层中的前两层（索引层在 DB）：
# * 元数据缓存：模块树（含 path）、版本列表——检索条件解析每次都要，TTL 5 分钟，
#   任何模块/版本写操作 _bump_generation 立即失效。
# * 查询缓存：归一化条件 → 结果，TTL 30 秒兜底；key 带项目代次，写后必失效。
# 多进程部署时这两层退化为每进程各一份：代次失效只作用于**本进程**（写请求落在
# 哪个进程，只有那个进程的缓存被 bump）；其他进程拿不到写通知，正确性只能靠
# TTL 兜底（元数据 5 分钟 / 查询 30 秒）——跨进程写后最长陈旧一个 TTL，非即时一致。
import time as _time

_META_TTL = 300.0
_QUERY_TTL = 30.0
_generation: dict[str, int] = {}
_meta_cache: dict[str, tuple[float, Any]] = {}
_query_cache: dict[str, tuple[float, Any]] = {}


def _bump_generation(project_id: str) -> None:
    """任何 doc/module/version 写入后调用：项目代次 +1，元数据与查询缓存全部失效。"""
    _generation[project_id] = _generation.get(project_id, 0) + 1
    now = _time.monotonic()
    for key in [k for k in _meta_cache if k.startswith(f"{project_id}|")]:
        _meta_cache.pop(key, None)
    for key in [k for k in _query_cache if k.startswith(f"{project_id}|")]:
        _query_cache.pop(key, None)
    del now


async def _cached_meta(project_id: str, kind: str, loader) -> Any:
    """元数据缓存读：``kind`` ∈ module_tree | versions。miss 时调 loader 并缓存。"""
    gen = _generation.get(project_id, 0)
    key = f"{project_id}|{kind}|{gen}"
    hit = _meta_cache.get(key)
    now = _time.monotonic()
    if hit and now - hit[0] < _META_TTL:
        return hit[1]
    value = await loader()
    _meta_cache[key] = (now, value)
    # 清掉同项目旧代次的残键
    for k in [k for k in _meta_cache if k.startswith(f"{project_id}|{kind}|") and k != key]:
        _meta_cache.pop(k, None)
    return value


def _cached_query_get(key: str) -> Any | None:
    hit = _query_cache.get(key)
    if hit and _time.monotonic() - hit[0] < _QUERY_TTL:
        return hit[1]
    if hit:
        _query_cache.pop(key, None)
    return None


def _cached_query_put(key: str, value: Any) -> None:
    _query_cache[key] = (_time.monotonic(), value)


# ── 两段式检索（Stage A 圈篇 → Stage B 精排）──────────────────────
#: 排序权重（元数据检索面）：命中字段 → 分值，score 是各命中字段权重之和。
#: 说明页最高——搜模块/版本时大纲入口排最前；标签精准等值次之。
#: 权重是**检索口径的契约**，调权重只改这里（前端展示按 score 归一即可）。
SEARCH_WEIGHTS = {
    "module_page": 80,     # 模块/版本说明页命中（doc_kind ∈ module/version）
    "tag_exact": 100,      # 标签整词等值命中（每命中一个 tag 计一次）
    "title_full": 60,      # 标题整段命中（q 原文 ILIKE title）
    "title": 40,           # 标题逐词命中
    "summary": 25,         # 简述命中
    "keyword_exact": 20,   # 关键词整词等值
    "function_point": 15,  # 功能点命中
    "module_path": 15,     # 模块名/路径命中
    "source": 10,          # 来源 type/url/note 命中
    "attachment": 10,      # 附件名命中
    "semantic": 30,        # 简述语义相似上限（按距离线性折算）
    "fresh": 2,            # updated_at 30 天内加的新鲜度分
}


async def search(project_id: str, q: str, *, top_k: int = DEFAULT_TOP_K,
                 offset: int = 0,
                 current_version_id: str | None = None,
                 version: str | None = None, version_scope: str = "with_global",
                 module_id: str | None = None,
                 tags: list[str] | None = None, keywords: list[str] | None = None,
                 function_points: list[str] | None = None, ownership: str | None = None,
                 source_type: str | None = None,
                 related_requirement_id: str | None = None,
                 status: str | None = None) -> list[dict[str, Any]]:
    """元数据检索（2026-11 需求体系定版）：**正文永不进检索面**——十万条量级下
    正文检索必然全表扫，简述/标签/关键词等 AI 属性就是正文的检索代理。

    命中面 = 标题 / 简述 / 标签 / 关键词 / 功能点 / 模块名+路径 / 来源 / 附件名 /
    说明文档标题。全部条件 **AND** 组合（q 逐词 AND、facet 与其他条件 AND）——
    「版本=v1.0.6 ∧ 模块=支付 ∧ 标签=登录」是三个独立收窄条件。

    条件：
    * ``q``：模糊文本，逐词 AND；命中面如上。
    * ``version``：版本号/名称/UUID（如 "v1.0.6"），先按 ``mc_version`` 解析再过滤；
      ``version_scope`` = exact（只该版本）| with_global（该版本 ∪ 全局，默认）。
    * ``module_id``：子树（本模块 + 全部子孙，走 ``mc_wiki_module.path`` 前缀）。
    * ``tags``/``keywords``/``function_points``：组内 AND（精准等值）。
    * ``source_type`` / ``related_requirement_id`` / ``status``：等值过滤。

    排序 = 各命中字段权重之和（:data:`SEARCH_WEIGHTS`），结果带 ``score`` 与
    ``matched``（命中字段列表）——agent 拿结果时知道为什么这条排前面。

    向量只增强精度：``summary_embedding``（简述语义相似）参与排序，缺席不阻断
    （ILIKE 是可用的基本盘）。缓存：查询缓存 30s（写时代次失效）。
    """
    if not (q or "").strip() and not any([tags, keywords, function_points, ownership,
                                          version, module_id, source_type,
                                          related_requirement_id, status,
                                          current_version_id]):
        return []

    # top_k 夹紧：负数/0/超大值一律归一（负数直接进 LIMIT 会让 PG 报错，超大会拖全表）。
    top_k = max(1, min(int(top_k or DEFAULT_TOP_K), 100))
    offset = max(0, int(offset or 0))

    # 查询缓存（条件归一化 key；写路径 _bump_generation 已把代次烧进 key）
    terms = [t for t in (q or "").replace("　", " ").split() if t][:6]
    cache_key = "|".join([
        "q", project_id, " ".join(terms), str(top_k), str(offset),
        current_version_id or "", version or "", version_scope, module_id or "",
        ",".join(sorted(tags or [])), ",".join(sorted(keywords or [])),
        ",".join(sorted(function_points or [])), ownership or "",
        source_type or "", related_requirement_id or "", status or "",
    ])
    cached = _cached_query_get(cache_key)
    if cached is not None:
        return cached

    has_vec = await vector_ready()
    q_vec = None
    if has_vec and (q or "").strip():
        # 项目没配 embedding 模型 → 语义相似降级缺席（ILIKE 照样命中，不 422）。
        try:
            vecs, _model = await embed_for_project(project_id, [q or " "])
            q_vec = vecs[0] if vecs else None
        except Exception as exc:  # noqa: BLE001
            logger.warning("[wiki] search embedding unavailable, fallback to text only: {}", exc)
            q_vec = None

    # ── 条件解析（版本词 / 模块子树）—— 元数据缓存 ──────────────
    async def _load_versions():
        pool0 = _pool()
        async with pool0.acquire() as conn0:
            return {
                str(r["id"]): r
                for r in await conn0.fetch(
                    "SELECT id, code, name, status FROM mc_version WHERE project_id = $1",
                    project_id,
                )
            }

    version_rows = await _cached_meta(project_id, "versions", _load_versions)
    # version 参数：UUID 直用；否则按 code/name 模糊解析（命中 1 个才生效，多个报歧义）。
    version_id_filter: str | None = None
    version_hint: str | None = None
    if version:
        v = str(version).strip()
        if v in version_rows:
            version_id_filter = v
        else:
            hits = [vid for vid, r in version_rows.items()
                    if v.lower() in str(r.get("code") or "").lower()
                    or v.lower() in str(r.get("name") or "").lower()]
            if len(hits) == 1:
                version_id_filter = hits[0]
            elif len(hits) > 1:
                raise ValueError(f"版本 {version!r} 匹配到 {len(hits)} 个版本（{[version_rows[h]['code'] for h in hits]}），请用完整版本号")
            else:
                version_hint = v  # 未解析到版本：当文本词进 q 的命中面（保底不空手）

    subtree_ids: list[str] | None = None
    if module_id:
        async def _load_module_tree():
            pool0 = _pool()
            async with pool0.acquire() as conn0:
                return {
                    str(r["id"]): {"parent_id": r["parent_id"], "path": r["path"], "name": r["name"]}
                    for r in await conn0.fetch(
                        "SELECT id, parent_id, path, name FROM mc_wiki_module WHERE project_id = $1",
                        project_id,
                    )
                }

        tree = await _cached_meta(project_id, "module_tree", _load_module_tree)
        if str(module_id) not in tree:
            raise LookupError(f"模块不存在: {module_id}")
        # 子树 = 本模块 + 全部子孙（path 前缀圈定；path 未回填的库退化为 BFS）。
        anchor_path = tree[str(module_id)].get("path")
        if anchor_path:
            subtree_ids = [
                mid for mid, m in tree.items()
                if mid == str(module_id)
                or (m.get("path") or "").startswith(anchor_path + " › ")
            ]
        else:
            subtree_ids = [str(module_id)]
            children_of: dict[str, list[str]] = {}
            for mid, m in tree.items():
                if m.get("parent_id"):
                    children_of.setdefault(str(m["parent_id"]), []).append(mid)
            frontier = [str(module_id)]
            while frontier:
                nxt = []
                for mid in frontier:
                    for child in children_of.get(mid, []):
                        if child not in subtree_ids:
                            subtree_ids.append(child)
                            nxt.append(child)
                frontier = nxt

    pool = _pool()
    _searchable = list(status and [status] or SEARCHABLE_STATUSES)
    _scope = list(SCOPE_VERSION_STATUSES)
    async with pool.acquire() as conn:
        # ── Stage A：元数据条件圈篇（正文不在任何谓词里）──
        args: list[Any] = [project_id, list(_searchable), list(_scope)]
        scope_pred = (
            "d.version_id IS NULL OR d.version_id IN "
            "(SELECT id FROM mc_version WHERE status = ANY($3::text[]))"
        )
        extra = ""
        if current_version_id:
            args.append(current_version_id)
            extra = f" OR d.version_id = ${len(args)}"
        where = [
            "d.project_id = $1",
            "d.status = ANY($2::text[])",
            f"({scope_pred}{extra})",
        ]
        # version 条件：exact=只该版本；with_global=该版本 ∪ 全局（NULL version_id）。
        vid_ph: str | None = None
        if version_id_filter:
            args.append(version_id_filter)
            vid_ph = f"${len(args)}"
            where.append(
                f"(d.version_id = {vid_ph})" if version_scope == "exact"
                else f"(d.version_id = {vid_ph} OR d.version_id IS NULL)"
            )
            # 按版本检索是「找这个版本的需求」——模块说明页是导航噪音，排除；
            # 版本说明页本身由下面的加权置顶。
            where.append("d.doc_kind <> 'module'")
        # module 子树（anchored 模块自己的说明页用 mid_ph 加权置顶）
        mid_ph: str | None = None
        if subtree_ids:
            args.append(subtree_ids)
            where.append(f"d.module_id = ANY(${len(args)}::uuid[])")
            args.append(str(module_id))
            mid_ph = f"${len(args)}"
        # facet 组内 AND（精准等值；组间也 AND）
        for col, vals in (("tags", tags), ("keywords", keywords),
                          ("function_points", function_points)):
            vals = [v for v in (vals or []) if v]
            for v in vals:
                args.append(_list_for_db([v]))
                where.append(f"d.{col} @> ${len(args)}::jsonb")
        if ownership:
            args.append(ownership)
            where.append(f"d.ownership = ${len(args)}")
        if source_type:
            args.append(str(source_type))
            where.append(f"d.source->>'type' = ${len(args)}")
        if related_requirement_id:
            args.append(str(related_requirement_id))
            where.append(f"(d.requirement_id = ${len(args)}::uuid OR d.id = ${len(args)}::uuid)")
        # 附件名进 where（命中面在 SELECT 里算 score）
        if terms:
            for term in terms:
                args.append(f"%{term}%")
                ph = f"${len(args)}"
                where.append(
                    f"(d.title ILIKE {ph} OR d.summary ILIKE {ph} "
                    f"OR d.tags::text ILIKE {ph} OR d.keywords::text ILIKE {ph} "
                    f"OR d.function_points::text ILIKE {ph} "
                    f"OR d.source::text ILIKE {ph} "
                    f"OR f.name ILIKE {ph} OR f.path ILIKE {ph} "
                    f"OR EXISTS (SELECT 1 FROM mc_wiki_doc_attachment a "
                    f"WHERE a.doc_id = d.id AND a.name ILIKE {ph}) "
                    f"OR d.id IN (SELECT d2.id FROM mc_wiki_doc d2 "
                    f"WHERE d2.requirement_id = d.id AND d2.title ILIKE {ph}))"
                )
        # 未解析到版本的版本词当文本兜底（code/name 不在 d.* 列里，这里靠 version_hint）
        if version_hint:
            args.append(f"%{version_hint}%")
            where.append(
                f"(d.version_id IN (SELECT id FROM mc_version WHERE project_id = $1 "
                f"AND (code ILIKE ${len(args)} OR name ILIKE ${len(args)})) "
                f"OR d.title ILIKE ${len(args)})"
            )
        where_sql = " AND ".join(where)

        # ── score / matched 在 SELECT 里逐字段计算（权重见 SEARCH_WEIGHTS）──
        W = SEARCH_WEIGHTS
        score_parts: list[str] = []
        matched_parts: list[str] = []
        def _score(weight: float, cond: str) -> str:
            return f"(CASE WHEN ({cond}) THEN {weight} ELSE 0 END)"

        # 文本逐词命中（AND 语义已保证全部词命中；这里算 per-field 分）
        term_conds: dict[str, list[str]] = {}
        ph_base = len(args)  # 前面 append 过的占位符数
        sem = "0"  # 无文本查询/无 embedding 时语义分恒为 0（SELECT 里始终可用）
        if terms:
            for i, term in enumerate(terms):
                args.append(f"%{term}%")
                ph = f"${len(args)}"
                term_conds.setdefault("title", []).append(f"d.title ILIKE {ph}")
                term_conds.setdefault("summary", []).append(f"d.summary ILIKE {ph}")
                term_conds.setdefault("keyword", []).append(f"d.keywords::text ILIKE {ph}")
                term_conds.setdefault("fpoint", []).append(f"d.function_points::text ILIKE {ph}")
                term_conds.setdefault("source", []).append(f"d.source::text ILIKE {ph}")
                term_conds.setdefault("module_path", []).append(f"f.name ILIKE {ph}")
                term_conds.setdefault("module_path", []).append(f"f.path ILIKE {ph}")
                term_conds.setdefault("attachment", []).append(
                    f"EXISTS (SELECT 1 FROM mc_wiki_doc_attachment a WHERE a.doc_id = d.id AND a.name ILIKE {ph})"
                )
                term_conds.setdefault("related_doc", []).append(
                    f"d.id IN (SELECT d2.id FROM mc_wiki_doc d2 WHERE d2.requirement_id = d.id AND d2.title ILIKE {ph})"
                )
            # tag 精准等值（首词）
            args.append(terms[0])
            tag_exact_ph = f"${len(args)}"
            score_parts.append(
                f"{W['tag_exact']} * (SELECT count(*) FROM jsonb_array_elements_text(d.tags) tg WHERE lower(tg) = lower({tag_exact_ph}))"
            )
            matched_parts.append(
                f"(CASE WHEN EXISTS (SELECT 1 FROM jsonb_array_elements_text(d.tags) tg WHERE lower(tg) = lower({tag_exact_ph})) THEN 'tag' END)"
            )
            args.append(q or "")
            title_full_ph = f"${len(args)}"
            score_parts.append(_score(W["title_full"], f"d.title ILIKE {title_full_ph}"))
            matched_parts.append(f"(CASE WHEN d.title ILIKE {title_full_ph} THEN 'title_full' END)")
            args.append(_vec_literal(q_vec) if q_vec else None)
            vec_ph = f"${len(args)}"
            sem = f"(CASE WHEN d.summary_embedding IS NULL OR {vec_ph}::halfvec({WIKI_EMBEDDING_DIM}) IS NULL THEN 0 ELSE GREATEST(0, {W['semantic']} * (1 - (d.summary_embedding <=> {vec_ph}::halfvec({WIKI_EMBEDDING_DIM})))) END)"
            score_parts.append(sem)

        def _merge(field: str, weight: float, matched_name: str) -> None:
            conds = term_conds.get(field)
            if not conds:
                return
            cond = " OR ".join(conds)
            score_parts.append(_score(weight, cond))
            matched_parts.append(f"(CASE WHEN ({cond}) THEN '{matched_name}' END)")

        _merge("title", W["title"], "title")
        _merge("summary", W["summary"], "summary")
        _merge("keyword", W["keyword_exact"], "keyword")
        _merge("fpoint", W["function_point"], "function_point")
        _merge("source", W["source"], "source")
        _merge("module_path", W["module_path"], "module_path")
        _merge("attachment", W["attachment"], "attachment")
        _merge("related_doc", W["source"], "related_doc")
        # 说明页加权 + 新鲜度
        score_parts.append(
            f"(CASE WHEN d.doc_kind IN ('module', 'version') THEN {W['module_page']} ELSE 0 END)"
        )
        matched_parts.append("(CASE WHEN d.doc_kind IN ('module', 'version') THEN 'doc_kind' END)")
        # 锚点说明页置顶：按模块子树检索时，被检索模块自己的说明页 +160（总 240，
        # 压过任意页面的文本命中）；按版本检索时版本说明页 +80（总 160）。
        if mid_ph:
            score_parts.append(f"(CASE WHEN d.module_id = {mid_ph}::uuid THEN 160 ELSE 0 END)")
        if vid_ph:
            score_parts.append(
                f"(CASE WHEN d.doc_kind = 'version' AND d.version_id = {vid_ph}::uuid THEN 80 ELSE 0 END)"
            )
        score_parts.append(
            f"(CASE WHEN d.updated_at > now() - interval '30 days' THEN {W['fresh']} ELSE 0 END)"
        )

        score_sql = " + ".join(score_parts) if score_parts else "0"
        matched_sql = "array_remove(ARRAY[" + ",".join(matched_parts) + "], NULL)"

        rows = await conn.fetch(
            f"""
            SELECT d.id, d.title, d.summary, d.tags, d.keywords, d.function_points, d.ownership,
                   d.module_id, d.doc_kind, d.requirement_id, d.source, d.status, d.updated_at,
                   f.name AS module_name, f.code AS module_code, f.path AS module_path,
                   ({score_sql}) AS score, {matched_sql} AS matched,
                   ({sem}) AS sem_score
            FROM mc_wiki_doc d
            LEFT JOIN mc_wiki_module f ON f.id = d.module_id
            WHERE {where_sql}
            ORDER BY score DESC, d.updated_at DESC
            LIMIT {int(top_k)} OFFSET {int(offset)}
            """,
            *args,
        )
    items: list[dict[str, Any]] = []
    for r in rows:
        matched = [m for m in (r.get("matched") or []) if m]
        items.append({
            "doc_id": str(r["id"]),
            "doc_title": r.get("title"),
            "summary": r.get("summary"),
            "tags": _json_list(r.get("tags")),
            "keywords": _json_list(r.get("keywords")),
            "function_points": _json_list(r.get("function_points")),
            "ownership": r.get("ownership"),
            "status": r.get("status"),
            "doc_kind": r.get("doc_kind") or "page",
            "requirement_id": str(r["requirement_id"]) if r.get("requirement_id") else None,
            "source": r.get("source") or {},
            "module_id": str(r["module_id"]) if r.get("module_id") else None,
            "module_name": r.get("module_name"),
            "module_code": r.get("module_code"),
            "module_path": r.get("module_path"),
            "score": float(r.get("score") or 0),
            "matched": matched,
            "sem_score": float(r.get("sem_score") or 0),
            "via": "metadata",
        })
    _cached_query_put(cache_key, items)
    return items

# ── 页面 CRUD（mc_wiki_doc）───────────────────────────────────────
def _doc_summary(r) -> dict:
    """mc_wiki_doc 行 → JSON（列表用，不含 text/content 大字段）。"""
    return {
        "id": str(r["id"]),
        "project_id": str(r["project_id"]) if r.get("project_id") else None,
        "version_id": str(r["version_id"]) if r.get("version_id") else None,
        "module_id": str(r["module_id"]) if r.get("module_id") else None,
        "module_name": r.get("module_name"),
        "module_code": r.get("module_code"),
        "module_path": r.get("module_path"),
        "doc_kind": r.get("doc_kind") or "page",
        "requirement_id": str(r["requirement_id"]) if r.get("requirement_id") else None,
        "source": r.get("source") or {},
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
        "review_status": r.get("review_status") or REVIEW_STATUS_DEFAULT,
        "current_snap_id": str(r["current_snap_id"]) if r.get("current_snap_id") else None,
        "doc_version": r.get("doc_version"),
        "text_length": r.get("text_length"),
        "chunk_count": int(r.get("chunk_count") or 0),
        "has_summary_embedding": r.get("has_summary_embedding"),
        "created_at": r.get("created_at"),
        "updated_at": r.get("updated_at"),
    }


_DOC_LIST_SELECT = """
    SELECT d.id, d.project_id, d.version_id, d.module_id, d.doc_kind, d.requirement_id, d.source,
           d.title, d.summary, d.tags, d.keywords,
           d.function_points, d.ownership, d.ai_status, d.ai_text_hash, d.ai_error,
           d.status, d.review_status, d.current_snap_id, d.doc_version, d.created_at, d.updated_at,
           f.name AS module_name, f.code AS module_code, f.path AS module_path,
           length(coalesce(d.text, '')) AS text_length,
           (SELECT count(*) FROM mc_wiki_chunk c WHERE c.doc_id = d.id) AS chunk_count,
           {has_vec} AS has_summary_embedding
    FROM mc_wiki_doc d
    LEFT JOIN mc_wiki_module f ON f.id = d.module_id
"""

#: 瘦身投影（compact）：思维导图 / 目录树 / 详情页侧栏只需要导航字段。
#: 869 页全量时整份 JSON ≈ 125KB（完整投影 200 页就要这么多），这里是它的 1/3；
#: ``length(text)`` 仍是 PostgreSQL 内计算，不把正文拉出来（TOAST 不解压）。
_DOC_NAV_SELECT = """
    SELECT d.id, d.project_id, d.module_id, d.doc_kind, d.requirement_id, d.title, d.summary, d.tags,
           d.ai_status, d.status, d.review_status, d.doc_version, d.updated_at,
           f.name AS module_name, f.code AS module_code, f.path AS module_path,
           length(coalesce(d.text, '')) AS text_length
    FROM mc_wiki_doc d
    LEFT JOIN mc_wiki_module f ON f.id = d.module_id
"""


def _doc_nav(r) -> dict:
    """mc_wiki_doc 行 → 导航用 JSON（不含 chunk 计数/向量/关键词等重字段）。"""
    return {
        "id": str(r["id"]),
        "project_id": str(r["project_id"]) if r.get("project_id") else None,
        "module_id": str(r["module_id"]) if r.get("module_id") else None,
        "module_name": r.get("module_name"),
        "module_code": r.get("module_code"),
        "title": r["title"],
        "summary": r.get("summary"),
        "tags": _json_list(r.get("tags")),
        "ai_status": r.get("ai_status"),
        "status": r["status"],
        "review_status": r.get("review_status") or REVIEW_STATUS_DEFAULT,
        "doc_version": r.get("doc_version"),
        "text_length": r.get("text_length"),
        "updated_at": r.get("updated_at"),
    }


async def get_doc(doc_id: str, *, with_text: bool = True) -> dict | None:
    """取单页面（默认带 text 全文与 content）。不存在返回 None。"""
    pool = _pool()
    ready = await vector_ready()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            f"""
            SELECT d.id, d.project_id, d.version_id, d.module_id, d.title, d.content, d.text,
                   d.summary, d.tags, d.keywords, d.function_points, d.ownership, d.ai_status,
                   d.ai_text_hash, d.ai_error, d.status, d.review_status, d.current_snap_id, d.doc_version,
                   d.created_at, d.updated_at, f.name AS module_name, f.code AS module_code,
                   length(coalesce(d.text, '')) AS text_length,
                   (SELECT count(*) FROM mc_wiki_chunk c WHERE c.doc_id = d.id) AS chunk_count,
                   (SELECT count(*) FROM mc_wiki_doc_comment cm WHERE cm.doc_id = d.id) AS comment_count,
                   {_has_vec_expr(ready)} AS has_summary_embedding
            FROM mc_wiki_doc d LEFT JOIN mc_wiki_module f ON f.id = d.module_id
            WHERE d.id = $1
            """,
            doc_id,
        )
    if row is None:
        return None
    doc = _doc_summary(row)
    doc["comment_count"] = int(row["comment_count"] or 0)
    doc["content"] = _json_obj(row["content"])
    if with_text:
        doc["text"] = row["text"]
    return doc


async def list_docs_nav(project_id: str) -> dict:
    """列项目全部页面的**导航投影**（kb.doc.list_nav）。

    工作台（思维导图/目录视图）与详情页侧栏只需要 title/模块/状态这些导航字段；
    完整投影（keywords/function_points/ownership/chunk 计数/向量标记）是详情编辑
    面板的职责，别在 869 页全量拉取时一起算。无分页——树视图需要全集组树，
    页面在服务端是短行（几百字节），一次拉全量比翻页便宜。
    """
    pool = _pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            f"{_DOC_NAV_SELECT} WHERE d.project_id = $1 ORDER BY d.updated_at DESC",
            project_id,
        )
    items = [_doc_nav(r) for r in rows]
    return {"items": items, "total": len(items)}


async def workspace(project_id: str) -> dict:
    """工作台/详情页聚合读：统计 + 模块树 + 导航页，**一次 HTTP 往返**。

    以前工作台要打 3 个请求、详情页打 5 个；单事件循环进程下每个请求都要排队等
    轮到自己（网关聊天流量会把循环整块卡住数百毫秒到数秒），请求数就是被卡住的
    机会数。聚合后工作台 1 个、详情页 2 个（详情正文仍单独走 kb.doc.get）。
    三个查询彼此独立，用 gather 并发跑（asyncpg 连接池各自取连接）。
    """
    stats, modules, docs = await asyncio.gather(
        project_wiki_stats(project_id),
        list_modules(project_id),
        list_docs_nav(project_id),
    )
    return {
        "stats": stats,
        "modules": modules["items"],
        "docs": docs["items"],
        "docs_total": docs["total"],
    }


async def list_docs(project_id: str, *, status: str | None = None, q: str | None = None,
                    tag: str | None = None, module_id: str | None = None,
                    version_id: str | None = None, doc_kind: str | None = None,
                    requirement_id: str | None = None,
                    review_status: str | None = None,
                    limit: int = 50, offset: int = 0) -> dict:
    """按项目列页面（含 AI 属性与 chunk 计数）。``q`` 对 title/summary ILIKE；
    ``tag`` 命中 tags（GIN 包含）；``module_id`` **子树过滤**（本模块+全部子孙，
    走 ``mc_wiki_module.path`` 前缀——agent 翻页消费版本/模块下需求的通道）；
    ``version_id``/``doc_kind``/``requirement_id`` 等值过滤；``review_status`` 按评审标签过滤。"""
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
    if module_id:
        # 子树：本模块 + 全部子孙（path 前缀；path 未回填的库退化为精确等值）。
        anchor = await get_module(module_id)
        anchor_path = (anchor or {}).get("path")
        if anchor_path:
            args.append(f"{anchor_path} › %")
            args.append(module_id)
            where.append(
                f"(f.path LIKE ${len(args) - 1} OR d.module_id = ${len(args)})"
            )
        else:
            args.append(module_id)
            where.append(f"d.module_id = ${len(args)}")
    if version_id:
        args.append(version_id)
        where.append(f"d.version_id = ${len(args)}")
    if doc_kind:
        args.append(doc_kind)
        where.append(f"d.doc_kind = ${len(args)}")
    if requirement_id:
        args.append(requirement_id)
        where.append(f"d.requirement_id = ${len(args)}")
    if review_status:
        args.append(review_status)
        where.append(f"d.review_status = ${len(args)}")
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
            f"SELECT count(*) FROM mc_wiki_doc d LEFT JOIN mc_wiki_module f ON f.id = d.module_id "
            f"WHERE {where_sql}", *args[:-2]
        )
    return {"items": [_doc_summary(r) for r in rows], "total": int(total or 0)}


async def create_doc(project_id: str, *, title: str | None = None, summary: str | None = None,
                     text: str | None = None, content: dict | None = None, status: str = "draft",
                     version_id: str | None = None, module_id: str | None = None,
                     created_by: str | None = None,
                     doc_kind: str = "page", requirement_id: str | None = None,
                     source: dict | None = None, tags: Any = None) -> dict:
    """建页面；有文本则直接分块入库。返回 ``{doc..., chunks, ingest_error?}``。

    ``summary``（简述）必填由方法层校验——检索索引核心字段，创建时就该写。
    embedding 未配置等摄入失败不回滚文档行（人读面先落住）。``module_id`` 可选，
    给了则校验模块存在且同项目（裸 UUID 无 FK）。

    需求体系（2026-11）：``doc_kind``（page/module/version）、``requirement_id``
    （说明文档挂需求）、``source``（figma/feishu/docx/xmind/manual + url/note）。
    ``doc_kind`` 非 page 时要求相应归属列（module 页要求 module_id、version 页要求
    version_id），且每模块/版本至多一篇说明页（部分唯一索引兜底，这里先显式查重）。
    """
    if status not in DOC_STATUSES:
        status = "draft"
    if doc_kind not in DOC_KINDS:
        raise ValueError(f"doc_kind={doc_kind!r} 不在允许集合 {list(DOC_KINDS)}")
    if text is None and content is not None:
        text = tiptap_json_to_text(content) or None
    source_val = _normalize_source(source)
    tags_val = _norm_str_list(tags, cap=24) if tags is not None else []
    pool = _pool()
    async with pool.acquire() as conn:
        await _require_project(conn, project_id)
        await _require_module_same_project(conn, project_id, module_id)
        await _require_version_same_project(conn, project_id, version_id)
        if doc_kind == "module":
            if not module_id:
                raise ValueError("模块说明页必须带 module_id（指向它说明的那个模块）")
            existing = await conn.fetchval(
                "SELECT id FROM mc_wiki_doc WHERE module_id = $1 AND doc_kind = 'module'",
                module_id,
            )
            if existing:
                raise ValueError(f"该模块已有说明页（doc={existing}），每模块至多一篇")
        if doc_kind == "version":
            if not version_id:
                raise ValueError("版本说明页必须带 version_id（指向它说明的那个版本）")
            existing = await conn.fetchval(
                "SELECT id FROM mc_wiki_doc WHERE version_id = $1 AND doc_kind = 'version'",
                version_id,
            )
            if existing:
                raise ValueError(f"该版本已有说明页（doc={existing}），每版本至多一篇")
        if requirement_id:
            req_doc = await conn.fetchrow(
                "SELECT id, project_id FROM mc_wiki_doc WHERE id = $1", requirement_id
            )
            if req_doc is None:
                raise LookupError(f"关联的需求页不存在: {requirement_id}")
            if str(req_doc["project_id"]) != str(project_id):
                raise ValueError("关联的需求页与说明文档不属于同一项目")
        row = await conn.fetchrow(
            """
            INSERT INTO mc_wiki_doc (id, project_id, version_id, module_id, doc_kind,
                                     requirement_id, source, title, summary, content, text, status,
                                     tags, keywords, function_points,
                                     doc_version, created_by, created_at, updated_at)
            VALUES (gen_random_uuid(), $1, $2, $3, $4, $5, $6::jsonb, $7, $8, $9::jsonb, $10, $11,
                    $12::jsonb, '[]'::jsonb, '[]'::jsonb,
                    1, $13, now(), now())
            RETURNING id
            """,
            project_id, version_id, module_id or None, doc_kind,
            requirement_id or None, json.dumps(source_val), title, summary,
            json.dumps(content or {"type": "doc", "content": []}),
            text, status, _list_for_db(tags_val), created_by,
        )
        doc_id = str(row["id"])
    chunks, ingest_error = await _ingest_quiet(project_id, doc_id, text or "")
    doc = await get_doc(doc_id)
    doc["chunks"] = chunks
    if ingest_error:
        doc["ingest_error"] = ingest_error
    _bump_generation(project_id)
    return doc


def _normalize_source(source: dict | None) -> dict:
    """来源结构化校验（入库即强制）：figma/feishu 必须有 url **或** note。

    ``note`` 承载「文档引用」形态（存量迁移常见：只有「飞书 02_卡册2.0.md#预览」
    或「Figma 29420:424812」而没有完整 URL）。两者都缺的 figma/feishu 一律拒绝。
    """
    if not source:
        return {}
    if not isinstance(source, dict):
        raise ValueError("source 必须是对象 {type, url?, note?}")
    stype = str(source.get("type") or "").strip()
    if stype not in SOURCE_TYPES:
        raise ValueError(f"source.type={stype!r} 不在允许集合 {list(SOURCE_TYPES)}")
    url = str(source.get("url") or "").strip()
    note = str(source.get("note") or "").strip()
    if stype in ("figma", "feishu") and not (url or note):
        raise ValueError(
            f"source.type={stype} 必须有 url（完整地址）或 note（文档名/节点号等引用线索）"
        )
    if stype == "manual" and not note:
        raise ValueError("source.type=manual 必须带 note（一句话来源说明）")
    if url and not url.startswith(("http://", "https://")):
        raise ValueError(f"source.url 必须是 http(s) 地址：{url!r}")
    return {"type": stype, **({"url": url} if url else {}), **({"note": note} if note else {})}


async def update_doc(doc_id: str, *, title: str | None = None, summary: str | None = None,
                     text: str | None = None, content: dict | None = None, status: str | None = None,
                     version_id: str | None = None, module_id: str | None = None,
                     review_status: str | None = None,
                     requirement_id: str | None = None,
                     source: dict | None = None,
                     tags: Any = None,
                     created_by: str | None = None) -> dict:
    """改页面。content 权威、text 投影；内容哈希不变→只改元数据；变了→重分块重嵌入 +
    doc_version+1 + 落快照。已发布文档改内容自动回落 checking。``module_id`` 非 None
    时改归属（挪模块/归「未归类」走 kb.doc.move_to_module 同链路）。``summary`` 非 None
    时更新简述（方法层保证非空；不强制每次编辑都传）。``review_status`` 是**纯展示**
    的评审标签（不改状态机、不动检索面），传值必须在 :data:`REVIEW_STATUSES` 内。

    需求体系（2026-11）：``requirement_id``（关联需求）、``source``（结构化校验同
    create_doc）、``tags``（非 None 时整体替换）——发布完整性闸门的补齐通道。
    """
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
        if summary is not None:
            args.append(summary); sets.append(f"summary = ${len(args)}")
        if content_given:
            args.append(json.dumps(content)); sets.append(f"content = ${len(args)}::jsonb")
        if status is not None:
            if status not in DOC_STATUSES:
                raise ValueError(f"status={status!r} 不在允许集合 {list(DOC_STATUSES)}")
            if status not in EDITABLE_STATUSES:
                # 发布闸门绕过防护：published/generating/archived 是发布/下架状态机的产物
                # （带完整性校验/向量生成/快照），update 直改会绕过 publish_doc 的五项闸门。
                raise ValueError(
                    f"status={status!r} 不能通过 update_doc 直接设置（只允许 draft|checking）；"
                    "发布走 kb.doc.publish（有完整性闸门 + 版本快照），撤回走 kb.doc.unpublish"
                )
            args.append(status); sets.append(f"status = ${len(args)}")
        if review_status is not None:
            if review_status not in REVIEW_STATUSES:
                raise ValueError(f"review_status={review_status!r} 不在允许集合 {list(REVIEW_STATUSES)}")
            args.append(review_status); sets.append(f"review_status = ${len(args)}")
        if version_id is not None:
            await _require_version_same_project(conn, project_id, version_id)
            args.append(version_id or None); sets.append(f"version_id = ${len(args)}")
        if module_id is not None:
            await _require_module_same_project(conn, project_id, module_id)
            args.append(module_id or None); sets.append(f"module_id = ${len(args)}")
        if requirement_id is not None:
            args.append(requirement_id or None); sets.append(f"requirement_id = ${len(args)}")
        if source is not None:
            args.append(json.dumps(_normalize_source(source))); sets.append(f"source = ${len(args)}::jsonb")
        if tags is not None:
            args.append(_list_for_db(_norm_str_list(tags, cap=24))); sets.append(f"tags = ${len(args)}::jsonb")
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
    _bump_generation(str(doc.get("project_id") or ""))
    return doc


async def delete_doc(doc_id: str) -> int:
    """删页面 + 其全部 chunk + 版本快照 + 溯源 + 评论 + 附件。返回 1/0。"""
    pool = _pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            row = await conn.fetchrow(
                "DELETE FROM mc_wiki_doc WHERE id = $1 RETURNING id, project_id", doc_id
            )
            if row is None:
                return 0
            await conn.execute("DELETE FROM mc_wiki_chunk WHERE doc_id = $1", doc_id)
            await conn.execute("DELETE FROM mc_wiki_doc_version WHERE doc_id = $1", doc_id)
            await conn.execute("DELETE FROM mc_wiki_review_flag WHERE source_doc_id = $1", doc_id)
            await conn.execute("DELETE FROM mc_wiki_doc_comment WHERE doc_id = $1", doc_id)
            await conn.execute("DELETE FROM mc_wiki_doc_attachment WHERE doc_id = $1", doc_id)
    _bump_generation(str(row["project_id"]))
    logger.info("[wiki] delete doc={} (chunks + versions + comments purged)", doc_id)
    return 1


async def _require_project(conn, project_id: str) -> dict:
    row = await conn.fetchrow("SELECT id, name FROM mc_projects WHERE id = $1", project_id)
    if row is None:
        raise LookupError(f"项目不存在: {project_id}")
    return dict(row)


async def _require_module_same_project(conn, project_id: str, module_id: str | None) -> None:
    """校验 module_id（可空=归「未归类」）：存在且与页面同项目。裸 UUID 无 FK，必须显式验。"""
    if not module_id:
        return
    row = await conn.fetchrow(
        "SELECT id, project_id FROM mc_wiki_module WHERE id = $1", module_id
    )
    if row is None:
        raise LookupError(f"模块不存在: {module_id}")
    if str(row["project_id"]) != str(project_id):
        raise ValueError("模块与页面不属于同一项目")


async def _require_version_same_project(conn, project_id: str, version_id: str | None) -> None:
    """校验 version_id（空=跳过）：存在且与页面同项目。裸 UUID 无 FK，必须显式验。"""
    if not version_id:
        return
    row = await conn.fetchrow(
        "SELECT id, project_id FROM mc_version WHERE id = $1", version_id
    )
    if row is None:
        raise LookupError(f"版本不存在: {version_id}")
    if str(row["project_id"]) != str(project_id):
        raise ValueError("版本与页面不属于同一项目")


def _expected_kind(parent: dict | None) -> str:
    """由父模块定子模块的 kind（层级语义固定，见 kb/models.py 头注释）：无父=域。"""
    if parent is None:
        return "domain"
    return "module" if parent["kind"] == "domain" else "submodule"


async def _refresh_module_paths(conn, project_id: str) -> None:
    """重算项目全部模块的物化路径（一条递归 CTE；模块量级小，写时就地刷）。

    ``path`` = 「域 › 模块 › 子模块」——建/改名/换父后调用；检索子树过滤与路径
    文本命中都靠它（不用每次递归展开子孙）。
    """
    await conn.execute(
        """WITH RECURSIVE tree AS (
            SELECT id, name::text AS path FROM mc_wiki_module
            WHERE project_id = $1 AND parent_id IS NULL
            UNION ALL
            SELECT m.id, t.path || ' › ' || m.name FROM mc_wiki_module m
            JOIN tree t ON m.parent_id = t.id
        )
        UPDATE mc_wiki_module m SET path = tree.path FROM tree WHERE m.id = tree.id""",
        project_id,
    )


# ── 业务模块树（mc_wiki_module；域→功能模块→子模块）────────────────
# **这是业务模块树，不是文件系统目录**（见 kb/models.py 头注释）。idiom 照
# testing_platform/assets/service.py 的统一目录（mc_test_catalog）：parent_id
# 自引用、order 同级排序；删模块级联删子模块，挂的页面 module_id 显式置 NULL
# 归「未归类」（无 FK 约束，DB 层不会自动 SET NULL）。

_MODULE_SELECT = """
    SELECT f.id, f.project_id, f.parent_id, f.kind, f.name, f.description, f.code, f.path,
           f."order", f.created_at, f.updated_at,
           (SELECT count(*) FROM mc_wiki_doc d WHERE d.module_id = f.id) AS doc_count
    FROM mc_wiki_module f
"""


def _module_summary(r) -> dict:
    """mc_wiki_module 行 → JSON（列表用）。"""
    return {
        "id": str(r["id"]),
        "project_id": str(r["project_id"]),
        "parent_id": str(r["parent_id"]) if r.get("parent_id") else None,
        "kind": r.get("kind") or "module",
        "name": r["name"],
        "description": r.get("description"),
        "code": r.get("code"),
        "path": r.get("path"),
        "order": int(r.get("order") or 0),
        "doc_count": int(r.get("doc_count") or 0),
        "created_at": r.get("created_at"),
        "updated_at": r.get("updated_at"),
    }


async def get_module(module_id: str) -> dict:
    """取单模块（含 doc_count）。不存在抛 LookupError。"""
    pool = _pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(f"{_MODULE_SELECT} WHERE f.id = $1", module_id)
    if row is None:
        raise LookupError(f"模块不存在: {module_id}")
    return _module_summary(row)


async def create_module(project_id: str, name: str, *, parent_id: str | None = None,
                        kind: str | None = None, description: str | None = None,
                        code: str | None = None, order: int = 0) -> dict:
    """建模块。父模块必须同项目；``kind`` 缺省按父模块层级推导（无父=domain，
    父=domain 则 module，父=module/submodule 则 submodule），显式传值时校验一致。

    ``code``（模块编号，如 MOD-xxx）项目内唯一（部分唯一索引兜底，这里先显式查重）。
    """
    if not (name or "").strip():
        raise ValueError("模块 name 必填")
    if code is not None:
        code = code.strip() or None
    pool = _pool()
    async with pool.acquire() as conn:
        await _require_project(conn, project_id)
        parent = None
        if parent_id:
            parent = await conn.fetchrow(
                "SELECT id, project_id, kind FROM mc_wiki_module WHERE id = $1", parent_id
            )
            if parent is None:
                raise LookupError(f"父模块不存在: {parent_id}")
            if str(parent["project_id"]) != str(project_id):
                raise ValueError("父模块与模块不属于同一项目")
        final_kind = kind or _expected_kind(parent)
        if final_kind not in MODULE_KINDS:
            raise ValueError(f"kind={final_kind!r} 不在允许集合 {list(MODULE_KINDS)}")
        if parent is not None and final_kind != _expected_kind(parent):
            raise ValueError(
                f"kind={final_kind!r} 与父模块层级不符（父 kind={parent['kind']}，应为 {_expected_kind(parent)}）"
            )
        if code:
            dup = await conn.fetchval(
                "SELECT id FROM mc_wiki_module WHERE project_id = $1 AND code = $2",
                project_id, code,
            )
            if dup is not None:
                raise ValueError(f"模块编号 code={code!r} 在本项目已存在")
        row = await conn.fetchrow(
            'INSERT INTO mc_wiki_module (id, project_id, parent_id, kind, name, description, code, "order", created_at, updated_at) '
            "VALUES (gen_random_uuid(), $1, $2, $3, $4, $5, $6, $7, now(), now()) RETURNING id",
            project_id, parent_id or None, final_kind, name.strip(), description, code, int(order or 0),
        )
        await _refresh_module_paths(conn, project_id)
    _bump_generation(project_id)
    return await get_module(str(row["id"]))


async def list_modules(project_id: str) -> dict:
    """按项目列全部模块（平铺，order + name 排序——前端组树）。"""
    pool = _pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            f'{_MODULE_SELECT} WHERE f.project_id = $1 ORDER BY f."order", f.name, f.created_at',
            project_id,
        )
    items = [_module_summary(r) for r in rows]
    return {"items": items, "total": len(items)}


async def module_paths(project_id: str) -> dict:
    """项目全部模块的**完整路径**（``{module_id: "域 › 模块 › 子模块"}``，带编号）。

    详情页头部要展示所属模块的全路径，前端不必拿平铺行自己拼——服务端一次拼好。
    """
    items = (await list_modules(project_id))["items"]
    by_id = {m["id"]: m for m in items}
    out: dict[str, str] = {}
    for m in items:
        parts: list[str] = []
        cur = m
        while cur is not None:
            parts.insert(0, f"{cur['name']}({cur['code']})" if cur.get("code") else cur["name"])
            cur = by_id.get(cur["parent_id"]) if cur.get("parent_id") else None
        out[m["id"]] = " › ".join(parts)
    return {"paths": out}


_UNSET = object()  # parent_id「未传」哨兵——与显式传 None（提为域）区分


async def update_module(module_id: str, *, name: str | None = None, order: int | None = None,
                        description: str | None = None, code: str | None = None,
                        parent_id: Any = _UNSET) -> dict:
    """改模块（改名/职责/编号/换父/排序）。换父做同项目校验 + 防循环（不能挂到自己的
    子孙下）；换父后 kind 按新父重推（子孙 kind 不级联刷新——树浅，路径展示为准）。"""
    pool = _pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT id, project_id, parent_id FROM mc_wiki_module WHERE id = $1", module_id
        )
        if row is None:
            raise LookupError(f"模块不存在: {module_id}")
        sets: list[str] = ["updated_at = now()"]
        args: list[Any] = []
        if name is not None:
            if not name.strip():
                raise ValueError("模块 name 不能为空")
            args.append(name.strip()); sets.append(f"name = ${len(args)}")
        if description is not None:
            args.append(description); sets.append(f"description = ${len(args)}")
        if code is not None:
            new_code = code.strip() or None
            if new_code:
                dup = await conn.fetchval(
                    "SELECT id FROM mc_wiki_module WHERE project_id = $1 AND code = $2 AND id <> $3",
                    row["project_id"], new_code, module_id,
                )
                if dup is not None:
                    raise ValueError(f"模块编号 code={new_code!r} 在本项目已存在")
            args.append(new_code); sets.append(f"code = ${len(args)}")
        if order is not None:
            args.append(int(order)); sets.append(f'"order" = ${len(args)}')
        if parent_id is not _UNSET:
            new_parent_id = (parent_id or None)
            new_kind = "domain"
            if new_parent_id:
                if str(new_parent_id) == str(row["id"]):
                    raise ValueError("模块不能把自己设为父模块")
                parent = await conn.fetchrow(
                    "SELECT id, project_id, parent_id, kind FROM mc_wiki_module WHERE id = $1",
                    new_parent_id,
                )
                if parent is None:
                    raise LookupError(f"父模块不存在: {parent_id}")
                if str(parent["project_id"]) != str(row["project_id"]):
                    raise ValueError("父模块与模块不属于同一项目")
                # 防循环：沿新父链向上走，遇到自己即成环。
                cursor = parent
                while cursor is not None:
                    if str(cursor["id"]) == str(row["id"]):
                        raise ValueError("模块不能挂到自己的子孙模块下（会成环）")
                    cursor = (
                        await conn.fetchrow(
                            "SELECT id, parent_id, kind FROM mc_wiki_module WHERE id = $1",
                            cursor["parent_id"],
                        )
                        if cursor["parent_id"]
                        else None
                    )
                new_kind = _expected_kind(parent)
            args.append(new_kind); sets.append(f"kind = ${len(args)}")
            args.append(new_parent_id); sets.append(f"parent_id = ${len(args)}")
        if not sets[1:]:  # 除 updated_at 外没有任何改动
            return await get_module(module_id)
        await conn.execute(
            f'UPDATE mc_wiki_module SET {", ".join(sets)} WHERE id = ${len(args) + 1}',
            *args, module_id,
        )
        await _refresh_module_paths(conn, str(row["project_id"]))
    _bump_generation(str(row["project_id"]))
    return await get_module(module_id)


async def delete_module(module_id: str) -> dict:
    """删模块：级联删全部子模块 + 挂的页面 module_id 显式置 NULL 归「未归类」。

    返回 ``{deleted: 删掉的模块数, docs_ungrouped: 归「未归类」的页面数}``。
    """
    pool = _pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow("SELECT id, project_id FROM mc_wiki_module WHERE id = $1", module_id)
        if row is None:
            raise LookupError(f"模块不存在: {module_id}")
        # BFS 收集本模块 + 全部子孙 id（项目模块量级小，全量拉回内存组树足够）。
        rows = await conn.fetch("SELECT id, parent_id FROM mc_wiki_module")
        children_of: dict[str, list[str]] = {}
        for r in rows:
            if r["parent_id"]:
                children_of.setdefault(str(r["parent_id"]), []).append(str(r["id"]))
        ids: list[str] = [str(row["id"])]
        frontier = [str(row["id"])]
        while frontier:
            nxt: list[str] = []
            for mid in frontier:
                for child in children_of.get(mid, []):
                    if child not in ids:
                        ids.append(child)
                        nxt.append(child)
            frontier = nxt
        async with conn.transaction():
            doc_rows = await conn.fetch(
                "UPDATE mc_wiki_doc SET module_id = NULL, updated_at = now() "
                "WHERE module_id = ANY($1::uuid[]) RETURNING id",
                ids,
            )
            module_rows = await conn.fetch(
                "DELETE FROM mc_wiki_module WHERE id = ANY($1::uuid[]) RETURNING id",
                ids,
            )
    _bump_generation(str(row["project_id"]))
    logger.info("[wiki] delete module={} (cascade={} docs_ungrouped={})",
                module_id, len(module_rows), len(doc_rows))
    return {"deleted": len(module_rows), "docs_ungrouped": len(doc_rows)}


async def move_doc(doc_id: str, module_id: str | None) -> dict:
    """挪页面到业务模块（``module_id=None``/空串 = 归「未归类」）。模块必须与页面同项目。"""
    pool = _pool()
    async with pool.acquire() as conn:
        doc = await conn.fetchrow(
            "SELECT id, project_id FROM mc_wiki_doc WHERE id = $1", doc_id
        )
        if doc is None:
            raise LookupError(f"页面不存在: {doc_id}")
        await _require_module_same_project(conn, str(doc["project_id"]), module_id)
        await conn.execute(
            "UPDATE mc_wiki_doc SET module_id = $2, updated_at = now() WHERE id = $1",
            doc_id, module_id or None,
        )
        _bump_generation(str(doc["project_id"]))
    return await get_doc(doc_id, with_text=False)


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


# ── 需求页附件（mc_wiki_doc_attachment；name 进检索面）────────────
async def add_doc_attachment(doc_id: str, *, name: str, url: str, kind: str = "file",
                             mime_type: str | None = None, size_bytes: int | None = None,
                             created_by: str | None = None) -> dict:
    """给页面挂附件（文件本体在 OSS，本表只存 URL/元数据）。``name`` 进检索面。"""
    if not (name or "").strip():
        raise ValueError("附件 name 必填")
    if not (url or "").strip():
        raise ValueError("附件 url 必填（先上传 OSS 拿 URL 再挂）")
    pool = _pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT id, project_id FROM mc_wiki_doc WHERE id = $1", doc_id
        )
        if row is None:
            raise LookupError(f"页面不存在: {doc_id}")
        ins = await conn.fetchrow(
            """
            INSERT INTO mc_wiki_doc_attachment
                (id, doc_id, project_id, name, url, kind, mime_type, size_bytes, created_by, created_at)
            VALUES (gen_random_uuid(), $1, $2, $3, $4, $5, $6, $7, $8, now())
            RETURNING id
            """,
            doc_id, row["project_id"], name.strip(), url.strip(), kind,
            mime_type, size_bytes, created_by,
        )
    _bump_generation(str(row["project_id"]))
    return {"id": str(ins["id"]), "doc_id": doc_id, "name": name.strip(), "url": url.strip(), "kind": kind}


async def list_doc_attachments(doc_id: str) -> list[dict]:
    """列页面附件（按创建时间）。"""
    pool = _pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT id, doc_id, name, url, kind, mime_type, size_bytes, created_at "
            "FROM mc_wiki_doc_attachment WHERE doc_id = $1 ORDER BY created_at",
            doc_id,
        )
    return [
        {
            "id": str(r["id"]), "doc_id": str(r["doc_id"]), "name": r["name"], "url": r["url"],
            "kind": r["kind"], "mime_type": r.get("mime_type"),
            "size_bytes": r.get("size_bytes"), "created_at": r.get("created_at"),
        }
        for r in rows
    ]


async def delete_doc_attachment(attachment_id: str) -> int:
    """删附件行（OSS 文件本体不动）。返回 1/0。"""
    pool = _pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "DELETE FROM mc_wiki_doc_attachment WHERE id = $1 RETURNING id", attachment_id
        )
    if row is not None:
        return 1
    return 0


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
                _bump_generation(project_id)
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
    失败→checking。旧版溯源标 review_needed。

    **完整性闸门**（2026-11 需求体系）：普通需求页（doc_kind=page）发布前必须带齐
    title/summary/tags(≥1)/version_id/module_id/source——这些是检索条件，缺了页面
    在组合检索里隐身。缺项报错逐条列出（agent 按报错补齐；缺版本先 version.create）。
    说明页（module/version）豁免 version/module 二项（它们自身就是归属）。
    """
    pool = _pool()
    async with pool.acquire() as conn:
        old = await conn.fetchrow(
            "SELECT id, project_id, title, content, text, summary, tags, keywords, "
            "       function_points, ownership, doc_version, status, current_snap_id, "
            "       doc_kind, version_id, module_id, source "
            "FROM mc_wiki_doc WHERE id = $1", doc_id,
        )
        if old is None:
            raise LookupError(f"页面不存在: {doc_id}")
        # ── 完整性闸门：缺什么列什么，报错文案给可执行动作 ──
        missing: list[str] = []
        if not (old["title"] or "").strip():
            missing.append("title（先在页面写标题）")
        if not (old["summary"] or "").strip():
            missing.append("summary（调 kb.doc.enrich 生成或手工补简述）")
        if not _json_list(old["tags"]):
            missing.append("tags（调 kb.doc.enrich 生成或手工补 1~6 个标签）")
        if (old["doc_kind"] or "page") == "page":
            if not old["version_id"]:
                missing.append("version_id（先调 version.create 建版本，再 kb.doc.update 带上）")
            if not old["module_id"]:
                missing.append("module_id（kb.doc.move_to_module 挂到业务模块树上）")
        if not (old["source"] or {}).get("type"):
            missing.append("source（kb.doc.update 带 {type: figma|feishu|docx|xmind|manual, url?/note?}）")
        if missing:
            raise ValueError("需求页不完整，补齐后再发布：" + "；".join(missing))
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
    _bump_generation(project_id)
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
            "WHERE id = $1 RETURNING id, project_id", doc_id,
        )
        if row is None:
            raise LookupError(f"页面不存在: {doc_id}")
        project_id = str(row["project_id"])
    _bump_generation(project_id)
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


# ── 页面评论（评审用；mc_wiki_doc_comment）───────────────────────
def _comment_dict(r) -> dict:
    """mc_wiki_doc_comment 行 → JSON。"""
    return {
        "id": str(r["id"]),
        "doc_id": str(r["doc_id"]),
        "project_id": str(r["project_id"]) if r.get("project_id") else None,
        "author_id": r["author_id"],
        "author_name": r.get("author_name"),
        "body": r["body"],
        "created_at": r.get("created_at"),
        "updated_at": r.get("updated_at"),
    }


async def add_comment(doc_id: str, body: str, *, author_id: str,
                      author_name: str | None = None) -> dict:
    """给页面加一条评论（评审用）。正文非空；作者 id/name 由方法层传入
    （HTTP 面从登录态取，MCP 面显式传）。"""
    text = (body or "").strip()
    if not text:
        raise ValueError("评论正文不能为空")
    pool = _pool()
    async with pool.acquire() as conn:
        doc = await conn.fetchrow("SELECT id, project_id FROM mc_wiki_doc WHERE id = $1", doc_id)
        if doc is None:
            raise LookupError(f"页面不存在: {doc_id}")
        row = await conn.fetchrow(
            "INSERT INTO mc_wiki_doc_comment (id, doc_id, project_id, author_id, author_name, body, created_at, updated_at) "
            "VALUES (gen_random_uuid(), $1, $2, $3, $4, $5, now(), now()) RETURNING id",
            doc_id, doc["project_id"], str(author_id), author_name, text,
        )
    return await get_comment(str(row["id"]))


async def get_comment(comment_id: str) -> dict:
    pool = _pool()
    async with pool.acquire() as conn:
        r = await conn.fetchrow("SELECT * FROM mc_wiki_doc_comment WHERE id = $1", comment_id)
    if r is None:
        raise LookupError(f"评论不存在: {comment_id}")
    return _comment_dict(r)


async def list_comments(doc_id: str, *, limit: int = 200, offset: int = 0) -> dict:
    """列某页面的评论（created_at ASC——评审时间线顺序读）。"""
    pool = _pool()
    limit = max(1, min(int(limit or 200), 500))
    offset = max(0, int(offset or 0))
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT * FROM mc_wiki_doc_comment WHERE doc_id = $1 "
            "ORDER BY created_at ASC LIMIT $2 OFFSET $3",
            doc_id, limit, offset,
        )
        total = await conn.fetchval("SELECT count(*) FROM mc_wiki_doc_comment WHERE doc_id = $1", doc_id)
    return {"items": [_comment_dict(r) for r in rows], "total": int(total or 0)}


async def delete_comment(comment_id: str, *, author_id: str | None = None) -> int:
    """删评论；``author_id`` 给了则只能删自己的（非本人 403 语义 → PermissionError）。"""
    pool = _pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT id, author_id FROM mc_wiki_doc_comment WHERE id = $1", comment_id
        )
        if row is None:
            raise LookupError(f"评论不存在: {comment_id}")
        if author_id is not None and str(row["author_id"]) != str(author_id):
            raise PermissionError("只能删除自己的评论")
        await conn.execute("DELETE FROM mc_wiki_doc_comment WHERE id = $1", comment_id)
    return 1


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
    "get_module", "create_module", "list_modules", "update_module", "delete_module",
    "module_paths",
    "move_doc",
    "project_wiki_stats",
    "publish_doc", "unpublish_doc", "resume_generating",
    "list_doc_versions", "get_doc_version", "restore_doc_version",
    "record_trace", "list_review_needed", "resolve_trace", "list_chunks",
    "add_comment", "get_comment", "list_comments", "delete_comment",
    "set_embedding_config", "set_ai_config",
    "migrate_kb_to_wiki",
    "DEFAULT_TOP_K", "DEFAULT_CHUNK_CHARS", "DEFAULT_CHUNK_OVERLAP",
    "STAGE_A_LIMIT", "DOC_STATUSES", "PUBLISHED_STATUSES", "REVIEW_NEEDED",
]