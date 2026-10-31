"""Wiki 页面 P0 离线测试（不连 PG）。

覆盖三块（wiki-design.md §2/§4/§7 P0）：

1. ``tiptap_json_to_text`` 纯函数——各节点类型断言（heading/paragraph/table/
   codeBlock/list/嵌套/坏结构容错）+ 幂等；
2. ``update_doc`` 哈希闸门——用 monkeypatch mock 连接池，验证「文本哈希不变 → 不重
   嵌入不落快照；变了 → 删旧插新（replace 摄入）+ version+1 + 落版本快照」；
3. 版本表 ``mc_kb_doc_version`` DDL/Model 可导入、方法已注册。
"""
from __future__ import annotations

import pytest


# ── 1. tiptap_json_to_text 纯函数 ────────────────────────────────
def _doc(*blocks) -> dict:
    return {"type": "doc", "content": list(blocks)}


def _p(text: str) -> dict:
    return {"type": "paragraph", "content": [{"type": "text", "text": text}]}


def _h(text: str, level: int = 1) -> dict:
    return {"type": "heading", "attrs": {"level": level}, "content": [{"type": "text", "text": text}]}


def test_tiptap_heading_and_paragraph():
    from kb.service import tiptap_json_to_text

    doc = _doc(_h("安装手册"), _p("第一步：解压安装包。"))
    assert tiptap_json_to_text(doc) == "安装手册\n第一步：解压安装包。"


def test_tiptap_table_rows_cells_joined_by_pipe():
    from kb.service import tiptap_json_to_text

    doc = _doc({
        "type": "table",
        "content": [
            {"type": "tableRow", "content": [
                {"type": "tableHeader", "content": [_p("产品")]},
                {"type": "tableHeader", "content": [_p("版本")]},
            ]},
            {"type": "tableRow", "content": [
                {"type": "tableCell", "content": [_p("安装")]},
                {"type": "tableCell", "content": [_p("v1.2")]},
            ]},
        ],
    })
    assert tiptap_json_to_text(doc) == "产品 | 版本\n安装 | v1.2"


def test_tiptap_code_block_verbatim():
    from kb.service import tiptap_json_to_text

    doc = _doc({"type": "codeBlock", "content": [{"type": "text", "text": "print(1)\nprint(2)"}]})
    assert tiptap_json_to_text(doc) == "print(1)\nprint(2)"


def test_tiptap_lists_with_nesting():
    from kb.service import tiptap_json_to_text

    doc = _doc({
        "type": "bulletList",
        "content": [
            {"type": "listItem", "content": [_p("要点A")]},
            {"type": "listItem", "content": [
                _p("要点B"),
                {"type": "bulletList", "content": [
                    {"type": "listItem", "content": [_p("子项")]},
                ]},
            ]},
        ],
    })
    assert tiptap_json_to_text(doc) == "- 要点A\n- 要点B\n  - 子项"


def test_tiptap_ordered_list_numbers():
    from kb.service import tiptap_json_to_text

    doc = _doc({
        "type": "orderedList",
        "content": [
            {"type": "listItem", "content": [_p("第一")]},
            {"type": "listItem", "content": [_p("第二")]},
        ],
    })
    assert tiptap_json_to_text(doc) == "1. 第一\n2. 第二"


def test_tiptap_image_is_placeholder():
    from kb.service import tiptap_json_to_text

    doc = _doc(_p("前文"), {"type": "image", "attrs": {"src": "https://x/y.png"}}, _p("后文"))
    assert "[图片]" in tiptap_json_to_text(doc)
    assert "y.png" not in tiptap_json_to_text(doc)  # 二进制噪音不进检索文本


@pytest.mark.parametrize("bad", [None, "裸字符串", {"a": 1}, {"type": "doc"}, []])
def test_tiptap_bad_structure_tolerated(bad):
    from kb.service import tiptap_json_to_text

    # 容错：任何怪结构都不抛，返回空串或可读文本。
    out = tiptap_json_to_text(bad)
    assert isinstance(out, str)


def test_tiptap_idempotent():
    from kb.service import tiptap_json_to_text

    doc = _doc(_h("标题"), _p("正文"), {"type": "bulletList", "content": [{"type": "listItem", "content": [_p("项")]}]})
    assert tiptap_json_to_text(doc) == tiptap_json_to_text(doc)


# ── 2. update_doc 哈希闸门（monkeypatch 连接池）──────────────────
class _FakeConn:
    """记录 fetchrow/execute；SELECT 返回 old_row，UPDATE...RETURNING 返回 doc_version。"""

    def __init__(self, old_row: dict):
        self.old_row = old_row
        self.updates: list[str] = []
        self.executed: list[tuple[str, tuple]] = []

    async def fetchrow(self, sql: str, *args):
        s = sql.upper()
        if s.lstrip().startswith("SELECT"):
            return {**self.old_row}
        if "RETURNING DOC_VERSION" in s:
            self.updates.append(sql)
            v = int(self.old_row.get("doc_version") or 1)
            if "DOC_VERSION = DOC_VERSION + 1" in s:
                v += 1
            return {"doc_version": v}
        return None

    async def execute(self, sql: str, *args):
        self.executed.append((sql, tuple(args)))
        return "OK"

    async def fetchval(self, sql: str, *args):  # 防御：update 链路理论上不透支它
        return 0


class _Acquire:
    def __init__(self, conn):
        self.conn = conn

    async def __aenter__(self):
        return self.conn

    async def __aexit__(self, *exc):
        return False


class _FakePool:
    def __init__(self, conn: _FakeConn):
        self.conn = conn

    def acquire(self):
        return _Acquire(self.conn)


OLD = {
    "id": "doc-1",
    "project_id": "proj-1",
    "text": "hello",
    "content": {"type": "doc", "content": [{"type": "paragraph", "content": [{"type": "text", "text": "hello"}]}]},
    "title": "T",
    "doc_version": 3,
    "status": "draft",
}


def _patch_update_env(monkeypatch, text: str, version: int = 3):
    """准备 update_doc 的 mock：连接池 + ingest + get_doc，返回 (conn, ingest_calls)。"""
    from kb import service

    conn = _FakeConn({**OLD, "text": text, "doc_version": version})
    monkeypatch.setattr(service, "_pool", lambda: _FakePool(conn))
    ingest_calls: list = []

    async def fake_ingest(project_id, doc_id, text_, *, replace=False):
        ingest_calls.append((text_, replace))
        return (5, None)

    async def fake_get(doc_id, with_text=True):
        return {"id": doc_id, "project_id": "proj-1", "title": "T", "doc_version": version, "chunks": 5}

    monkeypatch.setattr(service, "_ingest_quiet", fake_ingest)
    monkeypatch.setattr(service, "get_doc", fake_get)
    return conn, ingest_calls


@pytest.mark.asyncio
async def test_update_hash_unchanged_no_reebed(monkeypatch):
    """content 派生 text 与旧 text 相同 → 只改元数据，不重嵌入、不落快照、version 不变。"""
    from kb import service

    conn, ingest_calls = _patch_update_env(monkeypatch, "hello", version=3)
    res = await service.update_doc(
        "doc-1",
        content={"type": "doc", "content": [{"type": "paragraph", "content": [{"type": "text", "text": "hello"}]}]},
    )
    assert res["version_changed"] is False
    assert ingest_calls == []  # 未重嵌入
    snapshots = [s for s, _a in conn.executed if "mc_wiki_doc_version" in s]
    assert snapshots == []  # 未落快照
    assert all("DOC_VERSION = DOC_VERSION + 1" not in u.upper() for u in conn.updates)  # version 未 +1


@pytest.mark.asyncio
async def test_update_hash_changed_delete_insert_and_snapshot(monkeypatch):
    """content 派生 text 变了 → replace 摄入（删旧插新）+ version+1 + 落版本快照。"""
    from kb import service

    conn, ingest_calls = _patch_update_env(monkeypatch, "hello", version=3)
    res = await service.update_doc(
        "doc-1",
        content={"type": "doc", "content": [{"type": "paragraph", "content": [{"type": "text", "text": "world"}]}]},
    )
    assert res["version_changed"] is True
    # replace=True 是 ingest_doc 里「先删旧 chunk 再写新」的开关（见 _ingest_quiet 的语义）。
    assert ingest_calls == [("world", True)]
    # 落版本快照：新 version = 4，text = "world"。
    snapshots = [args for s, args in conn.executed if "mc_wiki_doc_version" in s]
    assert len(snapshots) == 1
    assert snapshots[0][2] == 4  # version
    assert snapshots[0][5] == "world"  # text
    assert any("DOC_VERSION = DOC_VERSION + 1" in u.upper() for u in conn.updates)


@pytest.mark.asyncio
async def test_update_text_channel_still_works(monkeypatch):
    """兼容：只给 text（纯文本页签）也走同一哈希闸门。"""
    from kb import service

    conn, ingest_calls = _patch_update_env(monkeypatch, "old", version=2)
    res = await service.update_doc("doc-1", text="new text")
    assert res["version_changed"] is True
    assert ingest_calls == [("new text", True)]


@pytest.mark.asyncio
async def test_update_metadata_only_no_version_changed(monkeypatch):
    """只改 title、不动内容 → 不重嵌入、version 不变。"""
    from kb import service

    conn, ingest_calls = _patch_update_env(monkeypatch, "hello", version=3)
    res = await service.update_doc("doc-1", title="新标题")
    assert res["version_changed"] is False
    assert ingest_calls == []


@pytest.mark.asyncio
async def test_restore_text_only_snapshot_uses_text_channel(monkeypatch):
    """上传文档快照（content={} 仅 text）恢复必须走 text 通道——走 content 会派生空 text=清空。"""
    from kb import service

    snap = {"content": {}, "text": "上传的原始文本", "title": "T", "summary": None,
            "tags": [], "keywords": [], "function_points": [], "ownership": None}
    calls: list = []

    async def fake_snap(doc_id, version):
        return {**snap, "id": "s1", "doc_id": doc_id, "project_id": "proj-1", "version": version,
                "created_by": None, "created_at": None}

    async def fake_update(doc_id, **kw):
        calls.append(kw)
        return {"id": doc_id, **kw}

    async def fake_save_ai(doc_id, **kw):
        return {"id": doc_id}

    async def fake_get(doc_id, with_text=True):
        return {"id": doc_id, "title": "T"}

    monkeypatch.setattr(service, "get_doc_version", fake_snap)
    monkeypatch.setattr(service, "update_doc", fake_update)
    monkeypatch.setattr(service, "save_ai_fields", fake_save_ai)
    monkeypatch.setattr(service, "get_doc", fake_get)
    await service.restore_doc_version("doc-1", 2)
    assert calls and calls[0].get("text") == "上传的原始文本" and calls[0].get("content") is None


@pytest.mark.asyncio
async def test_restore_missing_snapshot_raises(monkeypatch):
    from kb import service

    async def fake_snap(doc_id, version):
        return None

    monkeypatch.setattr(service, "get_doc_version", fake_snap)
    with pytest.raises(LookupError):
        await service.restore_doc_version("doc-1", 99)


# ── 3. 版本表 DDL/Model 可导入 + 方法注册 ─────────────────────────
def test_doc_version_table_ddl_and_model_importable():
    from kb.models import (
        DDL,
        WikiDocVersion,
        _DOC_VERSION_DDL,
        _INDEX_SQL,
    )

    assert WikiDocVersion._meta.db_table == "mc_wiki_doc_version"
    assert "mc_wiki_doc_version" in _DOC_VERSION_DDL
    assert any("mc_wiki_doc_version" in d for d in DDL)  # asyncpg-only 建表路径也带它
    assert any("idx_wiki_doc_version_doc" in s for s in _INDEX_SQL)  # (doc_id, version DESC)


def test_version_methods_registered():
    from testing_platform.surface import methods as sm

    names = {m.name for m in sm.list_methods()}
    assert {"kb.doc.version.list", "kb.doc.restore"} <= names


def test_version_method_schema_consistent():
    from testing_platform.surface.methods import get_method

    for name in ("kb.doc.version.list", "kb.doc.restore"):
        m = get_method(name)
        props = set((m.params_schema or {}).get("properties") or {})
        for req in (m.params_schema or {}).get("required") or []:
            assert req in props, f"{name}: required {req} 不在 properties"