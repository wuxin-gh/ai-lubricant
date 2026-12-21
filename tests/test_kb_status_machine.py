"""Wiki 2026-10-31 重做：状态机 + 版本作用域 + 发布即异步生成向量。

覆盖（全部离线，monkeypatch 连接池，不连 PG）：

1. ``publish_doc``：置 ``generating`` + 落快照（含 AI 属性）+ 旧版溯源标待复核 +
   触发后台生成；
2. ``_generate_vectors``：成功 → ``published``；失败 → 回 ``checking``；
   期间状态被改（撤回/再编辑）→ 放弃；
3. ``update_doc``：已发布文档改内容 → 回落 ``checking``（不再是 draft）+ ai_status
   打回 pending；``version_id`` 可写；
4. ``unpublish_doc``：回 draft + 清 current_snap_id；
5. ``search``：Stage A 池谓词含版本作用域（doc.status + mc_version 子查询），
   generating/checking 的 doc 不进池。
"""
from __future__ import annotations

import uuid

import pytest


# ── 假连接池 ────────────────────────────────────────────────────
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


class _PublishConn:
    """publish_doc 的假连接：SELECT 返回 old_row；INSERT 快照 RETURNING id；UPDATE 记账。"""

    def __init__(self, old_row: dict):
        self.old_row = old_row
        self.executed: list[tuple[str, tuple]] = []
        self.snapshot_exists = False

    async def fetchrow(self, sql: str, *args):
        s = sql.upper()
        if s.lstrip().startswith("SELECT"):
            if "MC_WIKI_DOC_VERSION" in s:  # 快照是否已存在
                return {"id": uuid.uuid4()} if self.snapshot_exists else None
            return {**self.old_row}
        if "INSERT INTO MC_WIKI_DOC_VERSION" in s:
            self.executed.append((sql, tuple(args)))
            return {"id": uuid.uuid4()}
        return None

    async def execute(self, sql: str, *args):
        self.executed.append((sql, tuple(args)))
        return "OK"

    async def fetchval(self, sql: str, *args):
        if "MC_WIKI_REVIEW_FLAG" in sql.upper():
            return 2  # 两条旧版溯源被标待复核
        return 0


class _GenConn:
    """_generate_vectors 的假连接：读 doc 行 + 记账 UPDATE。"""

    def __init__(self, doc_row: dict | None):
        self.doc_row = doc_row
        self.executed: list[tuple[str, tuple]] = []

    async def fetchrow(self, sql: str, *args):
        if self.doc_row is None:
            return None
        return {**self.doc_row}

    async def execute(self, sql: str, *args):
        self.executed.append((sql, tuple(args)))
        return "OK"


def _patch_publish(monkeypatch, old_row: dict):
    from kb import service

    conn = _PublishConn(old_row)
    monkeypatch.setattr(service, "_pool", lambda: _FakePool(conn))
    spawned: list[str] = []
    monkeypatch.setattr(service, "_spawn_generation", lambda doc_id: spawned.append(doc_id))

    async def fake_get(doc_id, with_text=True):
        return {"id": doc_id, "status": "generating", "doc_version": old_row.get("doc_version", 1)}

    monkeypatch.setattr(service, "get_doc", fake_get)
    return conn, spawned


OLD_PUBLISHABLE = {
    "id": "doc-1",
    "project_id": "proj-1",
    "title": "T",
    "content": {"type": "doc", "content": []},
    "text": "hello",
    # 完整性闸门（2026-11）：发布前六项必须齐——title/summary/tags/version/module/source。
    "summary": "测试简述",
    "tags": ["登录"],
    "keywords": [],
    "function_points": [],
    "ownership": None,
    "doc_version": 3,
    "status": "checking",
    "doc_kind": "page",
    "version_id": str(uuid.uuid4()),
    "module_id": str(uuid.uuid4()),
    "source": {"type": "manual", "note": "需求评审会"},
    "current_snap_id": "old-snap",
}


@pytest.mark.asyncio
async def test_publish_sets_generating_and_spawns(monkeypatch):
    """发布 → status=generating + 触发后台生成 + 旧版溯源标待复核。"""
    from kb import service

    conn, spawned = _patch_publish(monkeypatch, dict(OLD_PUBLISHABLE))
    res = await service.publish_doc("doc-1")

    updates = [s for s, _a in conn.executed if "STATUS = 'GENERATING'" in s.upper()]
    assert updates, "publish 应把 status 置 generating"
    # chunk 不再被整体升 confirmed（闸门退役，异步生成时重写）
    assert not any("SET STATUS = 'CONFIRMED'" in s.upper() for s, _a in conn.executed)
    assert spawned == ["doc-1"], "应触发异步向量生成"
    assert res["published_version"] == 3
    assert res["review_flagged"] == 2


@pytest.mark.asyncio
async def test_publish_missing_doc_raises(monkeypatch):
    from kb import service

    conn = _PublishConn({})  # 永远返回空 dict 不是 None；换 None 语义
    monkeypatch.setattr(service, "_pool", lambda: _FakePool(conn))

    async def none_row(sql, *a):
        return None

    conn.fetchrow = none_row  # type: ignore[assignment]
    with pytest.raises(LookupError):
        await service.publish_doc("nope")


# ── _generate_vectors ──────────────────────────────────────────
@pytest.mark.asyncio
async def test_generate_success_sets_published(monkeypatch):
    from kb import service

    conn = _GenConn({"id": "doc-1", "project_id": "proj-1", "text": "hello", "status": "generating"})
    monkeypatch.setattr(service, "_pool", lambda: _FakePool(conn))

    async def fake_ingest(project_id, doc_id, text, *, replace=False):
        return (4, None)

    monkeypatch.setattr(service, "_ingest_quiet", fake_ingest)
    await service._generate_vectors("doc-1")
    assert any("STATUS = 'PUBLISHED'" in s.upper() for s, _a in conn.executed)


@pytest.mark.asyncio
async def test_generate_failure_backs_to_checking(monkeypatch):
    from kb import service

    conn = _GenConn({"id": "doc-1", "project_id": "proj-1", "text": "hello", "status": "generating"})
    monkeypatch.setattr(service, "_pool", lambda: _FakePool(conn))

    async def fake_ingest(project_id, doc_id, text, *, replace=False):
        return (0, "embedding 未配置")

    monkeypatch.setattr(service, "_ingest_quiet", fake_ingest)
    await service._generate_vectors("doc-1")
    assert any("STATUS = 'CHECKING'" in s.upper() for s, _a in conn.executed)
    assert not any("STATUS = 'PUBLISHED'" in s.upper() for s, _a in conn.executed)


@pytest.mark.asyncio
async def test_generate_aborts_when_status_changed(monkeypatch):
    """生成期间被撤回/再编辑（status 已不是 generating）→ 放弃，不写 chunk 不改状态。"""
    from kb import service

    conn = _GenConn({"id": "doc-1", "project_id": "proj-1", "text": "hello", "status": "draft"})
    monkeypatch.setattr(service, "_pool", lambda: _FakePool(conn))
    called: list = []

    async def fake_ingest(*a, **kw):
        called.append(1)
        return (1, None)

    monkeypatch.setattr(service, "_ingest_quiet", fake_ingest)
    await service._generate_vectors("doc-1")
    assert called == []
    assert conn.executed == []


# ── update_doc：已发布改内容回落 checking ─────────────────────────
class _UpdateConn:
    def __init__(self, old_row: dict):
        self.old_row = old_row
        self.executed: list[tuple[str, tuple]] = []
        self.updates: list[str] = []
        self.update_args: list[tuple] = []

    async def fetchrow(self, sql: str, *args):
        s = sql.upper()
        if s.lstrip().startswith("SELECT"):
            return {**self.old_row}
        if "RETURNING DOC_VERSION" in s:
            self.updates.append(sql)
            self.update_args.append(tuple(args))
            v = int(self.old_row.get("doc_version") or 1) + 1
            return {"doc_version": v}
        return None

    async def execute(self, sql: str, *args):
        self.executed.append((sql, tuple(args)))
        return "OK"


def _patch_update(monkeypatch, old_row: dict):
    from kb import service

    conn = _UpdateConn(old_row)
    monkeypatch.setattr(service, "_pool", lambda: _FakePool(conn))

    async def fake_ingest(project_id, doc_id, text_, *, replace=False):
        return (5, None)

    async def fake_get(doc_id, with_text=True):
        return {"id": doc_id, "status": "checking", "doc_version": 4}

    monkeypatch.setattr(service, "_ingest_quiet", fake_ingest)
    monkeypatch.setattr(service, "get_doc", fake_get)
    return conn


@pytest.mark.asyncio
async def test_update_published_content_change_falls_back_to_checking(monkeypatch):
    """已发布文档改内容 → 回落 checking（不再是 draft），并重嵌入。"""
    from kb import service

    old = {"id": "doc-1", "project_id": "proj-1", "text": "hello", "content": {}, "title": "T",
           "doc_version": 3, "status": "published"}
    conn = _patch_update(monkeypatch, old)
    await service.update_doc("doc-1", text="world")
    # UPDATE ... RETURNING 的参数里应出现 'checking'（status 回落查稿）
    assert any("checking" in [str(x) for x in args] for args in conn.update_args), conn.update_args
    assert conn.updates, "应 bump doc_version"


@pytest.mark.asyncio
async def test_update_content_change_resets_ai_status(monkeypatch):
    """内容变了 → ai_status 打回 pending（AI 属性过期，待重新生成）。"""
    from kb import service

    old = {"id": "doc-1", "project_id": "proj-1", "text": "hello", "content": {}, "title": "T",
           "doc_version": 1, "status": "draft"}
    conn = _patch_update(monkeypatch, old)
    await service.update_doc("doc-1", text="world")
    assert any("AI_STATUS = 'PENDING'" in s.upper() for s in conn.updates), conn.updates


@pytest.mark.asyncio
async def test_update_writes_version_id(monkeypatch):
    from kb import service

    old = {"id": "doc-1", "project_id": "proj-1", "text": "hello", "content": {}, "title": "T",
           "doc_version": 1, "status": "draft"}
    conn = _patch_update(monkeypatch, old)
    vid = str(uuid.uuid4())
    await service.update_doc("doc-1", version_id=vid)
    # UPDATE 走 fetchrow(RETURNING)，记账在 updates
    assert any("VERSION_ID = $" in s.upper() for s in conn.updates), conn.updates


# ── unpublish ──────────────────────────────────────────────────
@pytest.mark.asyncio
async def test_unpublish_back_to_draft(monkeypatch):
    from kb import service

    class _Conn:
        async def fetchrow(self, sql, *a):
            return {"id": uuid.uuid4()}

    monkeypatch.setattr(service, "_pool", lambda: _FakePool(_Conn()))

    async def fake_get(doc_id, with_text=True):
        return {"id": doc_id, "status": "draft", "current_snap_id": None}

    monkeypatch.setattr(service, "get_doc", fake_get)
    res = await service.unpublish_doc("doc-1")
    assert res["status"] == "draft"


# ── 状态枚举 ───────────────────────────────────────────────────
def test_doc_statuses_include_new_states():
    from kb.service import DOC_STATUSES, EDITABLE_STATUSES, PUBLISHED_STATUSES

    assert {"draft", "checking", "generating", "published"} <= set(DOC_STATUSES)
    assert "generating" not in PUBLISHED_STATUSES
    assert "checking" not in PUBLISHED_STATUSES
    assert set(EDITABLE_STATUSES) == {"draft", "checking"}


# ── 检索池版本作用域（SQL 断言）───────────────────────────────────
class _SearchConn:
    def __init__(self):
        self.queries: list[str] = []

    async def fetch(self, sql: str, *args):
        self.queries.append(sql)
        return []

    async def fetchval(self, sql: str, *args):
        # vector_ready 列探测：返回 1（模拟 pgvector 在位，走两段式向量路径）。
        return 1


@pytest.mark.asyncio
async def test_search_pool_uses_version_scope(monkeypatch):
    """Stage A SQL 必须：doc.status 过滤 + mc_version 作用域子查询，且不再按 chunk.status 过滤。"""
    from kb import service
    from db import PostgresClient

    conn = _SearchConn()
    monkeypatch.setattr(PostgresClient, "pool", _FakePool(conn), raising=False)

    async def fake_embed(project_id, texts):
        return ([[0.1, 0.2, 0.3]], "m")

    monkeypatch.setattr(service, "embed_for_project", fake_embed)
    monkeypatch.setattr(service, "_VECTOR_COLS_READY", None)  # 重置列探测缓存
    await service.search("proj-1", "q")

    joined = "\n".join(conn.queries)
    assert "mc_version" in joined, "池谓词应含版本作用域子查询"
    assert "d.version_id IS NULL" in joined
    assert "d.status = ANY" in joined
    assert "c.status = 'confirmed'" not in joined, "chunk 闸门已退役，不应再按 chunk.status 过滤"


@pytest.mark.asyncio
async def test_search_current_version_param_widens_pool(monkeypatch):
    from kb import service
    from db import PostgresClient

    conn = _SearchConn()
    monkeypatch.setattr(PostgresClient, "pool", _FakePool(conn), raising=False)

    async def fake_embed(project_id, texts):
        return ([[0.1, 0.2, 0.3]], "m")

    monkeypatch.setattr(service, "embed_for_project", fake_embed)
    monkeypatch.setattr(service, "_VECTOR_COLS_READY", None)  # 重置列探测缓存
    await service.search("proj-1", "q", current_version_id="ver-9")
    joined = "\n".join(conn.queries)
    assert "d.version_id = $" in joined


@pytest.mark.asyncio
async def test_search_metadata_only_no_chunk_scan(monkeypatch):
    """2026-11 需求体系定版：检索面 = 纯元数据——任何查询都不得扫 mc_wiki_chunk
    （正文/分块永不进检索面；十万条量级下正文检索必然全表扫）。"""
    from kb import service
    from db import PostgresClient

    class _ConnWithDocs(_SearchConn):
        async def fetch(self, sql: str, *args):
            self.queries.append(sql)
            if "MC_WIKI_DOC" in sql.upper():
                return [{"id": "d1", "title": "T", "summary": None, "tags": [], "keywords": [],
                         "function_points": [], "ownership": None, "doc_kind": "page",
                         "requirement_id": None, "source": {}, "status": "published",
                         "module_id": None, "module_name": None, "module_code": None,
                         "module_path": None, "score": 40, "matched": ["title"],
                         "sem_score": 0, "updated_at": None}]
            return []

    conn = _ConnWithDocs()
    monkeypatch.setattr(PostgresClient, "pool", _FakePool(conn), raising=False)

    async def fake_embed(project_id, texts):
        return ([[0.1, 0.2, 0.3]], "m")

    monkeypatch.setattr(service, "embed_for_project", fake_embed)
    monkeypatch.setattr(service, "_VECTOR_COLS_READY", None)  # 重置列探测缓存
    await service.search("proj-1", "q")
    joined = "\n".join(conn.queries)
    assert "mc_wiki_chunk" not in joined.lower(), "检索面必须不含 chunk（正文不进检索）"