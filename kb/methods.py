"""Wiki 维度（kb 包）能力面方法 —— ``kb.*``。

一次到位重做（2026-10-31）：

* 砍掉容器（``kb.create/list/get``）与目录（``kb.folder.*``）与 chunk 审核闸门
  （``kb.chunk.review``）——wiki 直接绑项目，不需要建库/选库/目录树。
* 方法入参 ``kb_id`` → ``project_id``（检索/摄入/CRUD/发布 全部）。
* 新增 ``kb.doc.enrich``（独立按钮：AI 生成五属性 + 锚向量）与
  ``kb.doc.save_ai_fields``（人就地改 AI 属性）。
* 新增 ``kb.update_embedding_config`` / ``kb.update_ai_config``（项目级配置）。

注册机制同测试域（``register_method``）：一个 ``@register_method`` 同时生效于
HTTP（``POST /api/v1/testing/methods/kb.search``）与 MCP（``tools/list`` / ``tools/call``）。
本模块被 ``testing_platform.surface`` import 即注册（见该包 ``__init__.py``）。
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
    description="项目 wiki hybrid 两段式检索（Stage A 元数据+锚向量圈篇 → Stage B chunk HNSW+FTS→RRF）。"
                "检索池 = 全局文档（version 未挂/released）∪ 当前版本文档；草稿/查稿/生成中不进池。",
    params_schema={
        "type": "object",
        "properties": {
            "project_id": {"type": "string", "description": "项目 UUID"},
            "q": {"type": "string", "description": "查询文本"},
            "top_k": {"type": "integer", "description": f"返回条数（默认 {service.DEFAULT_TOP_K}）"},
            "current_version_id": {"type": "string", "description": "显式并入的当前版本 UUID（可选）"},
            "tags": {"type": "array", "items": {"type": "string"}, "description": "标签 facet 硬过滤（可选）"},
            "keywords": {"type": "array", "items": {"type": "string"}, "description": "关键词 facet（可选）"},
            "function_points": {"type": "array", "items": {"type": "string"}, "description": "功能点 facet（可选）"},
            "ownership": {"type": "string", "description": "归属 facet（可选）"},
        },
        "required": ["project_id", "q"],
    },
    returns_schema={"type": "object", "properties": {"items": {"type": "array"}}},
)
async def kb_search(params: Mapping[str, Any]) -> dict:
    items = await service.search(
        str(params["project_id"]),
        str(params["q"]),
        top_k=int(params.get("top_k") or service.DEFAULT_TOP_K),
        current_version_id=params.get("current_version_id") or None,
        tags=params.get("tags"),
        keywords=params.get("keywords"),
        function_points=params.get("function_points"),
        ownership=params.get("ownership"),
    )
    return {"items": items}


@register_method(
    "kb.doc.ingest",
    kind="write",
    description="把纯文本切块 + 向量化入 mc_wiki_chunk（按项目配置 embedding）。",
    params_schema={
        "type": "object",
        "properties": {
            "project_id": {"type": "string", "description": "项目 UUID"},
            "doc_id": {"type": "string", "description": "页面 UUID（chunk 归属）"},
            "text": {"type": "string", "description": "页面纯文本（分块输入）"},
        },
        "required": ["project_id", "doc_id", "text"],
    },
    returns_schema={"type": "object", "properties": {"chunks": {"type": "integer"}}},
)
async def kb_doc_ingest(params: Mapping[str, Any]) -> dict:
    n = await service.ingest_doc(
        str(params["project_id"]), str(params["doc_id"]), str(params["text"])
    )
    return {"chunks": n}


@register_method(
    "kb.update_embedding_config",
    kind="write",
    description="配项目级 wiki embedding（模型名 + 平台 API key id）。换模型→旧向量须全量重刷。",
    params_schema={
        "type": "object",
        "properties": {
            "project_id": {"type": "string", "description": "项目 UUID"},
            "embedding_model": {"type": "string", "description": "模型名（须 output_modalities 含 embedding）"},
            "api_key_id": {"type": "integer", "description": "平台 API key 的 id（api_keys.id）"},
        },
        "required": ["project_id", "embedding_model", "api_key_id"],
    },
    returns_schema={"type": "object",
                    "properties": {"project_id": {"type": "string"}, "embedding_model": {"type": "string"},
                                   "api_key_id": {"type": "integer"}}},
)
async def kb_update_embedding_config(params: Mapping[str, Any]) -> dict:
    model = str(params["embedding_model"]).strip()
    if not model:
        raise MethodParamError("embedding_model 不能为空")
    try:
        api_key_id = int(params["api_key_id"])
    except (TypeError, ValueError) as exc:
        raise MethodParamError("api_key_id 必须是整数（api_keys.id）") from exc
    return await service.set_embedding_config(str(params["project_id"]), model, api_key_id)


@register_method(
    "kb.update_ai_config",
    kind="write",
    description="配项目级 wiki AI（生成页面属性的 chat 模型 + 平台 API key id）。",
    params_schema={
        "type": "object",
        "properties": {
            "project_id": {"type": "string", "description": "项目 UUID"},
            "ai_model": {"type": "string", "description": "chat 模型名（用于生成 summary/tags/keywords/FP/ownership）"},
            "api_key_id": {"type": "integer", "description": "平台 API key 的 id（api_keys.id）"},
        },
        "required": ["project_id", "ai_model", "api_key_id"],
    },
    returns_schema={"type": "object",
                    "properties": {"project_id": {"type": "string"}, "ai_model": {"type": "string"},
                                   "api_key_id": {"type": "integer"}}},
)
async def kb_update_ai_config(params: Mapping[str, Any]) -> dict:
    model = str(params["ai_model"]).strip()
    if not model:
        raise MethodParamError("ai_model 不能为空")
    try:
        api_key_id = int(params["api_key_id"])
    except (TypeError, ValueError) as exc:
        raise MethodParamError("api_key_id 必须是整数（api_keys.id）") from exc
    return await service.set_ai_config(str(params["project_id"]), model, api_key_id)


@register_method(
    "kb.stats",
    kind="read",
    description="项目 wiki 统计（页面数 / 已发布 / chunk 数 / embedding+AI 配置），工作台头部用。",
    params_schema={
        "type": "object",
        "properties": {"project_id": {"type": "string", "description": "项目 UUID"}},
        "required": ["project_id"],
    },
    returns_schema={"type": "object", "properties": {"wiki": {"type": "object"}}},
)
async def kb_stats(params: Mapping[str, Any]) -> dict:
    return {"wiki": await service.project_wiki_stats(str(params["project_id"]))}


@register_method(
    "kb.doc.create",
    kind="write",
    description="创建 wiki 页面（title+text/content+status）；有文本则直接分块入库。",
    params_schema={
        "type": "object",
        "properties": {
            "project_id": {"type": "string", "description": "项目 UUID"},
            "title": {"type": "string", "description": "标题（可选）"},
            "text": {"type": "string", "description": "纯文本（分块输入，可选）"},
            "content": {"type": "object", "description": "Tiptap JSON（可选）"},
            "status": {"type": "string", "description": "draft|checking|published|archived（默认 draft）"},
            "version_id": {"type": "string", "description": "项目版本 UUID（mc_version.id，可选；released 后此 doc 全局）"},
            "created_by": {"type": "string", "description": "创建人 UUID（可选）"},
        },
        "required": ["project_id"],
    },
    returns_schema={"type": "object",
                    "properties": {"id": {"type": "string"}, "chunks": {"type": "integer"},
                                   "ingest_error": {"type": "string"}}},
)
async def kb_doc_create(params: Mapping[str, Any]) -> dict:
    return await service.create_doc(
        str(params["project_id"]),
        title=params.get("title"),
        text=params.get("text"),
        content=params.get("content"),
        status=str(params.get("status") or "draft"),
        version_id=params.get("version_id"),
        created_by=params.get("created_by"),
    )


@register_method(
    "kb.doc.list",
    kind="read",
    description="按项目列 wiki 页面（含 AI 属性与 chunk 计数）。q 对 title/summary 模糊；tag 命中 tags。",
    params_schema={
        "type": "object",
        "properties": {
            "project_id": {"type": "string", "description": "项目 UUID"},
            "status": {"type": "string", "description": "draft|checking|generating|published|archived（可选）"},
            "q": {"type": "string", "description": "标题/简述模糊搜索（可选）"},
            "tag": {"type": "string", "description": "按标签过滤（可选）"},
            "limit": {"type": "integer", "description": "分页大小（默认 50）"},
            "offset": {"type": "integer", "description": "分页偏移（默认 0）"},
        },
        "required": ["project_id"],
    },
    returns_schema={"type": "object", "properties": {"items": {"type": "array"}, "total": {"type": "integer"}}},
)
async def kb_doc_list(params: Mapping[str, Any]) -> dict:
    return await service.list_docs(
        str(params["project_id"]),
        status=params.get("status"),
        q=params.get("q"),
        tag=params.get("tag"),
        limit=int(params.get("limit") or 50),
        offset=int(params.get("offset") or 0),
    )


@register_method(
    "kb.doc.get",
    kind="read",
    description="取单页面详情（含 text 全文、content Tiptap、AI 属性、ai_status）。",
    params_schema={
        "type": "object",
        "properties": {"doc_id": {"type": "string", "description": "页面 UUID"}},
        "required": ["doc_id"],
    },
    returns_schema={"type": "object",
                    "properties": {"id": {"type": "string"}, "text": {"type": "string"}, "content": {"type": "object"}}},
)
async def kb_doc_get(params: Mapping[str, Any]) -> dict:
    doc = await service.get_doc(str(params["doc_id"]))
    if doc is None:
        raise MethodNotFoundError(f"页面不存在: {params['doc_id']}")
    return doc


@register_method(
    "kb.doc.update",
    kind="write",
    description="改页面。content 权威、text 投影；哈希不变→只改元数据；变了→删旧 chunk 重分块重嵌入 + "
                "doc_version+1 + 落快照 + ai_status 打回 pending。已发布改内容自动回落 checking。",
    params_schema={
        "type": "object",
        "properties": {
            "doc_id": {"type": "string", "description": "页面 UUID"},
            "title": {"type": "string", "description": "新标题（可选）"},
            "text": {"type": "string", "description": "新文本（可选；给 content 时被忽略）"},
            "content": {"type": "object", "description": "新 Tiptap JSON（可选）"},
            "status": {"type": "string", "description": "draft|checking|generating|published|archived（可选）"},
            "version_id": {"type": "string", "description": "项目版本 UUID（可选）"},
            "created_by": {"type": "string", "description": "操作人 UUID（落快照用，可选）"},
        },
        "required": ["doc_id"],
    },
    returns_schema={"type": "object",
                    "properties": {"id": {"type": "string"}, "chunks": {"type": "integer"},
                                   "version_changed": {"type": "boolean"}, "ingest_error": {"type": "string"}}},
)
async def kb_doc_update(params: Mapping[str, Any]) -> dict:
    return await service.update_doc(
        str(params["doc_id"]),
        title=params.get("title"),
        text=params.get("text"),
        content=params.get("content"),
        status=params.get("status"),
        version_id=params.get("version_id"),
        created_by=params.get("created_by"),
    )


@register_method(
    "kb.doc.enrich",
    kind="write",
    description="独立按钮：AI 读页面生成 summary/tags/keywords/function_points/ownership，合成 ai_tsvector "
                "并算 summary_embedding（doc 级锚向量）。running 中重复调用忽略；失败置 failed 可重试。",
    params_schema={
        "type": "object",
        "properties": {"doc_id": {"type": "string", "description": "页面 UUID"}},
        "required": ["doc_id"],
    },
    returns_schema={"type": "object",
                    "properties": {"id": {"type": "string"}, "ai_status": {"type": "string"}, "skipped": {"type": "boolean"}}},
)
async def kb_doc_enrich(params: Mapping[str, Any]) -> dict:
    return await service.enrich_doc(str(params["doc_id"]))


@register_method(
    "kb.doc.save_ai_fields",
    kind="write",
    description="人就地改 AI 属性：不重跑生成，只重算 summary_embedding/ai_tsvector。传了的字段才改，未传保留。",
    params_schema={
        "type": "object",
        "properties": {
            "doc_id": {"type": "string", "description": "页面 UUID"},
            "summary": {"type": "string", "description": "简述（可选）"},
            "tags": {"type": "array", "items": {"type": "string"}, "description": "标签（可选）"},
            "keywords": {"type": "array", "items": {"type": "string"}, "description": "关键词（可选）"},
            "function_points": {"type": "array", "items": {"type": "string"}, "description": "功能点（可选）"},
            "ownership": {"type": "string", "description": "归属（可选）"},
        },
        "required": ["doc_id"],
    },
    returns_schema={"type": "object", "properties": {"id": {"type": "string"}, "ai_status": {"type": "string"}}},
)
async def kb_doc_save_ai_fields(params: Mapping[str, Any]) -> dict:
    return await service.save_ai_fields(
        str(params["doc_id"]),
        summary=params.get("summary"),
        tags=params.get("tags"),
        keywords=params.get("keywords"),
        function_points=params.get("function_points"),
        ownership=params.get("ownership"),
    )


@register_method(
    "kb.doc.version.list",
    kind="read",
    description="列页面版本快照（version DESC，不含大字段）。",
    params_schema={
        "type": "object",
        "properties": {
            "doc_id": {"type": "string", "description": "页面 UUID"},
            "limit": {"type": "integer", "description": "分页大小（默认 50）"},
            "offset": {"type": "integer", "description": "分页偏移（默认 0）"},
        },
        "required": ["doc_id"],
    },
    returns_schema={"type": "object", "properties": {"items": {"type": "array"}, "total": {"type": "integer"}}},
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
    description="恢复到某版本 = 用旧 content 走保存链路生成新 version（含 AI 属性回填），不回滚指针。",
    params_schema={
        "type": "object",
        "properties": {
            "doc_id": {"type": "string", "description": "页面 UUID"},
            "version": {"type": "integer", "description": "目标版本号"},
            "created_by": {"type": "string", "description": "操作人 UUID（可选）"},
        },
        "required": ["doc_id", "version"],
    },
    returns_schema={"type": "object",
                    "properties": {"id": {"type": "string"}, "doc_version": {"type": "integer"}}},
)
async def kb_doc_restore(params: Mapping[str, Any]) -> dict:
    return await service.restore_doc_version(
        str(params["doc_id"]), int(params["version"]), created_by=params.get("created_by")
    )


@register_method(
    "kb.doc.delete",
    kind="write",
    description="删页面 + 其全部 chunk + 版本快照 + 溯源。",
    params_schema={
        "type": "object",
        "properties": {"doc_id": {"type": "string", "description": "页面 UUID"}},
        "required": ["doc_id"],
    },
    returns_schema={"type": "object", "properties": {"deleted": {"type": "integer"}}},
)
async def kb_doc_delete(params: Mapping[str, Any]) -> dict:
    return {"deleted": await service.delete_doc(str(params["doc_id"]))}


@register_method(
    "kb.doc.publish",
    kind="write",
    description="发布页面 = 落当前版本快照 + status→generating（生成中）+ 异步向量生成；"
                "完成→published（进检索池），失败→checking。旧版下游产物标「待复核」。",
    params_schema={
        "type": "object",
        "properties": {
            "doc_id": {"type": "string", "description": "页面 UUID"},
            "created_by": {"type": "string", "description": "操作人 UUID（落快照用，可选）"},
        },
        "required": ["doc_id"],
    },
    returns_schema={"type": "object",
                    "properties": {"id": {"type": "string"}, "status": {"type": "string"},
                                   "current_snap_id": {"type": "string"},
                                   "published_version": {"type": "integer"},
                                   "review_flagged": {"type": "integer"}}},
)
async def kb_doc_publish(params: Mapping[str, Any]) -> dict:
    return await service.publish_doc(str(params["doc_id"]), created_by=params.get("created_by"))


@register_method(
    "kb.doc.generating_status",
    kind="read",
    description="查发布后的向量生成状态（前端轮询：generating→published/checking）。",
    params_schema={
        "type": "object",
        "properties": {"doc_id": {"type": "string", "description": "页面 UUID"}},
        "required": ["doc_id"],
    },
    returns_schema={"type": "object",
                    "properties": {"doc_id": {"type": "string"}, "status": {"type": "string"},
                                   "chunk_count": {"type": "integer"}}},
)
async def kb_doc_generating_status(params: Mapping[str, Any]) -> dict:
    doc_id = str(params["doc_id"])
    doc = await service.get_doc(doc_id, with_text=False)
    if doc is None:
        raise MethodNotFoundError(f"页面不存在: {doc_id}")
    return {"doc_id": doc_id, "status": doc["status"], "chunk_count": doc.get("chunk_count", 0)}


@register_method(
    "kb.doc.unpublish",
    kind="write",
    description="撤回发布：status→draft + current_snap_id 置空（打回再改用）。",
    params_schema={
        "type": "object",
        "properties": {"doc_id": {"type": "string", "description": "页面 UUID"}},
        "required": ["doc_id"],
    },
    returns_schema={"type": "object", "properties": {"id": {"type": "string"}, "status": {"type": "string"}}},
)
async def kb_doc_unpublish(params: Mapping[str, Any]) -> dict:
    return await service.unpublish_doc(str(params["doc_id"]))


@register_method(
    "kb.trace.record",
    kind="write",
    description="下游产物生成时记录溯源行（基于某 wiki 页面的已发布版本）。页面发新版时，"
                "该行自动标 review_needed（待复核）——只标记，不自动改下游。",
    params_schema={
        "type": "object",
        "properties": {
            "project_id": {"type": "string", "description": "项目 UUID（可选）"},
            "source_doc_id": {"type": "string", "description": "来源 wiki 页面 UUID"},
            "source_version_id": {"type": "string", "description": "来源版本快照 id（取当时 current_snap_id，可选）"},
            "target_type": {"type": "string", "description": "下游产物类型（如 case/requirement/doc）"},
            "target_id": {"type": "string", "description": "下游产物 id"},
            "reason": {"type": "string", "description": "说明（可选）"},
        },
        "required": ["source_doc_id", "target_type", "target_id"],
    },
    returns_schema={"type": "object", "properties": {"id": {"type": "string"}, "state": {"type": "string"}}},
)
async def kb_trace_record(params: Mapping[str, Any]) -> dict:
    return await service.record_trace(
        project_id=params.get("project_id"),
        source_doc_id=str(params["source_doc_id"]),
        source_version_id=(str(params["source_version_id"]) if params.get("source_version_id") else None),
        target_type=str(params["target_type"]),
        target_id=str(params["target_id"]),
        reason=params.get("reason"),
    )


@register_method(
    "kb.review.list",
    kind="read",
    description="列「待复核」溯源行（下游产物基于旧版 wiki 生成，需人工复核）。",
    params_schema={
        "type": "object",
        "properties": {
            "source_doc_id": {"type": "string", "description": "来源页面 UUID（可选）"},
            "target_type": {"type": "string", "description": "下游产物类型（可选）"},
            "limit": {"type": "integer", "description": "分页大小（默认 100）"},
            "offset": {"type": "integer", "description": "分页偏移（默认 0）"},
        },
    },
    returns_schema={"type": "object", "properties": {"items": {"type": "array"}, "total": {"type": "integer"}}},
)
async def kb_review_list(params: Mapping[str, Any]) -> dict:
    return await service.list_review_needed(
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
    description="列某页面的 chunk（含文本与所属标题，调试/审核展示用）。",
    params_schema={
        "type": "object",
        "properties": {
            "doc_id": {"type": "string", "description": "页面 UUID"},
            "limit": {"type": "integer", "description": "分页大小（默认 100）"},
            "offset": {"type": "integer", "description": "分页偏移（默认 0）"},
        },
        "required": ["doc_id"],
    },
    returns_schema={"type": "object", "properties": {"items": {"type": "array"}, "total": {"type": "integer"}}},
)
async def kb_chunk_list(params: Mapping[str, Any]) -> dict:
    return await service.list_chunks(
        params.get("doc_id"),
        limit=int(params.get("limit") or 100),
        offset=int(params.get("offset") or 0),
    )


__all__ = [
    "kb_search", "kb_doc_ingest",
    "kb_update_embedding_config", "kb_update_ai_config", "kb_stats",
    "kb_doc_create", "kb_doc_list", "kb_doc_get", "kb_doc_update",
    "kb_doc_enrich", "kb_doc_save_ai_fields",
    "kb_doc_delete", "kb_doc_publish", "kb_doc_generating_status", "kb_doc_unpublish",
    "kb_trace_record", "kb_review_list", "kb_review_resolve",
    "kb_doc_version_list", "kb_doc_restore", "kb_chunk_list",
]