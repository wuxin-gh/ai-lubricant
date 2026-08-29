"""用专用 agent 补齐候选池里 MCP 条目的启动方式。

外部榜单只给「仓库主页」，而我们的 mcp 模块需要可连接的启动方式：stdio 要
``command``/``args``/``env``，remote 要 ``url``/``transport``。这一步让 agent 读仓库
的 README 与包清单，把启动方式提取出来。

三条硬约束（与产品口径一致，别在别处放松）：

1. **产出永远是草稿。** 只写 ``launch_spec``/``launch_spec_status``，从不碰
   ``status``。发布始终是管理员的显式点击。
2. **必须配置专用 agent。** 未配置 ``leaderboard_launch_agent_id`` 时直接拒绝，
   而不是随便找一个 agent 顶上——通用 agent 会把「看起来像命令的字符串」当答案，
   填错的启动方式比缺失更糟（用户装了连不上，还以为是平台的问题）。
3. **场景专用提示词。** 提取启动方式是个很窄的判断（stdio 还是 remote、命令怎么
   拼、哪些 env 必填、要不要先编译），所以这里用固定的场景约束，不吃 agent 的
   默认行为。
"""
from __future__ import annotations

import json
import re
from typing import Any

from loguru import logger

from .source_config import get_source_config_async


class LaunchAgentUnavailable(RuntimeError):
    """未配置专用 agent，或该 agent 不可用。"""


_ALLOWED_TRANSPORTS = ("sse", "streamable-http")

_SYSTEM_PROMPT = """\
你的唯一任务：判断一个 GitHub 仓库里的 MCP server 该怎么启动，并输出结构化结果。

判断范围只有两种形态：
- stdio：本地进程。需要 command（可执行文件）、args（参数数组）、env（必填环境变量名）。
- remote：远程服务。需要 url（HTTPS）、transport（sse 或 streamable-http）。

工作方法：
1. 读仓库的 README、package.json / pyproject.toml / Dockerfile 等清单文件。
2. 找官方给出的启动方式（README 的 Usage/Installation/Configuration 段落最常见，
   MCP 客户端配置示例里的 command/args 是最可靠依据）。
3. 只报告你在仓库里**实际读到**的内容。读不到就说读不到。

硬性要求：
- 不要猜。没有明确依据时 confidence 填 "low" 并在 notes 说明缺什么。
- 不要把示例里的占位符（YOUR_API_KEY、/path/to/xxx）当成真实值，它们应进 env 或
  在 notes 里点明需要用户自己填。
- 需要先编译/构建才能跑的，在 notes 里明确写出前置步骤。
- 仓库若只是 awesome 列表或文档集合（自身不是 server），kind 填 "none"。

最后一条消息只输出一个 JSON 对象，不要任何额外文字、不要代码块围栏：
{
  "kind": "stdio" | "remote" | "none",
  "command": "",
  "args": [],
  "env": [],
  "url": "",
  "transport": "",
  "confidence": "high" | "medium" | "low",
  "notes": ""
}
"""


def _build_prompt(item: dict) -> str:
    return (
        f"仓库：{item.get('repo_full_name')}\n"
        f"地址：{item.get('repo_url')}\n"
        f"上游描述：{item.get('description') or '(无)'}\n"
        f"语言：{item.get('language') or '(未标注)'}\n"
        f"topics：{', '.join(item.get('topics') or []) or '(无)'}\n\n"
        "请按系统提示词的要求，判断这个 MCP server 的启动方式并输出 JSON。"
    )


def _extract_json(outputs: list[dict[str, Any]]) -> dict | None:
    """从 agent 输出里取最后一个 JSON 对象。

    模型偶尔会在 JSON 外包一层说明或代码块围栏，所以从后往前找第一个能解析的
    候选，而不是硬要求整条消息就是 JSON。
    """
    for item in reversed(outputs or []):
        text = ""
        if isinstance(item, dict):
            text = str(item.get("content") or item.get("text") or "")
        if not text.strip():
            continue
        fenced = re.findall(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL)
        candidates = fenced + re.findall(r"(\{[\s\S]*\})", text)
        for candidate in candidates:
            try:
                parsed = json.loads(candidate)
            except (TypeError, ValueError):
                continue
            if isinstance(parsed, dict) and "kind" in parsed:
                return parsed
    return None


def normalize_spec(raw: dict) -> dict:
    """把模型输出收敛成可存的形状，非法值一律丢弃而不是硬塞。"""
    kind = str(raw.get("kind") or "").strip().lower()
    if kind not in ("stdio", "remote", "none"):
        kind = "none"
    spec: dict[str, Any] = {
        "kind": kind,
        "confidence": str(raw.get("confidence") or "low").strip().lower(),
        "notes": str(raw.get("notes") or "").strip()[:2000],
    }
    if kind == "stdio":
        spec["command"] = str(raw.get("command") or "").strip()
        args = raw.get("args")
        spec["args"] = [str(a) for a in args if str(a).strip()] if isinstance(args, list) else []
        env = raw.get("env")
        spec["env"] = [str(e).strip() for e in env if str(e).strip()] if isinstance(env, list) else []
    elif kind == "remote":
        url = str(raw.get("url") or "").strip()
        spec["url"] = url if url.startswith("https://") else ""
        transport = str(raw.get("transport") or "").strip().lower()
        spec["transport"] = transport if transport in _ALLOWED_TRANSPORTS else ""
    return spec


def _is_usable(spec: dict) -> bool:
    """够不够格算「补上了」。不够格仍存草稿，但状态标 failed 供人工接手。"""
    if spec.get("kind") == "stdio":
        return bool(spec.get("command"))
    if spec.get("kind") == "remote":
        return bool(spec.get("url") and spec.get("transport"))
    return False


async def resolve_agent_id() -> int:
    source = await get_source_config_async()
    agent_id = int(source.get("leaderboard_launch_agent_id") or 0)
    if agent_id <= 0:
        raise LaunchAgentUnavailable(
            "未配置补全启动方式的专用 agent，请先在市场管理的外部榜单配置里指定"
        )
    from db import PostgresClient

    if not PostgresClient.pool:
        raise LaunchAgentUnavailable("数据库不可用")
    row = await PostgresClient.get_agent(agent_id)
    if not row:
        raise LaunchAgentUnavailable(f"配置的 agent 不存在：{agent_id}")
    if row.get("enabled") is False:
        raise LaunchAgentUnavailable(f"配置的 agent 已禁用：{agent_id}")
    return agent_id


async def fill_launch_spec(item_id: int) -> dict:
    """跑一次补全。产出只写草稿字段，条目发布状态不变。"""
    import marketplace_leaderboard_store as store

    item = await store.get_item(item_id)
    if item is None:
        raise ValueError("条目不存在")
    if item.get("target_module") != "mcp":
        raise ValueError("只有归类为 mcp 的条目需要补启动方式")
    if not item.get("installable"):
        raise ValueError("该条目标记为仅浏览，无需补启动方式")

    agent_id = await resolve_agent_id()
    await store.set_launch_spec(item_id, spec=item.get("launch_spec") or {}, status="pending")

    from agent.agent_main import GenericAgent

    try:
        agent = GenericAgent(agent_id=agent_id)
        outputs = await agent.run_task(
            _build_prompt(item), system_prompt=_SYSTEM_PROMPT, max_turns=12
        )
    except Exception as exc:  # noqa: BLE001 — 失败要落状态，不能只抛
        logger.warning("[leaderboard] launch spec agent failed for {}: {}", item_id, exc)
        await store.set_launch_spec(item_id, spec={}, status="failed", error=str(exc)[:500])
        return {"id": item_id, "ok": False, "error": str(exc)}

    raw = _extract_json(outputs)
    if raw is None:
        await store.set_launch_spec(
            item_id, spec={}, status="failed", error="agent 未返回可解析的 JSON"
        )
        return {"id": item_id, "ok": False, "error": "agent 未返回可解析的 JSON"}

    spec = normalize_spec(raw)
    usable = _is_usable(spec)
    row = await store.set_launch_spec(
        item_id,
        spec=spec,
        status="filled" if usable else "failed",
        error="" if usable else "未能提取出可用的启动方式，请人工补充",
    )
    # 注意：这里刻意不改 status/不发布。补全只是把草稿填得更完整，
    # 是否上线仍由管理员在核对 launch_spec 后点击决定。
    return {
        "id": item_id,
        "ok": usable,
        "launch_spec": spec,
        "needs_review": True,
        "item": row,
    }
