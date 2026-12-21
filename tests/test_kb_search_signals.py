"""``kb.service.search`` 的**元数据检索契约**离线测试（不连 PG）。

2026-11 需求体系定版后，检索不再有 chunk 级两段式（正文不进检索面）。这里覆盖：

1. 排序权重契约（:data:`kb.service.SEARCH_WEIGHTS`）——标签精准 > 说明页入口 >
   标题整段 > 标题 > 简述 > 关键词 > 功能点/模块路径 > 来源/附件；语义上限可调。
2. 结果映射：score / matched / sem_score / doc_kind / source 从 SQL 行透传到接口。
3. 查询缓存：相同条件第二次调用不再打 DB（写路径 _bump_generation 负责失效）。

SQL 端的实际打分（CASE 加权）由数据库执行，离线不重复模拟——这里断言的是
service 层的契约与缓存行为。
"""
from __future__ import annotations

import uuid

import pytest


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


class _CountingConn:
    def __init__(self, rows):
        self.rows = rows
        self.search_calls = 0
        self.queries: list[str] = []

    async def fetch(self, sql: str, *args):
        s = " ".join(sql.split()).upper()
        self.queries.append(sql)
        if "SELECT ID, CODE, NAME, STATUS FROM MC_VERSION" in s:
            return []
        if "SELECT ID, PARENT_ID, PATH, NAME FROM MC_WIKI_MODULE" in s:
            return []
        if "MC_WIKI_DOC" in s and "ORDER BY SCORE" in s:
            self.search_calls += 1
            return list(self.rows)
        return []

    async def fetchrow(self, sql: str, *args):
        return None

    async def fetchval(self, sql: str, *args):
        return None

    async def execute(self, sql: str, *args):
        return "OK"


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


def _row(doc_id: str, *, score=40.0, matched=("title",), kind="page") -> dict:
    return {
        "id": uuid.UUID(doc_id), "title": "T", "summary": "S", "tags": [], "keywords": [],
        "function_points": [], "ownership": None, "status": "published",
        "doc_kind": kind, "requirement_id": None, "source": {"type": "manual", "note": "n"},
        "module_id": None, "module_name": None, "module_code": None, "module_path": None,
        "score": score, "matched": list(matched), "sem_score": 0.0, "updated_at": None,
    }


def test_search_weight_contract():
    """权重契约：标签精准最强，说明页入口次之，标题 > 简述 > 关键词 > 其余。"""
    from kb.service import SEARCH_WEIGHTS as W

    assert W["tag_exact"] > W["module_page"]
    assert W["module_page"] > W["title_full"]
    assert W["title_full"] > W["title"]
    assert W["title"] > W["summary"]
    assert W["summary"] > W["keyword_exact"]
    assert W["keyword_exact"] > W["function_point"]
    assert W["function_point"] >= W["module_path"]
    assert W["module_path"] > W["source"]
    assert W["source"] >= W["attachment"]
    assert W["semantic"] > 0


@pytest.mark.asyncio
async def test_search_maps_score_and_matched(monkeypatch):
    """SQL 行 → 接口结果：score/matched/sem_score/doc_kind/source 全部透传。"""
    from kb import service

    d = str(uuid.uuid4())
    conn = _CountingConn([_row(d, score=115.0, matched=("doc_kind", "tag"), kind="module")])
    monkeypatch.setattr(service, "_pool", lambda: _FakePool(conn))

    async def no_vec(conn=None):
        return False

    monkeypatch.setattr(service, "vector_ready", no_vec)

    items = await service.search("proj-1", "支付")
    assert len(items) == 1
    it = items[0]
    assert it["doc_id"] == d
    assert it["score"] == pytest.approx(115.0)
    assert it["matched"] == ["doc_kind", "tag"]
    assert it["doc_kind"] == "module"
    assert it["via"] == "metadata"
    assert it["source"]["type"] == "manual"


@pytest.mark.asyncio
async def test_search_query_cache_hits_once(monkeypatch):
    """相同条件第二次调用走查询缓存（不再打 DB）；条件变化则重新查。"""
    from kb import service

    d = str(uuid.uuid4())
    conn = _CountingConn([_row(d)])
    monkeypatch.setattr(service, "_pool", lambda: _FakePool(conn))

    async def no_vec(conn=None):
        return False

    monkeypatch.setattr(service, "vector_ready", no_vec)

    first = await service.search("proj-1", "登录", top_k=5)
    second = await service.search("proj-1", "登录", top_k=5)
    assert first == second
    assert conn.search_calls == 1, "同条件应命中查询缓存"

    await service.search("proj-1", "登录", top_k=6)
    assert conn.search_calls == 2, "条件变化应重新查询"


@pytest.mark.asyncio
async def test_anchored_module_page_boost_in_sql(monkeypatch):
    """按模块子树检索时，被检索模块自己的说明页要拿到置顶加权（SQL 里出现 160 分支）。"""
    from kb import service

    conn = _CountingConn([_row(str(uuid.uuid4()))])
    conn.module_tree = {
        "m-root": {"parent_id": None, "path": "域 › 模块", "name": "模块"},
    }

    orig_fetch = conn.fetch

    async def fetch(sql, *args):
        s = " ".join(sql.split()).upper()
        if "SELECT ID, PARENT_ID, PATH, NAME FROM MC_WIKI_MODULE" in s:
            return [{"id": k, "parent_id": v["parent_id"], "path": v["path"], "name": v["name"]}
                    for k, v in conn.module_tree.items()]
        return await orig_fetch(sql, *args)

    conn.fetch = fetch  # type: ignore[assignment]
    monkeypatch.setattr(service, "_pool", lambda: _FakePool(conn))

    async def no_vec(conn=None):
        return False

    monkeypatch.setattr(service, "vector_ready", no_vec)

    await service.search("proj-1", "卡片", module_id="m-root")
    joined = "\n".join(conn.queries)
    assert "THEN 160" in joined, "锚点说明页置顶加权缺失"
    assert "d.doc_kind <> 'module'" not in joined, "未按版本检索时不应排除模块说明页"
