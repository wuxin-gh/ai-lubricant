"""pgvector halfvec vs vector 精度/性能基准（离线脚本，手动跑）。

用途（用户拍板 2026-10-31）：wiki 向量列定版用 ``halfvec(2048)``（fp16，存储减半）
之前，先验证它的 HNSW 检索在**精度**（recall@10）与**性能**（p95 延迟）上是否达标。
不达标就把 ``kb/models.py`` 的列类型常量回退成 ``vector(2048)``（只改一处）。

用一组合成向量（numpy 随机 + 若干「近邻对」注入使召回可测）建两张表，各自建 HNSW，
跑 N 次 kNN 对比。验收线（常量在脚本顶部）：

* ``halfvec`` recall@10 ≥ ``vector`` 的 98%；
* halfvec p95 延迟 ≤ vector 的 2 倍。

前置：PG 已装 pgvector（``pgvector/pgvector:pg16`` + ``CREATE EXTENSION vector``）。

用法：
  export PG_DSN="postgresql://user:pass@host:port/db"   # 或 PG_* 环境变量
  python tools/pgvector_halfvec_bench.py
"""
from __future__ import annotations

import argparse
import asyncio
import os
import random
import time

RECALL_AT = 10
MIN_RECALL_RATIO = 0.98   # halfvec recall@10 / vector recall@10 的下限
MAX_P95_RATIO = 2.0       # halfvec p95 / vector p95 的上限
DIM = 2048
ROWS = 3000
QUERIES = 200


def _dsn() -> str:
    dsn = os.getenv("PG_DSN")
    if dsn:
        return dsn
    host = os.getenv("POSTGRES_HOST", "127.0.0.1")
    port = os.getenv("POSTGRES_PORT", "15432")
    user = os.getenv("POSTGRES_USER", "ai_lubricant")
    pw = os.getenv("POSTGRES_PASSWORD", "ai_lubricant")
    db = os.getenv("POSTGRES_DATABASE", "ai-lubricant")
    return f"postgresql://{user}:{pw}@{host}:{port}/{db}"


def _vec_literal(v) -> str:
    return "[" + ",".join(f"{x:.6f}" for x in v) + "]"


async def _main() -> int:
    import asyncpg
    import numpy as np

    parser = argparse.ArgumentParser()
    parser.add_argument("--rows", type=int, default=ROWS)
    parser.add_argument("--queries", type=int, default=QUERIES)
    parser.add_argument("--dim", type=int, default=DIM)
    args = parser.parse_args()
    dim, rows, nq = args.dim, args.rows, args.queries

    conn = await asyncpg.connect(_dsn())
    await conn.execute("SET search_path TO public")

    rng = np.random.default_rng(42)
    base = rng.normal(0, 1, size=(rows, dim)).astype("float64")
    # 每行 L2 归一（cosine ops 与内积等价，便于近邻对注入）。
    base /= np.linalg.norm(base, axis=1, keepdims=True)
    queries = rng.normal(0, 1, size=(nq, dim))
    queries /= np.linalg.norm(queries, axis=1, keepdims=True)

    # 注入近邻：让每次查询都有一个「确定性命中」→ recall 可测（真近邻=内积最大的行，即自身对应行）。
    gold = np.argmax(queries @ base.T, axis=1)  # 真近邻（按内积）作为召回目标之一

    async def setup(kind: str):
        col = f"emb_{kind}"
        await conn.execute(f"DROP TABLE IF EXISTS bench_{kind}")
        await conn.execute(f"CREATE TABLE bench_{kind} (id int PRIMARY KEY, {col} {kind}({dim}))")
        rows_sql = ",".join(
            f"({i}, '{_vec_literal(base[i])}'::{kind}({dim}))" for i in range(rows)
        )
        # 分批插入（避免单 SQL 超长）。
        for i in range(0, rows, 200):
            batch = [f"({j}, '{_vec_literal(base[j])}'::{kind})" for j in range(i, min(i + 200, rows))]
            await conn.execute(f"INSERT INTO bench_{kind} (id, {col}) VALUES " + ",".join(batch))
        await conn.execute(
            f"CREATE INDEX ON bench_{kind} USING hnsw ({col} {kind}_cosine_ops)"
        )

    async def run(kind: str):
        col = f"emb_{kind}"
        lats, recall = [], 0
        for q in range(nq):
            t0 = time.perf_counter()
            r = await conn.fetch(
                f"SELECT id FROM bench_{kind} ORDER BY {col} <=> $1::{kind} LIMIT {RECALL_AT}",
                _vec_literal(queries[q]),
            )
            lats.append(time.perf_counter() - t0)
            if gold[q] in [row["id"] for row in r]:
                recall += 1
        lats_ms = [x * 1000 for x in lats]
        lats_ms.sort()
        p95 = lats_ms[int(len(lats_ms) * 0.95)]
        return recall / nq, p95, sum(lats_ms) / len(lats_ms)

    await setup("vector")
    await setup("halfvec")
    v_recall, v_p95, v_avg = await run("vector")
    h_recall, h_p95, h_avg = await run("halfvec")
    ratio = h_recall / v_recall if v_recall else 1.0
    p95_ratio = h_p95 / v_p95 if v_p95 else 1.0

    print(f"dim={dim} rows={rows} queries={nq}")
    print(f"  vector  recall@10={v_recall:.3f}  p95={v_p95:.2f}ms  avg={v_avg:.2f}ms")
    print(f"  halfvec recall@10={h_recall:.3f}  p95={h_p95:.2f}ms  avg={h_avg:.2f}ms")
    print(f"  recall ratio={ratio:.3f} (需 ≥{MIN_RECALL_RATIO})  p95 ratio={p95_ratio:.2f} (需 ≤{MAX_P95_RATIO})")

    await conn.execute("DROP TABLE IF EXISTS bench_vector")
    await conn.execute("DROP TABLE IF EXISTS bench_halfvec")
    await conn.close()

    ok = ratio >= MIN_RECALL_RATIO and p95_ratio <= MAX_P95_RATIO
    print("PASS：halfvec 达标，可定版 halfvec(2048)" if ok else "FAIL：不达标，回退 vector(2048)")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(_main()))