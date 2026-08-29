"""外部榜单候选池存储（Agent-Leaderboard 这类外部目录的同步落地层）。

外部榜单只提供「仓库元数据」（stars / 分类 / 描述），不是可安装清单：一条记录
的 ``repo_url`` 是仓库主页，既不是 MCP endpoint，也不是 skill 包，更不是提示词
正文。因此同步一律落 ``status='draft'``（用户不可见）当候选池，由管理员挑选、
必要时补齐启动方式，再**显式点击**转 ``published``。

不变量（与产品口径一一对应）：

* 同步只写 draft，从不发布。``upsert_item`` 永不改已发布行的 ``status``。
* agent 补全只写 ``launch_spec``（草稿字段），同样不动 ``status``。
* 发布必须人工触发。发布 = 对用户可见；``installable`` 决定有没有安装入口，
  两者是独立的两个轴（仅浏览条目也能发布，只是渲染成没有安装按钮的卡片）。
* draft 永久保留：不做 TTL 清理，翻旧候选随时可发布。

风格对齐 ``resource_mirror_store``：模块级函数 + 函数内延迟 import PostgresClient。
"""
from __future__ import annotations

import json
from typing import Any

_TIME_KEYS = ("first_synced_at", "last_synced_at", "published_at", "upstream_updated_at")
_JSON_KEYS = ("topics", "use_cases", "labels", "launch_spec", "admin_overrides")

# 我们市场只有这四种安装形态。外部榜单的 board 是「主题」，与之不等价：
# 一个 skills 榜的仓库可能是插件包，一个 mcp 榜的仓库可能只是 awesome 目录。
TARGET_MODULES = frozenset({"mcp", "skill", "prompt", "plugin"})

# 运营标签。前端据此筛选与提示，不参与安装逻辑。
LABEL_DIRECTORY_LIST = "directory_list"        # awesome 目录：本身不是可装物
LABEL_NEEDS_CREDENTIALS = "needs_credentials"  # 真 server，但要先配凭据
LABEL_NEEDS_LAUNCH_SPEC = "needs_launch_spec"  # MCP 启动方式待补

# 管理员可覆盖的上游展示字段。**不含 repo_full_name / repo_url**：这两个是条目的身份
# （唯一键的一半 + 用户点开要去的真实地址），改了就等于换了个仓库，也会让下次同步
# 认不出这一行而插入重复条目。
OVERRIDABLE_TEXT_FIELDS = ("description", "language", "upstream_category")
OVERRIDABLE_LIST_FIELDS = ("topics", "use_cases")
OVERRIDABLE_FIELDS = frozenset(OVERRIDABLE_TEXT_FIELDS + OVERRIDABLE_LIST_FIELDS)


def apply_overrides(data: dict) -> dict:
    """把 ``admin_overrides`` 盖在上游原值上。

    读取侧统一走这里，于是「管理员改过的字段一直是改过的值，没改的继续跟着上游
    同步更新」。原值保留在各自列里没被破坏，清掉覆盖即可回到上游值。
    """
    overrides = data.get("admin_overrides")
    if not isinstance(overrides, dict) or not overrides:
        return data
    for key, value in overrides.items():
        if key in OVERRIDABLE_FIELDS:
            data[key] = value
    return data


def row_to_dict(row) -> dict:
    data = dict(row)
    for key in _TIME_KEYS:
        if data.get(key) is not None:
            data[key] = data[key].isoformat()
    # asyncpg 回 JSONB 为 str，前端要结构化值。
    for key in _JSON_KEYS:
        value = data.get(key)
        if isinstance(value, str):
            try:
                data[key] = json.loads(value)
            except (TypeError, ValueError):
                data[key] = {} if key in ("launch_spec", "admin_overrides") else []
    return apply_overrides(data)


async def upsert_item(item: dict) -> dict | None:
    """同步一条候选。已存在则只刷新上游元数据，**绝不触碰 status 与人工字段**。

    这样已发布的条目在下次同步时不会被打回 draft，管理员补过的 ``target_module`` /
    ``labels`` / ``launch_spec`` 也不会被上游数据覆盖。
    """
    from db import PostgresClient

    if not PostgresClient.pool:
        return None
    async with PostgresClient.pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            INSERT INTO marketplace_leaderboard_items (
                source, board, repo_full_name, repo_url, description, stars, forks,
                language, topics, upstream_category, use_cases, target_module,
                installable, labels, upstream_updated_at
            ) VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9::jsonb,$10,$11::jsonb,$12,$13,$14::jsonb,$15)
            ON CONFLICT (source, board, repo_full_name) DO UPDATE SET
                repo_url = EXCLUDED.repo_url,
                description = EXCLUDED.description,
                stars = EXCLUDED.stars,
                forks = EXCLUDED.forks,
                language = EXCLUDED.language,
                topics = EXCLUDED.topics,
                upstream_category = EXCLUDED.upstream_category,
                use_cases = EXCLUDED.use_cases,
                upstream_updated_at = EXCLUDED.upstream_updated_at,
                last_synced_at = now()
            RETURNING *
            """,
            item.get("source") or "agent-leaderboard",
            item["board"],
            item["repo_full_name"],
            item.get("repo_url") or "",
            item.get("description") or "",
            int(item.get("stars") or 0),
            int(item.get("forks") or 0),
            item.get("language") or "",
            json.dumps(item.get("topics") or []),
            item.get("upstream_category") or "",
            json.dumps(item.get("use_cases") or []),
            item.get("target_module") or "",
            bool(item.get("installable", True)),
            json.dumps(item.get("labels") or []),
            item.get("upstream_updated_at"),
        )
    return row_to_dict(row) if row else None


async def list_items(
    *,
    board: str | None = None,
    status: str | None = None,
    target_module: str | None = None,
    installable: bool | None = None,
    query: str = "",
    limit: int = 200,
    offset: int = 0,
) -> list[dict]:
    from db import PostgresClient

    if not PostgresClient.pool:
        return []
    where: list[str] = []
    args: list[Any] = []
    if board:
        args.append(board)
        where.append(f"board = ${len(args)}")
    if status:
        args.append(status)
        where.append(f"status = ${len(args)}")
    if target_module:
        args.append(target_module)
        where.append(f"target_module = ${len(args)}")
    if installable is not None:
        args.append(installable)
        where.append(f"installable = ${len(args)}")
    if query.strip():
        args.append(f"%{query.strip().lower()}%")
        where.append(f"(lower(repo_full_name) LIKE ${len(args)} OR lower(description) LIKE ${len(args)})")
    args.extend([max(1, min(1000, limit)), max(0, offset)])
    sql = (
        "SELECT * FROM marketplace_leaderboard_items"
        + (f" WHERE {' AND '.join(where)}" if where else "")
        + f" ORDER BY stars DESC, id ASC LIMIT ${len(args) - 1} OFFSET ${len(args)}"
    )
    async with PostgresClient.pool.acquire() as conn:
        rows = await conn.fetch(sql, *args)
    return [row_to_dict(r) for r in rows]


async def count_items(*, board: str | None = None, status: str | None = None) -> int:
    from db import PostgresClient

    if not PostgresClient.pool:
        return 0
    where: list[str] = []
    args: list[Any] = []
    if board:
        args.append(board)
        where.append(f"board = ${len(args)}")
    if status:
        args.append(status)
        where.append(f"status = ${len(args)}")
    sql = "SELECT count(*) FROM marketplace_leaderboard_items" + (
        f" WHERE {' AND '.join(where)}" if where else ""
    )
    async with PostgresClient.pool.acquire() as conn:
        return int(await conn.fetchval(sql, *args) or 0)


# 用户侧只允许看到 published。这里不暴露 status/installable 的原值，只投影成
# 用户卡字段，并在「仅浏览」条目上去掉安装入口——避免把候选池的草稿状态或内部
# 归类标签泄漏给前端。
_CONSUMER_FIELDS = (
    "id, board, repo_full_name, repo_url, description, stars, forks, language, "
    "topics, use_cases, target_module, installable, labels, launch_spec, "
    "upstream_updated_at, published_at"
)


async def list_published_for_consumer(
    *,
    target_module: str | None = None,
    board: str | None = None,
    installable: bool | None = None,
    query: str = "",
    limit: int = 100,
    offset: int = 0,
) -> list[dict]:
    """消费侧发现视图：只取 published。``status`` 在这里被钉死为 published,
    调用方无法绕过——草稿永远不可能从这里漏出去。"""
    from db import PostgresClient

    if not PostgresClient.pool:
        return []
    where: list[str] = ["status = 'published'"]
    args: list[Any] = []
    if target_module:
        args.append(target_module)
        where.append(f"target_module = ${len(args)}")
    if board:
        args.append(board)
        where.append(f"board = ${len(args)}")
    if installable is not None:
        args.append(installable)
        where.append(f"installable = ${len(args)}")
    if query.strip():
        args.append(f"%{query.strip().lower()}%")
        where.append(
            f"(lower(repo_full_name) LIKE ${len(args)} OR lower(description) LIKE ${len(args)})"
        )
    args.extend([max(1, min(500, limit)), max(0, offset)])
    sql = (
        f"SELECT {_CONSUMER_FIELDS} FROM marketplace_leaderboard_items"
        f" WHERE {' AND '.join(where)}"
        f" ORDER BY stars DESC, id ASC LIMIT ${len(args) - 1} OFFSET ${len(args)}"
    )
    async with PostgresClient.pool.acquire() as conn:
        rows = await conn.fetch(sql, *args)
    return [row_to_dict(r) for r in rows]


async def get_item(item_id: int) -> dict | None:
    from db import PostgresClient

    if not PostgresClient.pool:
        return None
    async with PostgresClient.pool.acquire() as conn:
        row = await conn.fetchrow("SELECT * FROM marketplace_leaderboard_items WHERE id=$1", item_id)
    return row_to_dict(row) if row else None


async def update_curation(item_id: int, patch: dict) -> dict | None:
    """管理员收口：归类 / 可安装性 / 标签 / 启动方式 / 上游展示字段覆盖。

    不含 status——发布是独立动作。

    ``launch_spec`` 与 target_module/labels 同属人工字段（同步永不覆盖）。手改启动方式
    时一并把 ``launch_spec_status`` 置 ``filled``——表示这份启动方式经人工核对，与
    agent 补全（``set_launch_spec`` 写 pending/filled/failed）走同一列但语义是「人工确认」。

    ``OVERRIDABLE_FIELDS``（description/language/upstream_category/topics/use_cases）
    写进 ``admin_overrides`` 而不是直接改原列：同步的 ON CONFLICT 会刷新原列，直接改
    原列会被下次同步静默冲掉。传空字符串/空数组 = 清除该字段的覆盖，回落上游原值。
    """
    from db import PostgresClient

    if not PostgresClient.pool:
        return None
    sets: list[str] = []
    args: list[Any] = []
    if "target_module" in patch:
        module = str(patch.get("target_module") or "").strip()
        if module and module not in TARGET_MODULES:
            raise ValueError(f"unsupported target_module: {module}")
        args.append(module)
        sets.append(f"target_module = ${len(args)}")
    if "installable" in patch:
        args.append(bool(patch.get("installable")))
        sets.append(f"installable = ${len(args)}")
    if "labels" in patch:
        labels = patch.get("labels")
        args.append(json.dumps(labels if isinstance(labels, list) else []))
        sets.append(f"labels = ${len(args)}::jsonb")
    if "launch_spec" in patch:
        spec = patch.get("launch_spec")
        if spec is not None and not isinstance(spec, dict):
            raise ValueError("launch_spec must be an object")
        kind = str((spec or {}).get("kind") or "none").strip().lower()
        if kind not in ("stdio", "remote", "none"):
            raise ValueError(f"unsupported launch_spec kind: {kind}")
        args.append(json.dumps(spec or {}))
        sets.append(f"launch_spec = ${len(args)}::jsonb")
        # 人工改过启动方式即视为已核对，徽标从 needs/failed 翻成 filled。
        args.append("filled")
        sets.append(f"launch_spec_status = ${len(args)}")
        args.append("")
        sets.append(f"launch_spec_error = ${len(args)}")

    overrides = _collect_overrides(patch)
    if overrides is not None:
        # 与已有覆盖合并（前端只传改动的字段，不该把没提到的覆盖清掉）；
        # 空值在 _collect_overrides 里已标成 None，这里用 jsonb 的 `-` 删键。
        args.append(json.dumps({k: v for k, v in overrides.items() if v is not None}))
        sets.append(f"admin_overrides = admin_overrides || ${len(args)}::jsonb")
        cleared = [k for k, v in overrides.items() if v is None]
        if cleared:
            args.append(cleared)
            sets.append(f"admin_overrides = admin_overrides - ${len(args)}::text[]")

    if not sets:
        return await get_item(item_id)
    args.append(item_id)
    async with PostgresClient.pool.acquire() as conn:
        row = await conn.fetchrow(
            f"UPDATE marketplace_leaderboard_items SET {', '.join(sets)} WHERE id=${len(args)} RETURNING *",
            *args,
        )
    return row_to_dict(row) if row else None


def _collect_overrides(patch: dict) -> dict[str, Any] | None:
    """从 patch 里挑出可覆盖字段。返回 None 表示 patch 完全没提到它们。

    值为 ``None`` 的键代表「清除覆盖，回落上游原值」——空字符串与空数组都算清除，
    否则管理员想撤销覆盖时会被卡在「必须填点什么」。
    """
    collected: dict[str, Any] = {}
    for key in OVERRIDABLE_TEXT_FIELDS:
        if key not in patch:
            continue
        text = str(patch.get(key) or "").strip()
        collected[key] = text or None
    for key in OVERRIDABLE_LIST_FIELDS:
        if key not in patch:
            continue
        raw = patch.get(key)
        if raw is not None and not isinstance(raw, list):
            raise ValueError(f"{key} must be an array")
        items = [str(v).strip() for v in (raw or []) if str(v).strip()]
        collected[key] = items or None
    return collected or None


async def set_launch_spec(
    item_id: int, *, spec: dict | None, status: str, error: str = ""
) -> dict | None:
    """写 agent 补出的 MCP 启动方式。**只动草稿字段，status 保持不变。**

    ``status`` 参数是 launch_spec 自己的状态（pending/filled/failed），与条目的
    发布状态无关——补全永远不等于发布。
    """
    from db import PostgresClient

    if not PostgresClient.pool:
        return None
    async with PostgresClient.pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            UPDATE marketplace_leaderboard_items
               SET launch_spec = $2::jsonb,
                   launch_spec_status = $3,
                   launch_spec_error = $4
             WHERE id = $1
            RETURNING *
            """,
            item_id, json.dumps(spec or {}), status, error,
        )
    return row_to_dict(row) if row else None


async def publish_items(item_ids: list[int], *, operator: str) -> dict:
    """批量发布。发布 = 「对用户可见」，与「能不能装」是两回事。

    ``installable=false`` 的条目（开发框架、研究程序、awesome 目录）照样可以发布，
    用户侧渲染成仅浏览卡片（跳 GitHub，没有安装入口）——它们有发现价值，只是四类
    里没有对应的安装形态。所以这里只要求：可安装的条目必须先归类，仅浏览的不需要。

    返回 ``{published, skipped, failed}``：skipped 是已发布的（幂等），failed 带
    原因（未归类 / 不存在）。批量里的失败不影响其余条目。
    """
    from db import PostgresClient

    if not PostgresClient.pool:
        return {"published": [], "skipped": [], "failed": []}
    published: list[int] = []
    skipped: list[int] = []
    failed: list[dict] = []
    async with PostgresClient.pool.acquire() as conn:
        for item_id in item_ids:
            row = await conn.fetchrow(
                "SELECT id, status, installable, target_module FROM marketplace_leaderboard_items WHERE id=$1",
                item_id,
            )
            if row is None:
                failed.append({"id": item_id, "error": "条目不存在"})
                continue
            if row["status"] == "published":
                skipped.append(item_id)
                continue
            if row["installable"] and not row["target_module"]:
                # 声明可装却没归类，用户侧不知道该往哪个模块装——先收口再发布。
                # 仅浏览条目不需要归类：它本来就没有安装入口。
                failed.append({"id": item_id, "error": "请先归类（mcp/skill/prompt/plugin）"})
                continue
            await conn.execute(
                """
                UPDATE marketplace_leaderboard_items
                   SET status = 'published', published_at = now(), published_by = $2
                 WHERE id = $1
                """,
                item_id, operator,
            )
            published.append(item_id)
    return {"published": published, "skipped": skipped, "failed": failed}


async def unpublish_items(item_ids: list[int]) -> list[int]:
    """撤回发布（回 draft）。用户侧立即不可见。"""
    from db import PostgresClient

    if not PostgresClient.pool or not item_ids:
        return []
    async with PostgresClient.pool.acquire() as conn:
        rows = await conn.fetch(
            """
            UPDATE marketplace_leaderboard_items
               SET status = 'draft', published_at = NULL, published_by = ''
             WHERE id = ANY($1::bigint[]) AND status = 'published'
            RETURNING id
            """,
            item_ids,
        )
    return [int(r["id"]) for r in rows]


async def list_pending_launch_spec(limit: int = 50) -> list[dict]:
    """待补启动方式的 MCP 草稿：归类为 mcp、可安装、还没补过的。"""
    from db import PostgresClient

    if not PostgresClient.pool:
        return []
    async with PostgresClient.pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT * FROM marketplace_leaderboard_items
             WHERE target_module = 'mcp' AND installable = true
               AND launch_spec_status IN ('', 'failed')
             ORDER BY stars DESC
             LIMIT $1
            """,
            max(1, min(200, limit)),
        )
    return [row_to_dict(r) for r in rows]
