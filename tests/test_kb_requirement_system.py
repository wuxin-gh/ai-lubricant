"""需求体系（2026-11）服务端契约离线测试：来源校验 / 说明页约束 / 路径维护 / 发布闸门。

不连 PG：假连接池按 SQL 特征应答。覆盖：

1. ``_normalize_source``：figma/feishu 必须 url **或** note（文档引用）、manual 必须 note、type 枚举、http(s)；
2. ``create_doc`` 说明页约束（doc_kind=module 必带 module_id、同模块至多一篇）、
   requirement_id 必须同项目存在；
3. ``_refresh_module_paths`` 物化路径 SQL（建模块后触发）；
4. ``publish_doc`` 完整性闸门——缺 title/summary/tags/version/module/source 时
   逐条报错（文案可执行），说明页豁免自身归属两项。
"""
from __future__ import annotations

import uuid

import pytest


class _Acquire:
    def __init__(self, conn):
        self.conn = conn

    async def __aenter__(self):
        return self.conn

    async def __aexit__(self, *exc):
        return False


class _FakePool:
    def __init__(self, conn):
        self.conn = conn

    def acquire(self):
        return _Acquire(self.conn)


@pytest.fixture(autouse=True)
def _reset_kb_caches():
    from kb import service

    service._generation.clear()
    service._meta_cache.clear()
    service._query_cache.clear()
    yield
    service._generation.clear()
    service._meta_cache.clear()
    service._query_cache.clear()


# ── 1. 来源校验 ──────────────────────────────────────────────────
def test_source_validation_rules():
    from kb.service import _normalize_source

    assert _normalize_source(None) == {}
    assert _normalize_source({"type": "manual", "note": "评审会"}) == {"type": "manual", "note": "评审会"}
    assert _normalize_source({"type": "figma", "url": "https://figma.com/design/x"})["type"] == "figma"
    # 文档引用形态（存量迁移：只有文档名/节点号，没有完整 URL）允许
    assert _normalize_source({"type": "feishu", "note": "02_卡册2.0.md#预览"})["note"]
    assert _normalize_source({"type": "figma", "note": "29420:424812"})["type"] == "figma"
    with pytest.raises(ValueError):
        _normalize_source({"type": "figma"})              # url 和 note 都缺
    with pytest.raises(ValueError):
        _normalize_source({"type": "manual"})             # 缺 note
    with pytest.raises(ValueError):
        _normalize_source({"type": "bogus", "url": "x"})  # 非枚举
    with pytest.raises(ValueError):
        _normalize_source({"type": "feishu", "url": "feishu.cn/x"})  # 非 http(s)


# ── 2. 说明页约束 / 关联校验 ─────────────────────────────────────
class _CreateConn:
    def __init__(self, *, module_exists=True, same_project=True, module_page_exists=False,
                 requirement=None):
        self.module_exists = module_exists
        self.same_project = same_project
        self.module_page_exists = module_page_exists
        self.requirement = requirement
        self.executed: list[str] = []

    async def fetchrow(self, sql: str, *args):
        s = " ".join(sql.split())
        if "FROM mc_projects WHERE id" in s:
            return {"id": args[0], "name": "P"}
        if "FROM mc_wiki_module WHERE id = $1" in s:
            return {"id": args[0], "project_id": "proj-1"}
        if "FROM mc_wiki_doc WHERE id = $1" in s:
            return self.requirement
        if "INSERT INTO mc_wiki_doc" in s:
            return {"id": str(uuid.uuid4())}
        return None

    async def fetchval(self, sql: str, *args):
        if "doc_kind = 'module'" in sql:
            return str(uuid.uuid4()) if self.module_page_exists else None
        if "doc_kind = 'version'" in sql:
            return None
        return None

    async def fetch(self, sql: str, *args):
        return []

    async def execute(self, sql: str, *args):
        self.executed.append(sql)
        return "OK"


def _patch_create(monkeypatch, conn):
    from kb import service

    monkeypatch.setattr(service, "_pool", lambda: _FakePool(conn))

    async def fake_get(doc_id, with_text=True):
        return {"id": doc_id, "project_id": "proj-1", "doc_kind": "module"}

    monkeypatch.setattr(service, "get_doc", fake_get)


@pytest.mark.asyncio
async def test_create_module_page_requires_module_id(monkeypatch):
    from kb import service

    conn = _CreateConn()
    _patch_create(monkeypatch, conn)
    with pytest.raises(ValueError):
        await service.create_doc("proj-1", title="说明", summary="简述", doc_kind="module")


@pytest.mark.asyncio
async def test_create_module_page_unique_per_module(monkeypatch):
    from kb import service

    conn = _CreateConn(module_page_exists=True)
    _patch_create(monkeypatch, conn)
    mid = str(uuid.uuid4())
    with pytest.raises(ValueError):
        await service.create_doc("proj-1", title="说明", summary="简述",
                                 doc_kind="module", module_id=mid)


@pytest.mark.asyncio
async def test_create_requirement_link_must_exist_same_project(monkeypatch):
    from kb import service

    conn = _CreateConn(requirement=None)
    _patch_create(monkeypatch, conn)
    with pytest.raises(LookupError):
        await service.create_doc("proj-1", title="大纲", summary="简述",
                                 requirement_id=str(uuid.uuid4()))

    other = str(uuid.uuid4())
    conn2 = _CreateConn(requirement={"id": other, "project_id": "proj-2"})
    _patch_create(monkeypatch, conn2)
    with pytest.raises(ValueError):
        await service.create_doc("proj-1", title="大纲", summary="简述", requirement_id=other)


# ── 3. 模块物化路径 ─────────────────────────────────────────────
@pytest.mark.asyncio
async def test_create_module_refreshes_materialized_path(monkeypatch):
    from kb import service, models

    class _Conn:
        def __init__(self):
            self.executed: list[str] = []

        async def fetchrow(self, sql: str, *args):
            s = " ".join(sql.split())
            if "FROM mc_projects WHERE id" in s:
                return {"id": args[0], "name": "P"}
            if "INSERT INTO mc_wiki_module" in s:
                return {"id": "m1"}
            return None

        async def fetchval(self, sql: str, *args):
            return None

        async def fetch(self, sql: str, *args):
            return []

        async def execute(self, sql: str, *args):
            self.executed.append(" ".join(sql.split()))

    conn = _Conn()
    monkeypatch.setattr(service, "_pool", lambda: _FakePool(conn))

    async def fake_get_module(mid):
        return {"id": mid, "path": "域 › 模块"}

    monkeypatch.setattr(service, "get_module", fake_get_module)

    await service.create_module("proj-1", "模块")
    joined = "\n".join(conn.executed)
    assert "WITH RECURSIVE tree AS" in joined, "建模块后应重算物化路径"
    assert "›" in joined  # 路径分隔符


def test_module_ddl_has_path_and_doc_kind_columns():
    from kb.models import DDL, WikiDoc, WikiModule, WikiDocAttachment

    joined = "\n".join(DDL)
    assert "doc_kind" in joined and "requirement_id" in joined and "source" in joined
    assert "path" in joined
    assert "mc_wiki_doc_attachment" in joined
    assert "doc_kind" in WikiDoc._meta.fields and "requirement_id" in WikiDoc._meta.fields
    assert "path" in WikiModule._meta.fields
    assert "name" in WikiDocAttachment._meta.fields


# ── 4. 发布完整性闸门 ───────────────────────────────────────────
class _PublishConn:
    def __init__(self, row):
        self.row = row

    async def fetchrow(self, sql: str, *args):
        s = " ".join(sql.split()).upper()
        if "INSERT INTO MC_WIKI_DOC_VERSION" in s:
            return {"id": str(uuid.uuid4())}
        if s.lstrip().startswith("SELECT") and "MC_WIKI_DOC_VERSION" not in s:
            return {**self.row}
        return None

    async def fetchval(self, sql: str, *args):
        return 0

    async def execute(self, sql: str, *args):
        return "OK"


def _patch_publish(monkeypatch, row):
    from kb import service

    monkeypatch.setattr(service, "_pool", lambda: _FakePool(_PublishConn(row)))
    monkeypatch.setattr(service, "_spawn_generation", lambda doc_id: None)


@pytest.mark.asyncio
async def test_publish_gate_lists_missing_fields(monkeypatch):
    from kb import service

    row = {
        "id": "d1", "project_id": "proj-1", "title": "", "summary": "", "tags": [],
        "keywords": [], "function_points": [], "ownership": None, "text": "x",
        "content": {}, "doc_version": 1, "status": "draft", "current_snap_id": None,
        "doc_kind": "page", "version_id": None, "module_id": None, "source": {},
    }
    _patch_publish(monkeypatch, row)
    with pytest.raises(ValueError) as ei:
        await service.publish_doc("d1")
    msg = str(ei.value)
    for field in ("title", "summary", "tags", "version_id", "module_id", "source"):
        assert field in msg, msg
    assert "version.create" in msg


@pytest.mark.asyncio
async def test_publish_gate_exempts_module_page_owning_module(monkeypatch):
    """模块说明页自身就是归属——不要求 version_id/module_id（但仍要 title/summary/tags/source）。"""
    from kb import service

    row = {
        "id": "d1", "project_id": "proj-1", "title": "支付模块说明",
        "summary": "支付模块职责", "tags": ["支付"], "keywords": [], "function_points": [],
        "ownership": None, "text": "x", "content": {}, "doc_version": 1,
        "status": "draft", "current_snap_id": None, "doc_kind": "module",
        "version_id": None, "module_id": None, "source": {"type": "manual", "note": "评审会"},
    }
    _patch_publish(monkeypatch, row)

    async def no_op(doc_id):
        return None

    async def fake_get(doc_id, with_text=True):
        return {"id": doc_id, "status": "generating", "doc_version": 2}

    monkeypatch.setattr(service, "get_doc", fake_get)
    res = await service.publish_doc("d1")
    assert res["status"] == "generating"
