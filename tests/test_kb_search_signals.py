"""``kb.service.search`` 的 ``signals`` 字段离线测试（不连 PG）。

覆盖检索可视化的四态（任务口径）：

1. 双路命中（both）：fts_rank / vec_rank / vec_sim 都有；
2. 仅关键词（fts）：vec_rank / vec_sim 为 None；
3. 仅语义（vector）：fts_rank 为 None；
4. 排名 1-based 且与两路各自顺序一致。

两段式（2026-10-31）：假 conn 按 SQL 特征分流三类查询——Stage A（mc_wiki_doc）返回
候选篇；Stage B FTS（ts_rank_cd）返回 fts_rows；Stage B 向量（c.embedding <=>）返回
vec_rows（sim 由 SQL 算，测试直接给）。``embed_for_project`` 返回固定查询向量。
"""
from __future__ import annotations

import uuid

import pytest


class _FakeConn:
    """按 SQL 特征分流：Stage A doc / Stage B FTS / Stage B 向量。

    ``fetchval`` 只会被 :func:`kb.service.vector_ready` 的列探测调用——返回 1 模拟
    「pgvector 在位」（有 summary_embedding 列），让向量路照常被测试。
    """

    def __init__(self, docs: list[dict], fts_rows: list[dict], vec_rows: list[dict]):
        self.docs = docs
        self.fts_rows = fts_rows
        self.vec_rows = vec_rows

    async def fetch(self, sql: str, *args):
        s = sql.upper()
        if "TS_RANK_CD" in s:
            return list(self.fts_rows)
        if "C.EMBEDDING" in s and "MC_WIKI_CHUNK" in s:
            return list(self.vec_rows)
        if "MC_WIKI_DOC" in s:  # Stage A
            return list(self.docs)
        return []

    async def fetchval(self, sql: str, *args):
        # information_schema.columns 探测：有列 → 1（模拟 pgvector 在位）。
        return 1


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


def _doc(doc_id: str) -> dict:
    return {
        "id": uuid.UUID(doc_id), "title": "T", "summary": None, "tags": [], "keywords": [],
        "function_points": [], "ownership": None, "facet_hit": False, "fts_hit": False,
        "sem_dist": 0.1,
    }


def _row(chunk_id: str, *, sim=None, text="t") -> dict:
    r = {
        "id": uuid.UUID(chunk_id),
        "doc_id": uuid.UUID(chunk_id),  # doc_id 与 chunk 同 UUID 即可（不断言归属）
        "chunk_index": 0,
        "text": text,
    }
    if sim is not None:
        r["sim"] = sim
    return r


A = str(uuid.uuid4())  # 双路命中：FTS 第 2、向量第 1（sim=1.0）
B = str(uuid.uuid4())  # 仅关键词：FTS 第 1
C = str(uuid.uuid4())  # 仅语义：向量第 2（sim=0.0）


@pytest.mark.asyncio
async def test_search_signals_four_states(monkeypatch):
    """both / fts-only / vector-only 三态 + 1-based 排名 + None 语义。"""
    import db
    from kb import service

    docs = [_doc(A), _doc(B), _doc(C)]
    fts_rows = [_row(B), _row(A)]  # B 排第 1、A 排第 2
    vec_rows = [
        _row(A, sim=1.0),  # 向量第 1
        _row(C, sim=0.0),  # 向量第 2
    ]
    conn = _FakeConn(docs, fts_rows, vec_rows)
    monkeypatch.setattr(db.PostgresClient, "pool", _FakePool(conn))

    async def fake_embed(project_id, texts, **kw):
        return ([[1.0, 0.0]], "fake-model")

    monkeypatch.setattr(service, "embed_for_project", fake_embed)
    monkeypatch.setattr(service, "_VECTOR_COLS_READY", None)  # 重置列探测缓存

    items = await service.search("proj-1", "query", top_k=8)
    by_cid = {it["chunk_id"]: it for it in items}
    assert set(by_cid) == {A, B, C}

    # 1) 双路命中
    sig_a = by_cid[A]["signals"]
    assert sig_a["via"] == "both"
    assert sig_a["fts_rank"] == 2 and sig_a["vec_rank"] == 1
    assert sig_a["vec_sim"] == pytest.approx(1.0)

    # 2) 仅关键词：向量路字段必须为 None
    sig_b = by_cid[B]["signals"]
    assert sig_b["via"] == "fts"
    assert sig_b["fts_rank"] == 1
    assert sig_b["vec_rank"] is None and sig_b["vec_sim"] is None

    # 3) 仅语义：FTS 路字段必须为 None
    sig_c = by_cid[C]["signals"]
    assert sig_c["via"] == "vector"
    assert sig_c["fts_rank"] is None
    assert sig_c["vec_rank"] == 2
    assert sig_c["vec_sim"] == pytest.approx(0.0)

    # 4) 不改返回结构其他部分：原字段仍在。
    for it in items:
        assert {"chunk_id", "doc_id", "chunk_index", "text", "score", "source_ref"} <= set(it)
        assert it["source_ref"]["chunk_id"] == it["chunk_id"]


@pytest.mark.asyncio
async def test_search_signals_rank_ordering(monkeypatch):
    """RRF 融合排序不覆盖 signals 里的**路内**排名（路内 1-based 独立于总分名次）。"""
    import db
    from kb import service

    # D 只在向量路第 1；E 只在 FTS 路第 1 → 两者总分相同（RRF 同 1/(60+1)），
    # 名次先后取决于 dict 序，但各自路内排名必须分别是 1。
    d, e = str(uuid.uuid4()), str(uuid.uuid4())
    docs = [_doc(d), _doc(e)]
    fts_rows = [_row(e)]
    vec_rows = [_row(d, sim=1.0)]
    conn = _FakeConn(docs, fts_rows, vec_rows)
    monkeypatch.setattr(db.PostgresClient, "pool", _FakePool(conn))

    async def fake_embed(project_id, texts, **kw):
        return ([[1.0, 0.0]], "fake-model")

    monkeypatch.setattr(service, "embed_for_project", fake_embed)
    monkeypatch.setattr(service, "_VECTOR_COLS_READY", None)  # 重置列探测缓存

    items = await service.search("proj-1", "q", top_k=8)
    by_cid = {it["chunk_id"]: it for it in items}
    assert by_cid[d]["signals"]["vec_rank"] == 1 and by_cid[d]["signals"]["fts_rank"] is None
    assert by_cid[e]["signals"]["fts_rank"] == 1 and by_cid[e]["signals"]["vec_rank"] is None