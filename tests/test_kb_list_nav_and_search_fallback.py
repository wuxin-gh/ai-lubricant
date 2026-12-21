"""kb.doc.list_nav（导航投影）+ kb.search 降级/模块路径 —— 离线测试（不连 PG）。

覆盖三块：

1. ``kb.doc.list_nav`` 方法注册 + service 返回导航投影（无重字段、有 module 名/编号）；
2. ``kb.search``：embedding 配置缺失时降级纯 FTS（不再 422 RuntimeError）、
   结果带 module_id/module_name/module_code（Stage A SELECT 联表）；
3. 方法 schema 一致性（required ⊆ properties）。

FakePool 范式同 test_kb_wiki_modules.py / test_kb_wiki_p0.py。
"""
from __future__ import annotations

import json
import uuid

import pytest


@pytest.fixture(autouse=True)
def _reset_kb_caches():
    """检索/元数据缓存是模块级的——每个测试前清空，避免跨测试串数据。"""
    from kb import service

    service._generation.clear()
    service._meta_cache.clear()
    service._query_cache.clear()
    yield
    service._generation.clear()
    service._meta_cache.clear()
    service._query_cache.clear()


# ── 1. kb.doc.list_nav 注册与投影 ────────────────────────────────
def test_doc_list_nav_registered():
    from testing_platform.surface import methods as sm

    names = {m.name for m in sm.list_methods()}
    assert "kb.doc.list_nav" in names


def test_doc_list_nav_schema_consistent():
    from testing_platform.surface.methods import get_method

    m = get_method("kb.doc.list_nav")
    props = set((m.params_schema or {}).get("properties") or {})
    for req in (m.params_schema or {}).get("required") or []:
        assert req in props


class _Tx:
    def __init__(self, conn):
        self.conn = conn

    async def __aenter__(self):
        return self.conn

    async def __aexit__(self, *exc):
        return False


class _NavConn:
    """覆盖 list_docs_nav 的 SQL 形态（_DOC_NAV_SELECT）。"""

    def __init__(self):
        self.modules: dict[str, dict] = {}
        self.docs: dict[str, dict] = {}

    @staticmethod
    def _is(sql: str, *needles: str) -> bool:
        s = " ".join(sql.split())
        return all(n in s for n in needles)

    async def fetch(self, sql: str, *args):
        if "FROM mc_wiki_doc d" in sql and "LEFT JOIN mc_wiki_module f" in sql \
                and "WHERE d.project_id = $1" in sql and "keywords" not in sql:
            out = []
            for d in self.docs.values():
                if str(d["project_id"]) != str(args[0]):
                    continue
                m = self.modules.get(str(d.get("module_id") or ""))
                out.append({
                    "id": d["id"], "project_id": d["project_id"], "module_id": d.get("module_id"),
                    "module_name": m["name"] if m else None,
                    "module_code": m["code"] if m else None,
                    "title": d["title"], "summary": d.get("summary"),
                    "tags": d.get("tags"), "ai_status": d.get("ai_status"),
                    "status": d["status"], "doc_version": d.get("doc_version"),
                    "text_length": d.get("text_length"), "updated_at": d.get("updated_at"),
                })
            return out
        return []

    async def fetchrow(self, sql: str, *args):
        return None

    async def fetchval(self, sql: str, *args):
        return None

    async def execute(self, sql: str, *args):
        return "OK"

    def transaction(self):
        return _Tx(self)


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


def _make_doc(project_id="proj-1", module_id=None, doc_id=None, **kw) -> dict:
    d = {
        "id": doc_id or str(uuid.uuid4()), "project_id": project_id, "module_id": module_id,
        "title": kw.get("title", "页面"), "summary": kw.get("summary", ""),
        "tags": json.dumps(kw.get("tags") or []), "ai_status": "pending",
        "status": kw.get("status", "draft"), "doc_version": 1,
        "text": kw.get("text", ""),
        "text_length": kw.get("text_length", 100), "updated_at": None,
    }
    d.update({k: v for k, v in kw.items() if k in d})
    return d


@pytest.mark.asyncio
async def test_list_docs_nav_projection(monkeypatch):
    from kb import service

    conn = _NavConn()
    mid = str(uuid.uuid4())
    conn.modules[mid] = {"id": mid, "name": "预售计划列表", "code": "MOD-001"}
    conn.docs["d1"] = _make_doc(doc_id="d1", module_id=mid, title="REQ-0001 提交账号", status="published")
    conn.docs["d2"] = _make_doc(doc_id="d2", title="未归类页")
    monkeypatch.setattr(service, "_pool", lambda: _FakePool(conn))

    res = await service.list_docs_nav("proj-1")
    assert res["total"] == 2
    d1 = next(x for x in res["items"] if x["id"] == "d1")
    assert d1["module_name"] == "预售计划列表"
    assert d1["module_code"] == "MOD-001"
    assert d1["status"] == "published"
    # 导航投影必须有 module 字段与 title；绝不带重字段（text/content/chunk_count）。
    assert "title" in d1 and "text_length" in d1
    for heavy in ("text", "content", "chunk_count", "has_summary_embedding",
                  "keywords", "function_points", "ownership", "ai_error", "ai_text_hash"):
        assert heavy not in d1, f"导航投影不应带重字段 {heavy}"


# ── 2. kb.search 元数据检索（2026-11 定版：正文不进检索面）──────
class _SearchConn:
    """覆盖 search 的 Stage A（元数据条件圈篇）查询。

    命中按 SQL 的 ILIKE 谓词在内存里模拟（mock 不跑真 SQL）；score/matched 由
    真 SQL 算，mock 直接给固定值（排序逻辑的 SQL 端行为由 DB 保证，这里验证
    service 层的条件拼接、结果结构与模块字段带出）。
    """

    def __init__(self, docs):
        self.docs = docs
        self.modules: dict[str, dict] = {}
        self.versions: dict[str, dict] = {}
        self.queries: list[str] = []

    async def fetch(self, sql: str, *args):
        s = " ".join(sql.split()).upper()
        self.queries.append(sql)
        if "SELECT ID, CODE, NAME, STATUS FROM MC_VERSION" in s:
            return [{"id": vid, **row} for vid, row in self.versions.items()]
        if "SELECT ID, PARENT_ID, PATH, NAME FROM MC_WIKI_MODULE" in s:
            return [
                {"id": mid, "parent_id": m.get("parent_id"), "path": m.get("path"), "name": m["name"]}
                for mid, m in self.modules.items()
            ]
        if "MC_WIKI_DOC" in s and "ORDER BY SCORE" in s:
            like_terms = [a for a in args if isinstance(a, str) and a.startswith("%")]
            out = []
            for d in self.docs:
                hay = " ".join([
                    d.get("title") or "", d.get("summary") or "",
                    d.get("tags") if isinstance(d.get("tags"), str) else str(d.get("tags") or ""),
                ])
                if like_terms and not all(t.strip("%").lower() in hay.lower() for t in like_terms):
                    continue
                m = self.modules.get(str(d.get("module_id")))
                out.append({
                    "id": d["id"], "title": d["title"], "summary": d.get("summary"),
                    "tags": d.get("tags"), "keywords": d.get("keywords"),
                    "function_points": d.get("function_points"), "ownership": d.get("ownership"),
                    "status": d.get("status", "published"),
                    "doc_kind": d.get("doc_kind", "page"),
                    "requirement_id": d.get("requirement_id"),
                    "source": d.get("source", {}),
                    "module_id": d.get("module_id"),
                    "module_name": (m or {}).get("name"),
                    "module_code": (m or {}).get("code"),
                    "module_path": (m or {}).get("path"),
                    "score": 40, "matched": ["title"], "sem_score": 0,
                    "updated_at": None,
                })
            return out
        return []

    async def fetchrow(self, sql: str, *args):
        return None

    async def fetchval(self, sql: str, *args):
        return None

    async def execute(self, sql: str, *args):
        return "OK"

    def transaction(self):
        return _Tx(self)


def _make_search_doc(project_id="proj-1", module_id=None, doc_id=None, **kw) -> dict:
    d = {
        "id": doc_id or str(uuid.uuid4()), "project_id": project_id, "module_id": module_id,
        "title": kw.get("title", "页面"), "summary": kw.get("summary", ""),
        "tags": json.dumps(kw.get("tags") or []), "ai_status": "pending",
        "status": kw.get("status", "published"), "doc_version": 1,
        "text": kw.get("text", ""),
        "text_length": kw.get("text_length", 100), "updated_at": None,
        "doc_kind": "page", "requirement_id": None, "source": {},
    }
    d.update({k: v for k, v in kw.items() if k in d})
    return d


@pytest.mark.asyncio
async def test_search_text_hits_metadata_without_embedding(monkeypatch):
    """项目没配 embedding → 元数据文字命中照常（不抛）；正文不参与命中。"""
    from kb import service

    mid = str(uuid.uuid4())
    conn = _SearchConn([
        _make_search_doc(module_id=mid, title="登录页", summary="登录页需求，含短信验证码"),
    ])
    conn.modules = {mid: {"name": "账号与登录", "code": "MOD-001", "path": "账号域 › 账号与登录"}}
    monkeypatch.setattr(service, "_pool", lambda: _FakePool(conn))

    async def fake_vector_ready(conn=None):
        return False

    async def failing_embed(project_id, texts):
        raise RuntimeError("项目未配置 wiki embedding")

    monkeypatch.setattr(service, "vector_ready", fake_vector_ready)
    monkeypatch.setattr(service, "embed_for_project", failing_embed)

    items = await service.search("proj-1", "登录")
    assert len(items) == 1
    assert items[0]["doc_title"] == "登录页"
    assert items[0]["via"] == "metadata"
    assert items[0]["matched"]
    assert items[0]["score"] > 0
    assert "mc_wiki_chunk" not in "\n".join(conn.queries).lower()


@pytest.mark.asyncio
async def test_search_title_does_not_scan_body(monkeypatch):
    """正文里出现「验证码」但标题/简述没有 → q='验证码' 不命中（正文不进检索面）。"""
    from kb import service

    mid = str(uuid.uuid4())
    conn = _SearchConn([
        _make_search_doc(module_id=mid, title="登录页", summary="登录页需求",
                         text="登录需要短信验证码"),
    ])
    conn.modules = {mid: {"name": "账号与登录", "code": "MOD-001"}}
    monkeypatch.setattr(service, "_pool", lambda: _FakePool(conn))

    async def fake_vector_ready(conn=None):
        return False

    monkeypatch.setattr(service, "vector_ready", fake_vector_ready)

    items = await service.search("proj-1", "验证码")
    assert items == []


@pytest.mark.asyncio
async def test_search_result_carries_module_and_kind_fields(monkeypatch):
    """结果带 module_id/module_name/module_code/module_path/doc_kind/source。"""
    from kb import service

    mid = str(uuid.uuid4())
    conn = _SearchConn([
        _make_search_doc(module_id=mid, title="登录页", summary="登录",
                         doc_kind="page", source={"type": "figma", "url": "https://figma.com/x"}),
    ])
    conn.modules = {mid: {"name": "账号与登录", "code": "MOD-001", "path": "账号域 › 账号与登录"}}
    monkeypatch.setattr(service, "_pool", lambda: _FakePool(conn))

    async def fake_vector_ready(conn=None):
        return False

    monkeypatch.setattr(service, "vector_ready", fake_vector_ready)

    items = await service.search("proj-1", "登录")
    assert items[0]["module_id"] == mid
    assert items[0]["module_name"] == "账号与登录"
    assert items[0]["module_code"] == "MOD-001"
    assert items[0]["module_path"] == "账号域 › 账号与登录"
    assert items[0]["doc_kind"] == "page"
    assert items[0]["source"]["type"] == "figma"


@pytest.mark.asyncio
async def test_search_version_filter_resolves_code(monkeypatch):
    """version='v1.0.6' 按 mc_version.code 解析成版本过滤（非文本兜底）。"""
    from kb import service

    vid = str(uuid.uuid4())
    conn = _SearchConn([_make_search_doc(title="登录页", summary="登录")])
    conn.versions = {vid: {"id": vid, "code": "v1.0.6", "name": "十一月迭代", "status": "active"}}
    monkeypatch.setattr(service, "_pool", lambda: _FakePool(conn))

    async def fake_vector_ready(conn=None):
        return False

    monkeypatch.setattr(service, "vector_ready", fake_vector_ready)

    await service.search("proj-1", "登录", version="v1.0.6")
    assert "d.version_id = $" in "\n".join(conn.queries)


@pytest.mark.asyncio
async def test_search_module_subtree_requires_existing_module(monkeypatch):
    """module_id 不存在 → LookupError（条件错误显式抛，不静默空结果）。"""
    from kb import service

    conn = _SearchConn([])
    monkeypatch.setattr(service, "_pool", lambda: _FakePool(conn))

    async def fake_vector_ready(conn=None):
        return False

    monkeypatch.setattr(service, "vector_ready", fake_vector_ready)

    with pytest.raises(LookupError):
        await service.search("proj-1", "x", module_id=str(uuid.uuid4()))


# ── 3. kb.workspace 聚合读 ───────────────────────────────────────
def test_workspace_registered():
    from testing_platform.surface import methods as sm

    names = {m.name for m in sm.list_methods()}
    assert "kb.workspace" in names


@pytest.mark.asyncio
async def test_workspace_aggregates_three_reads(monkeypatch):
    from kb import service

    async def fake_stats(project_id):
        return {"project_id": project_id, "doc_count": 2, "published_count": 0, "chunk_count": 0}

    async def fake_modules(project_id):
        return {"items": [{"id": "m1", "name": "域"}], "total": 1}

    async def fake_docs(project_id):
        return {"items": [{"id": "d1", "title": "页"}], "total": 1}

    monkeypatch.setattr(service, "project_wiki_stats", fake_stats)
    monkeypatch.setattr(service, "list_modules", fake_modules)
    monkeypatch.setattr(service, "list_docs_nav", fake_docs)

    ws = await service.workspace("proj-1")
    assert ws["stats"]["doc_count"] == 2
    assert ws["modules"][0]["name"] == "域"
    assert ws["docs"][0]["title"] == "页"
    assert ws["docs_total"] == 1


def test_search_method_description_mentions_metadata_only():
    """方法描述要写明「检索面=元数据、正文永不进检索面」契约（agent 知道该写哪些字段）。"""
    from testing_platform.surface.methods import get_method

    m = get_method("kb.search")
    desc = m.description or ""
    assert "正文永不进检索面" in desc or "元数据检索" in desc
