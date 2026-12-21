"""Wiki 维度（kb 包）能力面方法 —— ``kb.*``。

一次到位重做（2026-10-31）：

* 砍掉容器（``kb.create/list/get``）与 chunk 审核闸门（``kb.chunk.review``）——
  wiki 直接绑项目，不需要建库/选库。
* **业务模块树**于 2026-11 落地：``mc_wiki_module``（``kb.module.*``
  create/list/update/delete）+ 页面挂载（``module_id`` / ``kb.doc.move_to_module``）。
  层级语义固定：域（domain）→ 功能模块（module）→ 子模块（submodule，可继续嵌套）。
  这是**业务模块树**（描述系统由哪些功能模块构成），不是文件系统目录，也不是旧
  ``mc_kb`` 的容器目录——页面挂模块表达「这个页面讲的是哪个功能模块」。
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


# ── caller → 项目成员校验（doc_id 直取不辨项目，曾可跨项目读写）────────
_WRITE_ACCESS = {"owner", "read_write"}


def _caller_of(params: Mapping[str, Any]) -> str | None:
    """调用者身份：platform_service_plugin 注入的 ``user_id``（强制覆盖，agent 面
    恒有值）或 ``requester_id``。两者都缺 = HTTP/服务端内部路径（管理员口径），
    与 user_platform.service_squad._project_role 的 ``actor=None→owner`` 同口径。"""
    caller = params.get("user_id") or params.get("requester_id")
    if not caller:
        return None
    return str(caller).strip() or None


async def _project_role(project_id: Any, caller: str | None) -> str | None:
    """调用者在该项目的有效角色（None=无权/项目不存在）。

    复用 ProjectService._access_role（owner/read_write/read_only + 平台管理员特权），
    不发明第二套口径。``caller=None`` 视为 owner（服务端内部/管理员路径）。
    """
    if caller is None:
        return "owner"
    pid = str(project_id or "").strip()
    if not pid:
        return None
    try:
        from user_platform.models_project import Project
        from user_platform.project_service import _maybe_uuid, project_service

        project = await Project.get_or_none(id=_maybe_uuid(pid))
        if project is None:
            return None
        return await project_service._access_role(project, caller, None)
    except Exception:  # noqa: BLE001 — 判定失败按无权收口（宁紧不松）
        return None


async def _require_doc_access(doc_id: Any, caller: str | None, *, need_write: bool) -> None:
    """按 doc_id 取页面归属项目后做成员校验；读=任一角色，写=read_write+。"""
    doc = await service.get_doc(str(doc_id), with_text=False)
    if doc is None:
        raise MethodNotFoundError(f"页面不存在: {doc_id}")
    role = await _project_role(doc.get("project_id"), caller)
    if role is None:
        raise PermissionError(f"页面对象 doc={doc_id} 不在你可访问的项目内（归属项目 {doc.get('project_id')}）")
    if need_write and role not in _WRITE_ACCESS:
        raise PermissionError(f"对项目 {doc.get('project_id')} 需 read_write 及以上权限才能写页面")


async def _require_project_write(project_id: Any, caller: str | None) -> None:
    """create 校验：caller 对传入 project_id 有写权限（read_write+）。"""
    role = await _project_role(project_id, caller)
    if role is None:
        raise PermissionError(f"项目 {project_id} 不存在或不在你可访问范围内")
    if role not in _WRITE_ACCESS:
        raise PermissionError(f"对项目 {project_id} 需 read_write 及以上权限才能创建页面")


@register_method(
    "kb.search",
    kind="read",
    description="项目 wiki **元数据检索**（2026-11 需求体系定版）：检索面 = 标题/简述/标签/"
                "关键词/功能点/模块名+路径/来源/附件名/关联说明文档标题，**正文永不进检索面**"
                "（简述等 AI 属性是正文的检索代理）。全部条件 AND 组合——q 逐词 AND、"
                "version/module/tags 等条件独立收窄：'版本=v1.0.6 ∧ 模块=支付 ∧ 标签=登录'。"
                "version 接受版本号/名称/UUID（如 'v1.0.6'，按 mc_version 解析）；module_id "
                "是**子树**（本模块 + 全部子孙）。排序 = 各命中字段权重之和（标签精准 100/"
                "说明页 80/标题整段 60/标题 40/简述 25/关键词 20/模块路径 15/来源附件 10/"
                "语义 0~30），结果带 score + matched（命中字段列表）——调用方知道为什么这条排前。"
                "embedding 缺席时语义分缺席、文字命中照常（不 422）。"
                "**需求池检索的顺序**：先用本接口找模块说明页（doc_kind=module，返回带"
                "module_id/module_path）拿模块清单与大纲，再用 kb.doc.list 按 module_id 翻页"
                "列需求；正文用 kb.doc.get 按条取。本接口不做全量索引。",
    params_schema={
        "type": "object",
        "properties": {
            "project_id": {"type": "string", "description": "项目 UUID"},
            "q": {"type": "string", "description": "模糊文本（可选；逐词 AND，命中面见 description）"},
            "top_k": {"type": "integer", "description": f"返回条数（默认 {service.DEFAULT_TOP_K}）"},
            "offset": {"type": "integer", "description": "分页偏移（默认 0；agent 翻页用）"},
            "version": {"type": "string", "description": "版本号/名称/UUID（如 v1.0.6；解析后过滤）"},
            "version_scope": {"type": "string", "description": "exact=只该版本 | with_global=该版本∪全局（默认）"},
            "module_id": {"type": "string", "description": "业务模块 UUID（子树过滤：本模块+全部子孙）"},
            "tags": {"type": "array", "items": {"type": "string"}, "description": "标签精准过滤（组内 AND）"},
            "keywords": {"type": "array", "items": {"type": "string"}, "description": "关键词精准过滤"},
            "function_points": {"type": "array", "items": {"type": "string"}, "description": "功能点精准过滤"},
            "ownership": {"type": "string", "description": "归属过滤"},
            "source_type": {"type": "string", "description": "来源过滤（figma|feishu|docx|xmind|manual）"},
            "related_requirement_id": {"type": "string", "description": "需求页 UUID：捞它的说明文档（含该需求页本身）"},
            "status": {"type": "string", "description": "按页面状态收窄（缺省=检索池五态，archived 不进池）"},
            "current_version_id": {"type": "string", "description": "显式并入的当前版本 UUID（可选）"},
        },
        "required": ["project_id"],
    },
    returns_schema={
        "type": "object",
        "properties": {
            "items": {"type": "array",
                      "description": "每条带 score/matched/doc_kind/module_path/source；doc_kind=module|version 的是说明页（大纲入口，排最前）"},
        },
    },
)
async def kb_search(params: Mapping[str, Any]) -> dict:
    items = await service.search(
        str(params["project_id"]),
        str(params.get("q") or ""),
        top_k=int(params.get("top_k") or service.DEFAULT_TOP_K),
        offset=int(params.get("offset") or 0),
        current_version_id=params.get("current_version_id") or None,
        version=params.get("version"),
        version_scope=str(params.get("version_scope") or "with_global"),
        module_id=params.get("module_id"),
        tags=params.get("tags"),
        keywords=params.get("keywords"),
        function_points=params.get("function_points"),
        ownership=params.get("ownership"),
        source_type=params.get("source_type"),
        related_requirement_id=params.get("related_requirement_id"),
        status=params.get("status"),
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
    description="创建 wiki 页面（title+summary 必填；有文本则直接分块入库）。"
                "**summary 必填**：简述是检索索引核心字段（正文不进检索面，创建时就要写，1~500 字中文一句话）。"
                "**推荐创建时就带齐** version_id/module_id/tags/source——这些是检索条件，缺了页面在组合检索里隐身；"
                "缺版本就先调 version.create 建版本再回来建页，不要留空。"
                "**doc_kind=module|version 时是说明页**：发现某模块/版本还没有说明文档时，agent 应主动创建一篇"
                "（标题惯例「《模块名》模块说明」「《版本号》版本说明」，内容写职责/使用说明/大纲），"
                "每模块/版本至多一篇；说明页是检索入口（搜模块/版本排最前），**不承载自动索引**——"
                "该模块/版本下的需求列表由 kb.doc.list 分页现拉。给需求写说明/大纲文档时传 requirement_id 关联。",
    params_schema={
        "type": "object",
        "properties": {
            "project_id": {"type": "string", "description": "项目 UUID"},
            "title": {"type": "string", "description": "标题（可选；说明页用标题惯例）"},
            "summary": {"type": "string", "minLength": 1,
                        "description": "简述（必填，非空；1~500 字中文一句话，检索索引核心字段）"},
            "text": {"type": "string", "description": "纯文本（分块输入，可选）"},
            "content": {"type": "object", "description": "Tiptap JSON（可选）"},
            "status": {"type": "string", "description": "draft|checking|published|archived（默认 draft）"},
            "version_id": {"type": "string", "description": "项目版本 UUID（mc_version.id；检索条件，缺了先 version.create）；version 说明页必填"},
            "module_id": {"type": "string", "description": "归属业务模块 UUID（mc_wiki_module；检索条件）；module 说明页必填"},
            "doc_kind": {"type": "string", "description": "page=普通需求/说明页（默认）| module=模块说明页 | version=版本说明页"},
            "requirement_id": {"type": "string", "description": "关联需求页 UUID（说明文档挂需求；页面详情/检索关联条件）"},
            "source": {"type": "object",
                       "description": "来源 {type: figma|feishu|docx|xmind|manual, url?, note?}——figma/feishu 必须带 url，manual 必须带 note"},
            "tags": {"type": "array", "items": {"type": "string"}, "description": "业务标签（检索条件，创建时尽量给 1~6 个）"},
            "created_by": {"type": "string", "description": "创建人 UUID（可选）"},
            "user_id": {"type": "string", "description": "调用者平台用户 UUID（服务端注入，做项目成员校验；勿手填）"},
        },
        "required": ["project_id", "summary"],
    },
    returns_schema={"type": "object",
                    "properties": {"id": {"type": "string"}, "chunks": {"type": "integer"},
                                   "ingest_error": {"type": "string"}}},
)
async def kb_doc_create(params: Mapping[str, Any]) -> dict:
    summary = str(params.get("summary") or "").strip()
    if not summary:
        # 简述必填：检索索引核心字段（ai_tsvector A 档权重源），
        # 创建时就该写——空简述会让该页在元数据检索里近乎隐形。
        raise MethodParamError("summary 必填（非空字符串，1~500 字简述）")
    # 归属校验：caller 对传入 project_id 须有写权限（read_write+）。
    await _require_project_write(params["project_id"], _caller_of(params))
    return await service.create_doc(
        str(params["project_id"]),
        title=params.get("title"),
        summary=summary[:500],
        text=params.get("text"),
        content=params.get("content"),
        status=str(params.get("status") or "draft"),
        version_id=params.get("version_id"),
        module_id=params.get("module_id"),
        created_by=params.get("created_by"),
        doc_kind=str(params.get("doc_kind") or "page"),
        requirement_id=params.get("requirement_id"),
        source=params.get("source"),
        tags=params.get("tags"),
    )


@register_method(
    "kb.workspace",
    kind="read",
    description="工作台/详情页聚合读：项目统计（kb.stats）+ 业务模块树（kb.module.list）+ "
                "页面导航投影（kb.doc.list_nav）一次往返。三个查询并发执行；请求数就是"
                "单事件循环进程里被网关流量卡住的机会数——能合并的读都该合并。",
    params_schema={
        "type": "object",
        "properties": {"project_id": {"type": "string", "description": "项目 UUID"}},
        "required": ["project_id"],
    },
    returns_schema={"type": "object",
                    "properties": {"stats": {"type": "object"}, "modules": {"type": "array"},
                                   "docs": {"type": "array"}, "docs_total": {"type": "integer"}}},
)
async def kb_workspace(params: Mapping[str, Any]) -> dict:
    return await service.workspace(str(params["project_id"]))


@register_method(
    "kb.doc.list_nav",
    kind="read",
    description="按项目列 wiki 页面的**导航投影**（思维导图/目录视图/详情页侧栏用）：只带 "
                "title/模块/状态/摘要/标签/updated_at 等导航字段，无 keywords/ownership/chunk "
                "计数/向量标记等重字段——869 页全量时 payload 约为 kb.doc.list 的 1/3。无分页（树视图需要全集组树）。",
    params_schema={
        "type": "object",
        "properties": {"project_id": {"type": "string", "description": "项目 UUID"}},
        "required": ["project_id"],
    },
    returns_schema={"type": "object", "properties": {"items": {"type": "array"}, "total": {"type": "integer"}}},
)
async def kb_doc_list_nav(params: Mapping[str, Any]) -> dict:
    return await service.list_docs_nav(str(params["project_id"]))


@register_method(
    "kb.doc.list",
    kind="read",
    description="按项目分页列 wiki 页面（纯元数据，不含正文全文）。**需求池/模块内容的翻页入口**："
                "知道模块或版本后，用 module_id（子树：本模块+全部子孙）或 version_id 收窄，"
                "limit/offset 逐页消费（默认 50 条/页）。doc_kind=page 是需求/说明页，"
                "doc_kind=module 是模块说明页。正文用 kb.doc.get 按条取。",
    params_schema={
        "type": "object",
        "properties": {
            "project_id": {"type": "string", "description": "项目 UUID"},
            "status": {"type": "string", "description": "draft|checking|generating|published|archived（可选）"},
            "q": {"type": "string", "description": "标题/简述模糊搜索（可选）"},
            "tag": {"type": "string", "description": "按标签过滤（可选）"},
            "module_id": {"type": "string", "description": "业务模块 UUID（子树：本模块+全部子孙）"},
            "version_id": {"type": "string", "description": "版本 UUID（该版本下的页面）"},
            "doc_kind": {"type": "string", "description": "page|module|version（可选）"},
            "requirement_id": {"type": "string", "description": "关联需求页 UUID：捞它的说明文档"},
            "review_status": {"type": "string", "description": "按评审标签过滤（pending|in_review|approved|changes_requested，可选）"},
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
        module_id=params.get("module_id"),
        version_id=params.get("version_id"),
        doc_kind=params.get("doc_kind"),
        requirement_id=params.get("requirement_id"),
        review_status=params.get("review_status"),
        limit=int(params.get("limit") or 50),
        offset=int(params.get("offset") or 0),
    )


@register_method(
    "kb.doc.get",
    kind="read",
    description="取单页面详情（含 text 全文、content Tiptap、AI 属性、ai_status）。",
    params_schema={
        "type": "object",
        "properties": {
            "doc_id": {"type": "string", "description": "页面 UUID"},
            "user_id": {"type": "string", "description": "调用者平台用户 UUID（服务端注入，做项目成员校验；勿手填）"},
        },
        "required": ["doc_id"],
    },
    returns_schema={"type": "object",
                    "properties": {"id": {"type": "string"}, "text": {"type": "string"}, "content": {"type": "object"}}},
)
async def kb_doc_get(params: Mapping[str, Any]) -> dict:
    # 归属校验：doc_id 直取不辨项目——caller 对页面归属项目须有任一角色。
    await _require_doc_access(params["doc_id"], _caller_of(params), need_write=False)
    doc = await service.get_doc(str(params["doc_id"]))
    if doc is None:
        raise MethodNotFoundError(f"页面不存在: {params['doc_id']}")
    return doc


@register_method(
    "kb.doc.update",
    kind="write",
    description="改页面。content 权威、text 投影；哈希不变→只改元数据；变了→删旧 chunk 重分块重嵌入 + "
                "doc_version+1 + 落快照 + ai_status 打回 pending。已发布改内容自动回落 checking。"
                "review_status 是**纯展示**的评审标签（pending|in_review|approved|changes_requested），不进状态机。",
    params_schema={
        "type": "object",
        "properties": {
            "doc_id": {"type": "string", "description": "页面 UUID"},
            "title": {"type": "string", "description": "新标题（可选）"},
            "summary": {"type": "string", "minLength": 1, "description": "新简述（可选；传了就必须非空）"},
            "text": {"type": "string", "description": "新文本（可选；给 content 时被忽略）"},
            "content": {"type": "object", "description": "新 Tiptap JSON（可选）"},
            "status": {"type": "string", "description": "draft|checking（可选；published/generating/archived 不接受——发布走 kb.doc.publish，撤回走 kb.doc.unpublish）"},
            "review_status": {"type": "string",
                              "description": "评审标签（可选；pending=待定 / in_review=评审中 / approved=已通过 / "
                                             "changes_requested=需修改；纯展示，不影响发布与检索）"},
            "version_id": {"type": "string", "description": "项目版本 UUID（可选；检索条件，缺了先 version.create）"},
            "module_id": {"type": "string", "description": "归属业务模块 UUID（可选；传空串=未归类）。挪模块也可用 kb.doc.move_to_module"},
            "requirement_id": {"type": "string", "description": "关联需求页 UUID（可选；说明文档挂需求）"},
            "source": {"type": "object",
                       "description": "来源 {type: figma|feishu|docx|xmind|manual, url?, note?}——发布闸门要求非空；figma/feishu 必须 url，manual 必须 note"},
            "tags": {"type": "array", "items": {"type": "string"}, "description": "业务标签（可选；发布闸门要求 ≥1 个）"},
            "created_by": {"type": "string", "description": "操作人 UUID（落快照用，可选）"},
            "user_id": {"type": "string", "description": "调用者平台用户 UUID（服务端注入，做项目成员校验；勿手填）"},
        },
        "required": ["doc_id"],
    },
    returns_schema={"type": "object",
                    "properties": {"id": {"type": "string"}, "chunks": {"type": "integer"},
                                   "version_changed": {"type": "boolean"}, "ingest_error": {"type": "string"}}},
)
async def kb_doc_update(params: Mapping[str, Any]) -> dict:
    if "summary" in params:
        summary = str(params.get("summary") or "").strip()
        if not summary:
            raise MethodParamError("summary 传了就必须非空（编辑时可不传）")
        summary_kw = summary[:500]
    else:
        summary_kw = None
    # 归属校验：写页面要求 caller 对归属项目 read_write+。
    await _require_doc_access(params["doc_id"], _caller_of(params), need_write=True)
    return await service.update_doc(
        str(params["doc_id"]),
        title=params.get("title"),
        summary=summary_kw,
        text=params.get("text"),
        content=params.get("content"),
        status=params.get("status"),
        version_id=params.get("version_id"),
        module_id=params.get("module_id"),
        review_status=params.get("review_status"),
        created_by=params.get("created_by"),
        requirement_id=params.get("requirement_id"),
        source=params.get("source"),
        tags=params.get("tags"),
    )


@register_method(
    "kb.doc.enrich",
    kind="write",
    description="独立按钮：AI 读页面生成 summary/tags/keywords/function_points/ownership，合成 ai_tsvector "
                "并算 summary_embedding（doc 级锚向量）。running 中重复调用忽略；失败置 failed 可重试。",
    params_schema={
        "type": "object",
        "properties": {
            "doc_id": {"type": "string", "description": "页面 UUID"},
            "user_id": {"type": "string", "description": "调用者平台用户 UUID（服务端注入，做项目成员校验；勿手填）"},
        },
        "required": ["doc_id"],
    },
    returns_schema={"type": "object",
                    "properties": {"id": {"type": "string"}, "ai_status": {"type": "string"}, "skipped": {"type": "boolean"}}},
)
async def kb_doc_enrich(params: Mapping[str, Any]) -> dict:
    # 归属校验：enrich 会写 AI 属性（写操作）。
    await _require_doc_access(params["doc_id"], _caller_of(params), need_write=True)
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
    "kb.doc.move_to_module",
    kind="write",
    description="挪页面到业务模块（module_id 为空 = 归「未归类」）。模块必须与页面同项目。不改内容、不动 chunk。",
    params_schema={
        "type": "object",
        "properties": {
            "doc_id": {"type": "string", "description": "页面 UUID"},
            "module_id": {"type": "string", "description": "目标业务模块 UUID（mc_wiki_module；null/空串=未归类）"},
        },
        "required": ["doc_id"],
    },
    returns_schema={"type": "object",
                    "properties": {"id": {"type": "string"}, "module_id": {"type": "string"},
                                   "module_name": {"type": "string"}, "module_code": {"type": "string"}}},
)
async def kb_doc_move_to_module(params: Mapping[str, Any]) -> dict:
    return await service.move_doc(str(params["doc_id"]), params.get("module_id"))


@register_method(
    "kb.doc.set_review_status",
    kind="write",
    description="设页面的**评审标签**（纯展示，不进状态机/检索/发布闸门）：pending=待定 / "
                "in_review=评审中 / approved=已通过 / changes_requested=需修改。前端在思维导图与"
                "列表上按此标签做样式（标题加粗、父目录感叹号等）。",
    params_schema={
        "type": "object",
        "properties": {
            "doc_id": {"type": "string", "description": "页面 UUID"},
            "review_status": {"type": "string",
                              "description": "pending|in_review|approved|changes_requested"},
        },
        "required": ["doc_id", "review_status"],
    },
    returns_schema={"type": "object",
                    "properties": {"id": {"type": "string"}, "review_status": {"type": "string"}}},
)
async def kb_doc_set_review_status(params: Mapping[str, Any]) -> dict:
    doc = await service.update_doc(
        str(params["doc_id"]), review_status=str(params["review_status"])
    )
    return {"id": doc["id"], "review_status": doc.get("review_status")}


# ── 页面评论（评审用；kb.doc.comment.*）──────────────────────────

@register_method(
    "kb.doc.comment.add",
    kind="write",
    description="给页面加一条评论（评审用）。正文必填非空；author_id/author_name 由调用方传"
                "（HTTP 面从登录态取，MCP 面显式传）。",
    params_schema={
        "type": "object",
        "properties": {
            "doc_id": {"type": "string", "description": "页面 UUID"},
            "body": {"type": "string", "minLength": 1, "description": "评论正文"},
            "author_id": {"type": "string", "description": "作者 id（users.id）"},
            "author_name": {"type": "string", "description": "作者展示名（可选；冗余存快照）"},
        },
        "required": ["doc_id", "body", "author_id"],
    },
    returns_schema={"type": "object", "properties": {"id": {"type": "string"}}},
)
async def kb_doc_comment_add(params: Mapping[str, Any]) -> dict:
    return await service.add_comment(
        str(params["doc_id"]),
        str(params["body"]),
        author_id=str(params["author_id"]),
        author_name=(str(params["author_name"]) if params.get("author_name") else None),
    )


@register_method(
    "kb.doc.comment.list",
    kind="read",
    description="列某页面的评论（created_at 升序——评审时间线顺序读）。",
    params_schema={
        "type": "object",
        "properties": {
            "doc_id": {"type": "string", "description": "页面 UUID"},
            "limit": {"type": "integer", "description": "分页大小（默认 200）"},
            "offset": {"type": "integer", "description": "分页偏移（默认 0）"},
        },
        "required": ["doc_id"],
    },
    returns_schema={"type": "object", "properties": {"items": {"type": "array"}, "total": {"type": "integer"}}},
)
async def kb_doc_comment_list(params: Mapping[str, Any]) -> dict:
    return await service.list_comments(
        str(params["doc_id"]),
        limit=int(params.get("limit") or 200),
        offset=int(params.get("offset") or 0),
    )


@register_method(
    "kb.doc.comment.delete",
    kind="write",
    description="删评论。author_id 传了则只能删自己的（非本人拒绝）。",
    params_schema={
        "type": "object",
        "properties": {
            "comment_id": {"type": "string", "description": "评论 UUID"},
            "author_id": {"type": "string", "description": "操作人 id（可选；传了则校验本人）"},
        },
        "required": ["comment_id"],
    },
    returns_schema={"type": "object", "properties": {"deleted": {"type": "integer"}}},
)
async def kb_doc_comment_delete(params: Mapping[str, Any]) -> dict:
    deleted = await service.delete_comment(
        str(params["comment_id"]),
        author_id=(str(params["author_id"]) if params.get("author_id") else None),
    )
    return {"deleted": deleted}


@register_method(
    "kb.module.paths",
    kind="read",
    description="项目全部业务模块的完整路径（``{module_id: \"域 › 模块 › 子模块\"}``，带编号）。"
                "详情页头部展示所属模块全路径直接取这里，不必前端拿平铺行自己拼。",
    params_schema={
        "type": "object",
        "properties": {"project_id": {"type": "string", "description": "项目 UUID"}},
        "required": ["project_id"],
    },
    returns_schema={"type": "object", "properties": {"paths": {"type": "object"}}},
)
async def kb_module_paths(params: Mapping[str, Any]) -> dict:
    return await service.module_paths(str(params["project_id"]))


# ── 业务模块树（kb.module.*；mc_wiki_module；域→功能模块→子模块）────

@register_method(
    "kb.module.create",
    kind="write",
    description="建业务模块（层级固定：域 domain → 功能模块 module → 子模块 submodule，"
                "子模块可继续嵌套；kind 缺省按父模块层级推导，显式传值须与层级一致）。"
                "父模块必须同项目；code 模块编号项目内唯一；description 写模块职责一句话。",
    params_schema={
        "type": "object",
        "properties": {
            "project_id": {"type": "string", "description": "项目 UUID"},
            "name": {"type": "string", "description": "模块名（必填，如「预售计划列表」或域「内容与社区」）"},
            "parent_id": {"type": "string", "description": "父模块 UUID（可选；缺省=域级）"},
            "kind": {"type": "string", "description": "domain|module|submodule（可选；缺省按父层级推导）"},
            "description": {"type": "string", "description": "模块职责一句话（可选）"},
            "code": {"type": "string", "description": "模块编号（如 MOD-xxx，可选；项目内唯一）"},
            "order": {"type": "integer", "description": "同级排序（默认 0）"},
        },
        "required": ["project_id", "name"],
    },
    returns_schema={"type": "object",
                    "properties": {"id": {"type": "string"}, "name": {"type": "string"}, "kind": {"type": "string"},
                                   "parent_id": {"type": "string"}, "code": {"type": "string"},
                                   "doc_count": {"type": "integer"}}},
)
async def kb_module_create(params: Mapping[str, Any]) -> dict:
    return await service.create_module(
        str(params["project_id"]),
        str(params["name"]),
        parent_id=params.get("parent_id") or None,
        kind=params.get("kind"),
        description=params.get("description"),
        code=params.get("code"),
        order=int(params.get("order") or 0),
    )


@register_method(
    "kb.module.list",
    kind="read",
    description="列项目全部业务模块（平铺，order+name 排序；含 kind/description/code 与各模块 doc_count，前端组树）。",
    params_schema={
        "type": "object",
        "properties": {"project_id": {"type": "string", "description": "项目 UUID"}},
        "required": ["project_id"],
    },
    returns_schema={"type": "object", "properties": {"items": {"type": "array"}, "total": {"type": "integer"}}},
)
async def kb_module_list(params: Mapping[str, Any]) -> dict:
    return await service.list_modules(str(params["project_id"]))


@register_method(
    "kb.module.update",
    kind="write",
    description="改业务模块（改名/职责/编号/换父/排序）。换父做同项目校验 + 防循环（不能挂到自己子孙下）+ "
                "层级一致性（kind 按新父重推）。parent_id 传了（含 null=提为域级）才改归属，没传不动。",
    params_schema={
        "type": "object",
        "properties": {
            "module_id": {"type": "string", "description": "模块 UUID"},
            "name": {"type": "string", "description": "新名（可选）"},
            "description": {"type": "string", "description": "模块职责一句话（可选）"},
            "code": {"type": "string", "description": "模块编号（可选；项目内唯一，传空串=清空）"},
            "parent_id": {"type": "string", "description": "新父模块 UUID（可选；null=提为域级，未传不动）"},
            "order": {"type": "integer", "description": "同级排序（可选）"},
        },
        "required": ["module_id"],
    },
    returns_schema={"type": "object",
                    "properties": {"id": {"type": "string"}, "name": {"type": "string"}, "kind": {"type": "string"},
                                   "parent_id": {"type": "string"}, "code": {"type": "string"}}},
)
async def kb_module_update(params: Mapping[str, Any]) -> dict:
    kwargs: dict[str, Any] = {}
    if params.get("name") is not None:
        kwargs["name"] = str(params["name"])
    if params.get("description") is not None:
        kwargs["description"] = str(params["description"])
    if params.get("code") is not None:
        kwargs["code"] = str(params["code"])
    if params.get("order") is not None:
        try:
            kwargs["order"] = int(params["order"])
        except (TypeError, ValueError) as exc:
            raise MethodParamError("order 必须是整数") from exc
    if "parent_id" in params:
        kwargs["parent_id"] = params.get("parent_id") or None
    return await service.update_module(str(params["module_id"]), **kwargs)


@register_method(
    "kb.module.delete",
    kind="write",
    description="删业务模块：级联删全部子模块，挂的页面 module_id 置 NULL 归「未归类」（页面本体不动）。",
    params_schema={
        "type": "object",
        "properties": {"module_id": {"type": "string", "description": "模块 UUID"}},
        "required": ["module_id"],
    },
    returns_schema={"type": "object",
                    "properties": {"deleted": {"type": "integer"}, "docs_ungrouped": {"type": "integer"}}},
)
async def kb_module_delete(params: Mapping[str, Any]) -> dict:
    return await service.delete_module(str(params["module_id"]))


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
    "kb_update_embedding_config", "kb_update_ai_config", "kb_stats", "kb_workspace",
    "kb_doc_create", "kb_doc_list", "kb_doc_list_nav", "kb_doc_get", "kb_doc_update",
    "kb_doc_enrich", "kb_doc_save_ai_fields",
    "kb_doc_delete", "kb_doc_publish", "kb_doc_generating_status", "kb_doc_unpublish",
    "kb_doc_move_to_module",
    "kb_doc_set_review_status",
    "kb_doc_comment_add", "kb_doc_comment_list", "kb_doc_comment_delete",
    "kb_module_paths",
    "kb_module_create", "kb_module_list", "kb_module_update", "kb_module_delete",
    "kb_trace_record", "kb_review_list", "kb_review_resolve",
    "kb_doc_version_list", "kb_doc_restore", "kb_chunk_list",
    "kb_doc_attachment_add", "kb_doc_attachment_list", "kb_doc_attachment_delete",
]


# ── 需求页附件（kb.doc.attachment.*；name 进检索面）──────────────
@register_method(
    "kb.doc.attachment.add",
    kind="write",
    description="给页面挂附件（需求 = 文档：Word/导图/图片/figma 导出等）。文件先上传 OSS 拿 URL，"
                "本方法只落 URL/元数据。**附件名进检索面**——按附件名能搜到该页。",
    params_schema={
        "type": "object",
        "properties": {
            "doc_id": {"type": "string", "description": "页面 UUID"},
            "name": {"type": "string", "description": "附件名（检索面字段，起能识别的名字）"},
            "url": {"type": "string", "description": "OSS 访问 URL"},
            "kind": {"type": "string", "description": "file|image|docx|xmind（默认 file）"},
            "mime_type": {"type": "string", "description": "MIME 类型（可选）"},
            "size_bytes": {"type": "integer", "description": "大小（可选）"},
            "created_by": {"type": "string", "description": "上传人 UUID（可选）"},
        },
        "required": ["doc_id", "name", "url"],
    },
    returns_schema={"type": "object", "properties": {"id": {"type": "string"}}},
)
async def kb_doc_attachment_add(params: Mapping[str, Any]) -> dict:
    return await service.add_doc_attachment(
        str(params["doc_id"]),
        name=str(params["name"]),
        url=str(params["url"]),
        kind=str(params.get("kind") or "file"),
        mime_type=params.get("mime_type"),
        size_bytes=params.get("size_bytes"),
        created_by=params.get("created_by"),
    )


@register_method(
    "kb.doc.attachment.list",
    kind="read",
    description="列页面附件（按创建时间）。",
    params_schema={
        "type": "object",
        "properties": {"doc_id": {"type": "string", "description": "页面 UUID"}},
        "required": ["doc_id"],
    },
    returns_schema={"type": "object", "properties": {"items": {"type": "array"}, "count": {"type": "integer"}}},
)
async def kb_doc_attachment_list(params: Mapping[str, Any]) -> dict:
    rows = await service.list_doc_attachments(str(params["doc_id"]))
    return {"items": rows, "count": len(rows)}


@register_method(
    "kb.doc.attachment.delete",
    kind="write",
    description="删附件行（OSS 文件本体不动）。",
    params_schema={
        "type": "object",
        "properties": {"attachment_id": {"type": "string", "description": "附件行 UUID"}},
        "required": ["attachment_id"],
    },
    returns_schema={"type": "object", "properties": {"deleted": {"type": "boolean"}}},
)
async def kb_doc_attachment_delete(params: Mapping[str, Any]) -> dict:
    n = await service.delete_doc_attachment(str(params["attachment_id"]))
    return {"deleted": bool(n)}