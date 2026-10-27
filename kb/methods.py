"""知识库维度（kb）能力面方法 —— ``kb.*``。

注册机制同测试域（``testing_platform/surface/methods.py`` 的 ``register_method``）：
一个 ``@register_method`` 装饰器同时生效于 HTTP（``POST /api/v1/testing/methods/kb.search``）
与 MCP（``tools/list`` / ``tools/call``）。本模块被 ``testing_platform.surface`` import
即注册（见该包 ``__init__.py``）。

Spike-A 落三个方法：
* ``kb.search``（read）：hybrid 检索，返回带 ``source_ref`` 的结果。
* ``kb.doc.ingest``（write）：把纯文本切块 + 向量化入库（默认 ``candidate``，过闸）。
* ``kb.update_embedding_config``（write）：项目级 embedding 模型选择（KB 设置页）。

其余（建库/源/页面 CRUD）留 spike 后按分期补。
"""
from __future__ import annotations

from typing import Any, Mapping

from testing_platform.surface.methods import (
    MethodNotFoundError,
    MethodParamError,
    register_method,
)

from . import service


@register_method(
    "kb.search",
    kind="read",
    description="知识库 hybrid 检索（FTS + 向量 + RRF），返回带 source_ref 的结果。",
    params_schema={
        "type": "object",
        "properties": {
            "kb_id": {"type": "string", "description": "知识库 UUID"},
            "q": {"type": "string", "description": "查询文本"},
            "top_k": {"type": "integer", "description": f"返回条数（默认 {service.DEFAULT_TOP_K}）"},
        },
        "required": ["kb_id", "q"],
    },
    returns_schema={
        "type": "object",
        "properties": {"items": {"type": "array"}},
    },
)
async def kb_search(params: Mapping[str, Any]) -> dict:
    kb_id = str(params["kb_id"])
    q = str(params["q"])
    top_k = int(params.get("top_k") or service.DEFAULT_TOP_K)
    items = await service.search(kb_id, q, top_k=top_k)
    return {"items": items}


@register_method(
    "kb.doc.ingest",
    kind="write",
    description="把纯文本切块 + 向量化入 mc_kb_chunk。默认 status=candidate（过闸）；人工上传可 confirmed。",
    params_schema={
        "type": "object",
        "properties": {
            "kb_id": {"type": "string", "description": "知识库 UUID"},
            "doc_id": {"type": "string", "description": "文档 UUID（chunk 归属）"},
            "text": {"type": "string", "description": "文档纯文本（分块输入）"},
            "source_id": {"type": "string", "description": "来源 UUID（溯源，可选）"},
            "status": {"type": "string", "description": "candidate|confirmed（默认 candidate）"},
        },
        "required": ["kb_id", "doc_id", "text"],
    },
    returns_schema={
        "type": "object",
        "properties": {"chunks": {"type": "integer"}},
    },
)
async def kb_doc_ingest(params: Mapping[str, Any]) -> dict:
    kb_id = str(params["kb_id"])
    doc_id = str(params["doc_id"])
    text = str(params["text"])
    source_id = params.get("source_id")
    status = str(params.get("status") or "candidate")
    if status not in ("candidate", "confirmed"):
        status = "candidate"
    n = await service.ingest_doc(kb_id, doc_id, text, source_id=source_id, status=status)
    return {"chunks": n}


@register_method(
    "kb.update_embedding_config",
    kind="write",
    description="配置知识库的项目级 embedding（模型名 + 平台 API key 的 id 引用，KB 设置页用）。换模型后旧向量维度不符自动失效，重新摄入生效。",
    params_schema={
        "type": "object",
        "properties": {
            "kb_id": {"type": "string", "description": "知识库 UUID"},
            "embedding_model": {"type": "string", "description": "模型名（须为 output_modalities 含 embedding 的模型）"},
            "api_key_id": {"type": "integer", "description": "平台 API key 的 id（引用 api_keys.id，非明文）"},
        },
        "required": ["kb_id", "embedding_model", "api_key_id"],
    },
    returns_schema={
        "type": "object",
        "properties": {
            "kb_id": {"type": "string"},
            "embedding_model": {"type": "string"},
            "api_key_id": {"type": "integer"},
        },
    },
)
async def kb_update_embedding_config(params: Mapping[str, Any]) -> dict:
    kb_id = str(params["kb_id"])
    model = str(params["embedding_model"]).strip()
    if not model:
        raise MethodParamError("embedding_model 不能为空")
    try:
        api_key_id = int(params["api_key_id"])
    except (TypeError, ValueError) as exc:
        raise MethodParamError("api_key_id 必须是整数（api_keys.id）") from exc
    from db import PostgresClient

    if PostgresClient.pool is None:
        raise RuntimeError("PG pool 未初始化")
    # 换模型 → 旧维度作废（下次调用自动学习新维度）。
    async with PostgresClient.pool.acquire() as conn:
        row = await conn.fetchrow(
            "UPDATE mc_kb SET embedding_model = $2, embedding_api_key_id = $3, embedding_dim = NULL, updated_at = now() "
            "WHERE id = $1 RETURNING id, embedding_model, embedding_api_key_id",
            kb_id, model, api_key_id,
        )
    if row is None:
        raise MethodNotFoundError(f"知识库不存在: {kb_id}")
    return {"kb_id": str(row["id"]), "embedding_model": row["embedding_model"], "api_key_id": row["embedding_api_key_id"]}


@register_method(
    "kb.create",
    kind="write",
    description="建知识库（项目容器）。code 自动 KB-xxxx；embedding_model 可后配。",
    params_schema={
        "type": "object",
        "properties": {
            "name": {"type": "string", "description": "知识库名称"},
            "description": {"type": "string", "description": "说明（可选）"},
            "embedding_model": {"type": "string", "description": "embedding 模型名（可选，可后用 kb.update_embedding_config 配）"},
            "visibility": {"type": "string", "description": "private|shared|public（默认 private）"},
        },
        "required": ["name"],
    },
    returns_schema={
        "type": "object",
        "properties": {"id": {"type": "string"}, "code": {"type": "string"}},
    },
)
async def kb_create(params: Mapping[str, Any]) -> dict:
    name = str(params["name"]).strip()
    if not name:
        raise MethodParamError("name 不能为空")
    visibility = str(params.get("visibility") or "private")
    if visibility not in ("private", "shared", "public"):
        visibility = "private"
    from db import PostgresClient

    if PostgresClient.pool is None:
        raise RuntimeError("PG pool 未初始化")
    async with PostgresClient.pool.acquire() as conn:
        # code = KB-{4位}，按当次已有最大序号 +1（spike 简化：并发碰撞概率极低）。
        cnt = await conn.fetchval("SELECT count(*) FROM mc_kb")
        code = f"KB-{int(cnt) + 1:04d}"
        row = await conn.fetchrow(
            "INSERT INTO mc_kb (id, code, name, description, embedding_model, visibility, status, version, created_at, updated_at) "
            "VALUES (gen_random_uuid(), $1, $2, $3, $4, $5, 'active', 1, now(), now()) RETURNING id, code",
            code, name, params.get("description"), params.get("embedding_model"), visibility,
        )
    return {"id": str(row["id"]), "code": row["code"]}


@register_method(
    "kb.list",
    kind="read",
    description="列知识库（含 embedding 配置与文档/chunk 计数）。",
    params_schema={
        "type": "object",
        "properties": {
            "owner_user_id": {"type": "string", "description": "按归属过滤（可选）"},
            "status": {"type": "string", "description": "active|archived（可选）"},
        },
    },
    returns_schema={
        "type": "object",
        "properties": {"items": {"type": "array"}},
    },
)
async def kb_list(params: Mapping[str, Any]) -> dict:
    from db import PostgresClient

    if PostgresClient.pool is None:
        raise RuntimeError("PG pool 未初始化")
    sql = """
        SELECT k.id, k.code, k.name, k.description, k.visibility, k.status,
               k.embedding_model, k.embedding_dim,
               (SELECT count(*) FROM mc_kb_doc d WHERE d.kb_id = k.id) AS doc_count,
               (SELECT count(*) FROM mc_kb_chunk c WHERE c.kb_id = k.id AND c.status = 'confirmed') AS chunk_count
        FROM mc_kb k WHERE 1=1
    """
    args: list[Any] = []
    if params.get("owner_user_id"):
        args.append(params["owner_user_id"])
        sql += f" AND k.owner_user_id = ${len(args)}"
    if params.get("status"):
        args.append(params["status"])
        sql += f" AND k.status = ${len(args)}"
    sql += " ORDER BY k.created_at DESC"
    async with PostgresClient.pool.acquire() as conn:
        rows = await conn.fetch(sql, *args)
    return {"items": [{**dict(r), "id": str(r["id"])} for r in rows]}


@register_method(
    "kb.get",
    kind="read",
    description="取知识库详情（含 embedding 配置）。API key 列表与 embedding 模型列表前端走现成 admin 接口（/admin/config/api-keys、/admin/model-metadata），不在此重复。",
    params_schema={
        "type": "object",
        "properties": {"kb_id": {"type": "string", "description": "知识库 UUID"}},
        "required": ["kb_id"],
    },
    returns_schema={
        "type": "object",
        "properties": {"kb": {"type": "object"}},
    },
)
async def kb_get(params: Mapping[str, Any]) -> dict:
    from db import PostgresClient

    if PostgresClient.pool is None:
        raise RuntimeError("PG pool 未初始化")
    # 详情 + 统计走 service.get_kb（一条 SQL 三个 count：doc/chunk/confirmed）。
    kb = await service.get_kb(str(params["kb_id"]))
    if kb is None:
        raise MethodNotFoundError(f"知识库不存在: {params['kb_id']}")
    return {"kb": kb}


@register_method(
    "kb.doc.create",
    kind="write",
    description="创建文档（title+text/content+status）；有文本则直接分块入库（草稿恒 candidate；发布态才可 confirmed）。",
    params_schema={
        "type": "object",
        "properties": {
            "kb_id": {"type": "string", "description": "知识库 UUID"},
            "title": {"type": "string", "description": "标题（可选）"},
            "text": {"type": "string", "description": "纯文本（分块输入，可选）"},
            "content": {"type": "object", "description": "Tiptap JSON（可选）"},
            "status": {"type": "string", "description": "draft|published|active|archived（默认 draft）"},
            "folder_id": {"type": "string", "description": "归属目录 UUID（可选）"},
            "source_id": {"type": "string", "description": "来源 UUID（可选）"},
            "created_by": {"type": "string", "description": "创建人 UUID（可选）"},
            "chunk_status": {"type": "string", "description": "candidate|confirmed（默认 candidate；草稿恒 candidate）"},
        },
        "required": ["kb_id"],
    },
    returns_schema={
        "type": "object",
        "properties": {"id": {"type": "string"}, "chunks": {"type": "integer"},
                       "ingest_error": {"type": "string", "description": "分块失败原因（可选）"}},
    },
)
async def kb_doc_create(params: Mapping[str, Any]) -> dict:
    kb_id = str(params["kb_id"])
    return await service.create_doc(
        kb_id,
        title=params.get("title"),
        text=params.get("text"),
        content=params.get("content"),
        status=str(params.get("status") or "draft"),
        folder_id=params.get("folder_id"),
        source_id=params.get("source_id"),
        created_by=params.get("created_by"),
        chunk_status=str(params.get("chunk_status") or "candidate"),
    )


@register_method(
    "kb.doc.list",
    kind="read",
    description="按 KB 列文档（含 chunk 计数）。folder_id 精确匹配（子树过滤前端做）。",
    params_schema={
        "type": "object",
        "properties": {
            "kb_id": {"type": "string", "description": "知识库 UUID"},
            "folder_id": {"type": "string", "description": "归属目录 UUID（可选）"},
            "status": {"type": "string", "description": "draft|published|active|archived（可选）"},
            "q": {"type": "string", "description": "标题模糊搜索（可选）"},
            "limit": {"type": "integer", "description": "分页大小（默认 50）"},
            "offset": {"type": "integer", "description": "分页偏移（默认 0）"},
        },
        "required": ["kb_id"],
    },
    returns_schema={
        "type": "object",
        "properties": {"items": {"type": "array"}, "total": {"type": "integer"}},
    },
)
async def kb_doc_list(params: Mapping[str, Any]) -> dict:
    kb_id = str(params["kb_id"])
    return await service.list_docs(
        kb_id,
        folder_id=params.get("folder_id"),
        status=params.get("status"),
        q=params.get("q"),
        limit=int(params.get("limit") or 50),
        offset=int(params.get("offset") or 0),
    )


@register_method(
    "kb.doc.get",
    kind="read",
    description="取单文档详情（含 text 全文与 content Tiptap）。",
    params_schema={
        "type": "object",
        "properties": {"doc_id": {"type": "string", "description": "文档 UUID"}},
        "required": ["doc_id"],
    },
    returns_schema={
        "type": "object",
        "properties": {"id": {"type": "string"}, "kb_id": {"type": "string"},
                       "text": {"type": "string"}, "content": {"type": "object"}},
    },
)
async def kb_doc_get(params: Mapping[str, Any]) -> dict:
    doc = await service.get_doc(str(params["doc_id"]))
    if doc is None:
        raise MethodNotFoundError(f"文档不存在: {params['doc_id']}")
    return doc


@register_method(
    "kb.doc.update",
    kind="write",
    description="改文档。给了 content（Tiptap JSON）就以它派生 text（text 参数被忽略）；"
                "只给 text 则按纯文本保存。内容哈希不变→只改元数据不重嵌入；变了→删旧 chunk "
                "重分块重嵌入（人工保存默认 confirmed）+ version+1 + 落版本快照。",
    params_schema={
        "type": "object",
        "properties": {
            "doc_id": {"type": "string", "description": "文档 UUID"},
            "title": {"type": "string", "description": "新标题（可选）"},
            "text": {"type": "string", "description": "新文本（可选，空串=清空；给 content 时被忽略）"},
            "content": {"type": "object", "description": "新 Tiptap JSON（可选；给了就以 tiptap_json_to_text 派生 text）"},
            "status": {"type": "string", "description": "draft|published|active|archived（可选）"},
            "folder_id": {"type": "string", "description": "新目录 UUID（可选）"},
            "chunk_status": {"type": "string", "description": "candidate|confirmed（默认 candidate；草稿恒 candidate）"},
            "created_by": {"type": "string", "description": "操作人 UUID（落版本快照用，可选）"},
        },
        "required": ["doc_id"],
    },
    returns_schema={
        "type": "object",
        "properties": {"id": {"type": "string"}, "chunks": {"type": "integer"},
                       "version_changed": {"type": "boolean"},
                       "ingest_error": {"type": "string", "description": "分块失败原因（可选）"}},
    },
)
async def kb_doc_update(params: Mapping[str, Any]) -> dict:
    return await service.update_doc(
        str(params["doc_id"]),
        title=params.get("title"),
        text=params.get("text"),
        content=params.get("content"),
        status=params.get("status"),
        folder_id=params.get("folder_id"),
        chunk_status=str(params.get("chunk_status") or "candidate"),
        created_by=params.get("created_by"),
    )


@register_method(
    "kb.doc.version.list",
    kind="read",
    description="列文档版本快照（version DESC，不含 content/text 大字段；每次内容有实质"
                "变更的保存落一条）。",
    params_schema={
        "type": "object",
        "properties": {
            "doc_id": {"type": "string", "description": "文档 UUID"},
            "limit": {"type": "integer", "description": "分页大小（默认 50）"},
            "offset": {"type": "integer", "description": "分页偏移（默认 0）"},
        },
        "required": ["doc_id"],
    },
    returns_schema={
        "type": "object",
        "properties": {"items": {"type": "array"}, "total": {"type": "integer"}},
    },
)
async def kb_doc_version_list(params: Mapping[str, Any]) -> dict:
    return await service.list_doc_versions(
        str(params["doc_id"]),
        limit=int(params.get("limit") or 50),
        offset=int(params.get("offset") or 0),
    )


@register_method(
    "kb.doc.restore",
    kind="write",
    description="恢复文档到某版本快照 = 用旧 content 走一遍保存链路（生成**新** version "
                "快照并按需重嵌入），不回滚 version 指针（Confluence 语义）。",
    params_schema={
        "type": "object",
        "properties": {
            "doc_id": {"type": "string", "description": "文档 UUID"},
            "version": {"type": "integer", "description": "目标版本号（kb.doc.version.list 里取）"},
            "chunk_status": {"type": "string", "description": "candidate|confirmed（默认 candidate；草稿恒 candidate）"},
            "created_by": {"type": "string", "description": "操作人 UUID（可选）"},
        },
        "required": ["doc_id", "version"],
    },
    returns_schema={
        "type": "object",
        "properties": {"id": {"type": "string"}, "chunks": {"type": "integer"},
                       "version_changed": {"type": "boolean"}},
    },
)
async def kb_doc_restore(params: Mapping[str, Any]) -> dict:
    return await service.restore_doc_version(
        str(params["doc_id"]),
        int(params["version"]),
        chunk_status=str(params.get("chunk_status") or "candidate"),
        created_by=params.get("created_by"),
    )


@register_method(
    "kb.doc.delete",
    kind="write",
    description="删文档 + 其全部 chunk。",
    params_schema={
        "type": "object",
        "properties": {"doc_id": {"type": "string", "description": "文档 UUID"}},
        "required": ["doc_id"],
    },
    returns_schema={
        "type": "object",
        "properties": {"deleted": {"type": "integer"}},
    },
)
async def kb_doc_delete(params: Mapping[str, Any]) -> dict:
    deleted = await service.delete_doc(str(params["doc_id"]))
    return {"deleted": deleted}


@register_method(
    "kb.doc.publish",
    kind="write",
    description="发布文档 = 人审通过：落当前版本快照 + status→published + current_version_id 更新 "
                "+ chunk 直进 confirmed（草稿 chunk 不进检索池，发布后进）。旧版下游产物标「待复核」。",
    params_schema={
        "type": "object",
        "properties": {
            "doc_id": {"type": "string", "description": "文档 UUID"},
            "created_by": {"type": "string", "description": "操作人 UUID（落快照用，可选）"},
        },
        "required": ["doc_id"],
    },
    returns_schema={
        "type": "object",
        "properties": {"id": {"type": "string"}, "status": {"type": "string"},
                       "current_version_id": {"type": "string"},
                       "published_version": {"type": "integer"},
                       "review_flagged": {"type": "integer"}},
    },
)
async def kb_doc_publish(params: Mapping[str, Any]) -> dict:
    return await service.publish_doc(str(params["doc_id"]), created_by=params.get("created_by"))


@register_method(
    "kb.doc.unpublish",
    kind="write",
    description="撤回发布：status→draft + current_version_id 置空（打回再改用）。",
    params_schema={
        "type": "object",
        "properties": {"doc_id": {"type": "string", "description": "文档 UUID"}},
        "required": ["doc_id"],
    },
    returns_schema={"type": "object", "properties": {"id": {"type": "string"}, "status": {"type": "string"}}},
)
async def kb_doc_unpublish(params: Mapping[str, Any]) -> dict:
    return await service.unpublish_doc(str(params["doc_id"]))


@register_method(
    "kb.trace.record",
    kind="write",
    description="下游产物生成时记录溯源行（基于某 KB 文档的已发布版本生成）。KB 文档发布新版时，"
                "该行被自动标 review_needed（待复核）——只标记，不自动改下游。",
    params_schema={
        "type": "object",
        "properties": {
            "kb_id": {"type": "string", "description": "知识库 UUID"},
            "source_doc_id": {"type": "string", "description": "来源 KB 文档 UUID"},
            "source_version_id": {"type": "string", "description": "来源版本快照 id（取当时 current_version_id，可选）"},
            "target_type": {"type": "string", "description": "下游产物类型（如 case/requirement/doc）"},
            "target_id": {"type": "string", "description": "下游产物 id"},
            "reason": {"type": "string", "description": "说明（可选）"},
        },
        "required": ["kb_id", "source_doc_id", "target_type", "target_id"],
    },
    returns_schema={"type": "object", "properties": {"id": {"type": "string"}, "state": {"type": "string"}}},
)
async def kb_trace_record(params: Mapping[str, Any]) -> dict:
    return await service.record_trace(
        kb_id=str(params["kb_id"]),
        source_doc_id=str(params["source_doc_id"]),
        source_version_id=(str(params["source_version_id"]) if params.get("source_version_id") else None),
        target_type=str(params["target_type"]),
        target_id=str(params["target_id"]),
        reason=params.get("reason"),
    )


@register_method(
    "kb.review.list",
    kind="read",
    description="列「待复核」溯源行（下游产物基于旧版 KB 生成，需人工复核）。",
    params_schema={
        "type": "object",
        "properties": {
            "kb_id": {"type": "string", "description": "知识库 UUID（可选）"},
            "source_doc_id": {"type": "string", "description": "来源文档 UUID（可选）"},
            "target_type": {"type": "string", "description": "下游产物类型（可选）"},
            "limit": {"type": "integer", "description": "分页大小（默认 100）"},
            "offset": {"type": "integer", "description": "分页偏移（默认 0）"},
        },
    },
    returns_schema={"type": "object", "properties": {"items": {"type": "array"}, "total": {"type": "integer"}}},
)
async def kb_review_list(params: Mapping[str, Any]) -> dict:
    return await service.list_review_needed(
        kb_id=params.get("kb_id"),
        source_doc_id=params.get("source_doc_id"),
        target_type=params.get("target_type"),
        limit=int(params.get("limit") or 100),
        offset=int(params.get("offset") or 0),
    )


@register_method(
    "kb.review.resolve",
    kind="write",
    description="人工处置溯源行：复核完成回 ok，或标 review_needed/dismissed。",
    params_schema={
        "type": "object",
        "properties": {
            "trace_id": {"type": "string", "description": "溯源行 UUID"},
            "state": {"type": "string", "description": "ok|review_needed|dismissed"},
            "reason": {"type": "string", "description": "说明（可选）"},
        },
        "required": ["trace_id", "state"],
    },
    returns_schema={"type": "object", "properties": {"id": {"type": "string"}, "state": {"type": "string"}}},
)
async def kb_review_resolve(params: Mapping[str, Any]) -> dict:
    return await service.resolve_trace(
        str(params["trace_id"]), state=str(params["state"]), reason=params.get("reason")
    )


@register_method(
    "kb.chunk.list",
    kind="read",
    description="列 chunk（按 doc 或 kb，含 status 与所属文档标题，供审核面板展示）。",
    params_schema={
        "type": "object",
        "properties": {
            "kb_id": {"type": "string", "description": "知识库 UUID（可选）"},
            "doc_id": {"type": "string", "description": "文档 UUID（可选）"},
            "status": {"type": "string", "description": "candidate|confirmed（可选）"},
            "limit": {"type": "integer", "description": "分页大小（默认 100）"},
            "offset": {"type": "integer", "description": "分页偏移（默认 0）"},
        },
    },
    returns_schema={
        "type": "object",
        "properties": {"items": {"type": "array"}, "total": {"type": "integer"}},
    },
)
async def kb_chunk_list(params: Mapping[str, Any]) -> dict:
    return await service.list_chunks(
        kb_id=params.get("kb_id"),
        doc_id=params.get("doc_id"),
        status=params.get("status"),
        limit=int(params.get("limit") or 100),
        offset=int(params.get("offset") or 0),
    )


@register_method(
    "kb.chunk.review",
    kind="write",
    description="批量审 chunk：confirm 升 confirmed / reject 删除。只动 candidate。",
    params_schema={
        "type": "object",
        "properties": {
            "chunk_ids": {"type": "array", "items": {"type": "string"},
                          "description": "chunk UUID 列表（可选）"},
            "doc_id": {"type": "string", "description": "文档 UUID（可选，审该 doc 全部 candidate）"},
            "kb_id": {"type": "string", "description": "知识库 UUID（可选，审该 kb 全部 candidate）"},
            "action": {"type": "string", "description": "confirm|reject"},
        },
        "required": ["action"],
    },
    returns_schema={
        "type": "object",
        "properties": {"confirmed": {"type": "integer"}, "deleted": {"type": "integer"}},
    },
)
async def kb_chunk_review(params: Mapping[str, Any]) -> dict:
    chunk_ids = params.get("chunk_ids") or []
    return await service.review_chunks(
        chunk_ids,
        str(params["action"]),
        doc_id=params.get("doc_id"),
        kb_id=params.get("kb_id"),
    )


@register_method(
    "kb.folder.list",
    kind="read",
    description="列 KB 目录（type='kb'，复用 mc_test_catalog 树）。",
    params_schema={
        "type": "object",
        "properties": {"kb_id": {"type": "string", "description": "知识库 UUID"}},
        "required": ["kb_id"],
    },
    returns_schema={
        "type": "object",
        "properties": {"folders": {"type": "array"}},
    },
)
async def kb_folder_list(params: Mapping[str, Any]) -> dict:
    folders = await service.list_folders(str(params["kb_id"]))
    return {"folders": folders}


@register_method(
    "kb.folder.create",
    kind="write",
    description="建 KB 目录（父目录必须同 KB 同 type='kb'，跨类型挂靠拒绝）。",
    params_schema={
        "type": "object",
        "properties": {
            "kb_id": {"type": "string", "description": "知识库 UUID"},
            "name": {"type": "string", "description": "目录名"},
            "parent_id": {"type": "string", "description": "父目录 UUID（空=根）"},
        },
        "required": ["kb_id", "name"],
    },
    returns_schema={
        "type": "object",
        "properties": {"id": {"type": "string"}, "name": {"type": "string"}},
    },
)
async def kb_folder_create(params: Mapping[str, Any]) -> dict:
    return await service.create_folder(
        str(params["kb_id"]), str(params["name"]), parent_id=params.get("parent_id")
    )


@register_method(
    "kb.folder.update",
    kind="write",
    description="改 KB 目录（改名/换父/排序）；换父做防循环 + 同 type 校验。",
    params_schema={
        "type": "object",
        "properties": {
            "folder_id": {"type": "string", "description": "目录 UUID"},
            "name": {"type": "string", "description": "新名称（可选）"},
            "parent_id": {"type": ["string", "null"], "description": "新父目录（null=归根）"},
            "order": {"type": "integer", "description": "新排序（可选）"},
        },
        "required": ["folder_id"],
    },
    returns_schema={
        "type": "object",
        "properties": {"id": {"type": "string"}, "name": {"type": "string"}},
    },
)
async def kb_folder_update(params: Mapping[str, Any]) -> dict:
    kwargs: dict[str, Any] = {}
    if "name" in params:
        kwargs["name"] = params["name"]
    if "parent_id" in params:
        kwargs["parent_id"] = params["parent_id"]  # null = 归根
    if "order" in params:
        kwargs["order"] = params["order"]
    return await service.update_folder(str(params["folder_id"]), **kwargs)


@register_method(
    "kb.folder.delete",
    kind="write",
    description="删 KB 目录（级联删子目录；挂其下的文档 folder_id 置 NULL 归根，文档不删）。",
    params_schema={
        "type": "object",
        "properties": {"folder_id": {"type": "string", "description": "目录 UUID"}},
        "required": ["folder_id"],
    },
    returns_schema={
        "type": "object",
        "properties": {"deleted": {"type": "integer"}},
    },
)
async def kb_folder_delete(params: Mapping[str, Any]) -> dict:
    deleted = await service.delete_folder(str(params["folder_id"]))
    return {"deleted": int(deleted)}


__all__ = ["kb_search", "kb_doc_ingest", "kb_update_embedding_config",
           "kb_create", "kb_list", "kb_get",
           "kb_doc_create", "kb_doc_list", "kb_doc_get", "kb_doc_update", "kb_doc_delete",
           "kb_doc_publish", "kb_doc_unpublish",
           "kb_trace_record", "kb_review_list", "kb_review_resolve",
           "kb_doc_version_list", "kb_doc_restore",
           "kb_chunk_list", "kb_chunk_review",
           "kb_folder_list", "kb_folder_create", "kb_folder_update", "kb_folder_delete"]
