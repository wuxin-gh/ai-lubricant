"""旧知识库（mc_kb_*）数据 → 新库 wiki（mc_wiki_*）跨库迁移脚本。

场景：新库全新搭建（服务 boot 已建好 mc_wiki_* 表），把旧库里仅剩的 kb 数据
（mc_kb_doc / mc_kb_chunk / mc_kb_doc_version / mc_kb_review_flag）转换后搬过来。

幂等：docs/versions/flags 用 ON CONFLICT (id) DO NOTHING；chunks 按目标已有 id 去重。
重复执行安全。旧库只读，不改动。

用法（在仓库根目录；DSN 也可用环境变量 PG_DSN / POSTGRES_* 提供）：

    python tools/migrate_kb_to_wiki.py \
        --from-dsn "postgresql://docmost:123456@10.31.2.56:15432/model-api" \
        --to-dsn   "postgresql://ai_lubricant:***@<新库host>:5432/ai-lubricant"

两个 DSN 相同 = 原地迁移（等价于 boot 自动做的那份）。
退出码：0 成功 / 1 失败。
"""
from __future__ import annotations

import argparse
import asyncio
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from kb.models import WIKI_EMBEDDING_DIM  # noqa: E402


def _env_dsn() -> str:
    """从 .env / 环境变量拼 DSN（.env 在仓库根，KEY=VALUE 逐行）。"""
    env_path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".env")
    if os.path.exists(env_path):
        with open(env_path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, _, v = line.partition("=")
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))
    host = os.getenv("POSTGRES_HOST", "127.0.0.1")
    port = os.getenv("POSTGRES_PORT", "15432")
    user = os.getenv("POSTGRES_USER", "docmost")
    pw = os.getenv("POSTGRES_PASSWORD", "123456")
    db = os.getenv("POSTGRES_DATABASE", "model-api")
    return f"postgresql://{user}:{pw}@{host}:{port}/{db}"


def _vec_literal(vec) -> str:
    return "[" + ",".join(f"{float(x):.6f}" for x in vec) + "]"


async def _vec_ready(conn) -> bool:
    """目标库是否有 summary_embedding 列（= pgvector 已装 + boot 已建向量列）。"""
    return bool(await conn.fetchval(
        "SELECT count(*) FROM information_schema.columns "
        "WHERE table_name='mc_wiki_doc' AND column_name='summary_embedding'"
    ))


async def _first_project(conn) -> str | None:
    return await conn.fetchval("SELECT id FROM mc_projects ORDER BY created_at LIMIT 1")


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--from-dsn", default=None, help="旧库 DSN（默认 .env 的 POSTGRES_*）")
    ap.add_argument("--to-dsn", default=None, help="新库 DSN（默认同 from）")
    args = ap.parse_args()
    from_dsn = args.from_dsn or _env_dsn()
    to_dsn = args.to_dsn or from_dsn

    import asyncpg

    src = await asyncpg.connect(from_dsn, timeout=30)
    dst = await asyncpg.connect(to_dsn, timeout=30)

    # 前置检查：目标新库必须已被服务 boot 过（mc_wiki_doc 存在）
    if not await dst.fetchval("SELECT to_regclass('public.mc_wiki_doc')"):
        print("!! 新库还没有 mc_wiki_doc —— 先把服务指向新库并重启一次（boot 建表），再跑本脚本")
        return 1
    if not await src.fetchval("SELECT to_regclass('public.mc_kb_doc')"):
        print("旧库没有 mc_kb_doc —— 无旧知识库数据，无事可做")
        return 0

    vec_ready = await _vec_ready(dst)
    fallback_project = await _first_project(dst)
    print(f"源: {from_dsn.split('@')[-1]}  →  目标: {to_dsn.split('@')[-1]}")
    print(f"目标向量列可用: {vec_ready}（无 pgvector 时 embedding 跳过）")

    n_docs = n_chunks = n_versions = n_flags = 0

    # ── docs（源侧 join mc_kb 取 project 兜底）──
    doc_rows = await src.fetch("""
        SELECT d.id, d.project_id, d.version_id, d.title, d.content, d.text, d.status,
               d.version, d.current_version_id, d.created_by, d.created_at, d.updated_at
        FROM mc_kb_doc d LEFT JOIN mc_kb k ON k.id = d.kb_id
    """)
    for r in doc_rows:
        pid = r["project_id"] or fallback_project
        await dst.execute("""
            INSERT INTO mc_wiki_doc
                (id, project_id, version_id, title, content, text, summary, tags, keywords,
                 function_points, ownership, ai_status, status, doc_version, current_snap_id,
                 created_by, created_at, updated_at)
            VALUES ($1,$2,$3,$4,$5,$6,'','[]'::jsonb,'[]'::jsonb,'[]'::jsonb,NULL,'pending',$7,$8,$9,$10,$11,$12)
            ON CONFLICT (id) DO NOTHING
        """, r["id"], pid, r["version_id"], r["title"], r["content"], r["text"],
            "published" if r["status"] == "active" else r["status"],
            r["version"] or 1, r["current_version_id"], r["created_by"],
            r["created_at"], r["updated_at"])
        n_docs += 1
    print(f"docs: 读 {len(doc_rows)} 篇（目标表现有 {await dst.fetchval('SELECT count(*) FROM mc_wiki_doc')} 行）")

    # ── chunks（目标已有 id 去重；embedding 视向量列可用性）──
    chunk_rows = await src.fetch(
        "SELECT id, doc_id, chunk_index, text, embedding, tokens, model, created_at, updated_at FROM mc_kb_chunk")
    existing = {r["id"] for r in await dst.fetch("SELECT id FROM mc_wiki_chunk")}
    for r in chunk_rows:
        if r["id"] in existing:
            continue
        if vec_ready:
            emb = None
            if r["embedding"] and len(r["embedding"]) == WIKI_EMBEDDING_DIM:
                emb = _vec_literal(r["embedding"])
            await dst.execute(f"""
                INSERT INTO mc_wiki_chunk
                    (id, doc_id, project_id, chunk_index, text, hash, embedding, tokens, model, created_at, updated_at)
                VALUES ($1,$2,(SELECT project_id FROM mc_wiki_doc WHERE id=$2),$3,$4,md5(coalesce($4,'')),
                        $5::halfvec({WIKI_EMBEDDING_DIM}),$6,$7,$8,$9)
                ON CONFLICT (doc_id, chunk_index) DO NOTHING
            """, r["id"], r["doc_id"], r["chunk_index"], r["text"], emb,
                r["tokens"], r["model"], r["created_at"], r["updated_at"])
        else:
            await dst.execute("""
                INSERT INTO mc_wiki_chunk
                    (id, doc_id, project_id, chunk_index, text, hash, tokens, model, created_at, updated_at)
                VALUES ($1,$2,(SELECT project_id FROM mc_wiki_doc WHERE id=$2),$3,$4,md5(coalesce($4,'')),$5,$6,$7,$8)
                ON CONFLICT (doc_id, chunk_index) DO NOTHING
            """, r["id"], r["doc_id"], r["chunk_index"], r["text"],
                r["tokens"], r["model"], r["created_at"], r["updated_at"])
        n_chunks += 1
    print(f"chunks: 搬 {n_chunks} 条（目标表现有 {await dst.fetchval('SELECT count(*) FROM mc_wiki_chunk')} 行）")

    # ── 版本快照 ──
    ver_rows = await src.fetch("""
        SELECT v.id, v.doc_id, v.version, v.title, v.content, v.text, v.created_by, v.created_at
        FROM mc_kb_doc_version v
    """)
    for r in ver_rows:
        await dst.execute("""
            INSERT INTO mc_wiki_doc_version
                (id, doc_id, project_id, version, title, content, text, summary, tags, keywords,
                 function_points, ownership, created_by, created_at)
            VALUES ($1,$2,(SELECT project_id FROM mc_wiki_doc WHERE id=$2),$3,$4,$5,$6,
                    NULL,'[]'::jsonb,'[]'::jsonb,'[]'::jsonb,NULL,$7,$8)
            ON CONFLICT (id) DO NOTHING
        """, r["id"], r["doc_id"], r["version"], r["title"], r["content"], r["text"],
            r["created_by"], r["created_at"])
        n_versions += 1
    print(f"versions: 读 {len(ver_rows)} 条")

    # ── 溯源 ──
    if await src.fetchval("SELECT to_regclass('public.mc_kb_review_flag')"):
        flag_rows = await src.fetch("SELECT * FROM mc_kb_review_flag")
        for r in flag_rows:
            await dst.execute("""
                INSERT INTO mc_wiki_review_flag
                    (id, project_id, source_doc_id, source_version_id, target_type, target_id,
                     state, reason, created_at, updated_at)
                VALUES ($1,NULL,$2,$3,$4,$5,$6,$7,$8,$9)
                ON CONFLICT (id) DO NOTHING
            """, r["id"], r["source_doc_id"], r["source_version_id"], r["target_type"],
                r["target_id"], r["state"], r["reason"], r["created_at"], r["updated_at"])
        n_flags = len(flag_rows)
    print(f"review_flags: 读 {n_flags} 条")

    await src.close()
    await dst.close()
    print(f"== 完成：docs={n_docs} chunks={n_chunks} versions={n_versions} flags={n_flags} ==")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))