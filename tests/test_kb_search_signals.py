"""``kb.service.search`` 的 ``signals`` 字段离线测试（不连 PG）。

覆盖检索可视化的四态（任务口径）：

1. 双路命中（both）：fts_rank / vec_rank / vec_sim 都有；
2. 仅关键词（fts）：vec_rank / vec_sim 为 None；
3. 仅语义（vector）：fts_rank 为 None；
4. 排名 1-based 且与两路各自顺序一致。

手法同 ``test_kb_wiki_p0.py``：monkeypatch ``db.PostgresClient.pool`` 为假池
（fetch 按 SQL 特征分流 FTS/向量两条查询），``embed_for_kb`` 返回固定向量，
numpy 余弦在假数据上可精确断言。
"""
from __future__ import annotations

import uuid

import pytest


class _FakeConn:
    """按 SQL 特征分流：含 ts_rank_cd → FTS 路；含 embedding → 向量路。"""

    def __init__(self, fts_rows: list[dict], vec_rows: list[dict]):
        self.fts_rows = fts_rows
        self.vec_rows = vec_rows

    async def fetch(self, sql: str, *args):
        if "ts_rank_cd" in sql:
            return list(self.fts_rows)
        return list(self.vec_rows)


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


def _row(chunk_id: str, *, embedding=None, text="t") -> dict:
    return {
        "id": uuid.UUID(chunk_id),
        "doc_id": uuid.UUID(chunk_id),  # doc_id 与 chunk 同 UUID 即可（不断言归属）
        "chunk_index": 0,
        "text": text,
        **({"embedding": embedding} if embedding is not None else {}),
    }


A = str(uuid.uuid4())  # 双路命中：FTS 第 2、向量第 1（cos=1.0）
B = str(uuid.uuid4())  # 仅关键词：FTS 第 1
C = str(uuid.uuid4())  # 仅语义：向量第 2（cos=0.0）


@pytest.mark.asyncio
async def test_search_signals_four_states(monkeypatch):
    """both / fts-only / vector-only 三态 + 1-based 排名 + None 语义。"""
    import db
    from kb import service

    fts_rows = [_row(B), _row(A)]  # B 排第 1、A 排第 2
    vec_rows = [
        _row(A, embedding=[1.0, 0.0]),   # 与查询向量同向 → cos 1.0，向量第 1
        _row(C, embedding=[0.0, 1.0]),   # 正交 → cos 0.0，向量第 2
    ]
    conn = _FakeConn(fts_rows, vec_rows)
    monkeypatch.setattr(db.PostgresClient, "pool", _FakePool(conn))

    async def fake_embed(kb_id, texts, **kw):
        return ([[1.0, 0.0]], "fake-model")

    monkeypatch.setattr(service, "embed_for_kb", fake_embed)

    items = await service.search("kb-1", "query", top_k=8)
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
    fts_rows = [_row(e)]
    vec_rows = [_row(d, embedding=[1.0, 0.0])]
    conn = _FakeConn(fts_rows, vec_rows)
    monkeypatch.setattr(db.PostgresClient, "pool", _FakePool(conn))

    async def fake_embed(kb_id, texts, **kw):
        return ([[1.0, 0.0]], "fake-model")

    monkeypatch.setattr(service, "embed_for_kb", fake_embed)

    items = await service.search("kb-1", "q", top_k=8)
    by_cid = {it["chunk_id"]: it for it in items}
    assert by_cid[d]["signals"]["vec_rank"] == 1 and by_cid[d]["signals"]["fts_rank"] is None
    assert by_cid[e]["signals"]["fts_rank"] == 1 and by_cid[e]["signals"]["vec_rank"] is None
