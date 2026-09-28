r"""技能（Skill）斜杠命令支持 —— 运行时聚合、标记解析与会话激活。

设计口径（不建表、不碰权限、纯提示词层）：
1. 目录聚合：SOP 目录（内置 + 绑定 + 私有蒸馏）+ 生效 MCP 服务。
   内置原子工具（code_run/web/file_* 等 9 个）显式不进列表。
2. 标记解析：行内任意位置匹配 `/(?P<tok>[\w\-·一-鿿]+)`，
   token 必须精确命中已知技能键，代码围栏内与 URL/路径不误伤。
3. 激活推导：从 ClickHouse 会话历史 user 消息中扫标记并去重，
   并入 GenericAgent._ensure_resources() 的 scene_services 内联通道。
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

logger = logging.getLogger(__name__)

SkillKind = Literal["sop", "mcp", "pkg"]

_MAX_SKILL_PROMOTIONS = 5
_MAX_SCENE_SOP_CHARS = 6000

# 候选标记正则：要求斜杠前非单词/路径字符；匹配中英文、连字符、点。
_CANDIDATE_RE = re.compile(
    r"(?<![\w/:.\\-])/(?P<tok>[\w\-\.·一-鿿]+)",
    re.UNICODE,
)
_CODE_FENCE_RE = re.compile(r"```.*?(?:```|\Z)", re.DOTALL)
_TRAILING_PUNCT = ".,;:!?~…，。；：！？\t\r\n"


@dataclass(frozen=True)
class SkillItem:
    kind: SkillKind
    name: str              # trigger token without leading slash, e.g. "browser", "site-service"
    display_name: str = "" # human-readable title for UI / prompt (empty → fall back to name)
    description: str = ""  # one-liner summary
    sop_id: str = ""       # catalog uuid or "private:<filename>"
    service: str = ""      # MCP service name
    enabled: bool = True


@dataclass
class SkillCatalog:
    items: list[SkillItem] = field(default_factory=list)
    by_name: dict[str, SkillItem] = field(default_factory=dict)


def _norm(key: str) -> str:
    """Normalize a trigger token for collision-free lookup: lowercase, _ to -."""
    return str(key or "").strip().lower().replace("_", "-")


def _slug_trigger(ref_or_name: str) -> str:
    """Derive a concise trigger slug from a filename or title.

    Examples:
        "browser_sop.md" -> "browser"
        "builtin/site_service_sop.md" -> "site-service"
        "private/notes.md" -> "notes"
        "cdp-bridge" -> "cdp-bridge"
    """
    raw = Path(str(ref_or_name or "").strip()).name
    if raw.lower().endswith(".md"):
        raw = raw[:-3]
    stem = _norm(raw)
    if stem.endswith("-sop") and len(stem) > 4:
        stem = stem[:-4]
    # Keep only safe identifier chars
    cleaned = re.sub(r"[^\w\-\.·一-鿿]+", "-", stem).strip("-.")
    return cleaned


async def build_catalog(
    agent_id: int | None = None,
    *,
    mcp_user_id: int | None = None,
) -> SkillCatalog:
    """Aggregate available skills for one Agent at runtime.

    Conflict resolution: sop > mcp > pkg; first-seen wins within the same kind.
    Built-in atomic tools (code_run, web, etc.) are explicitly excluded.
    """
    items: list[SkillItem] = []

    # 1. SOP catalog (builtin + bound + private distilled)
    try:
        from agent.sop_service import list_for_agent, list_catalog

        data = (
            await list_for_agent(agent_id)
            if agent_id
            else {"available": await list_catalog(include_disabled=False)}
        )
    except Exception as exc:  # noqa: BLE001
        logger.debug("[skill] list SOPs failed agent=%s: %s", agent_id, exc)
        data = {"available": []}

    for row in data.get("available", []):
        if not row.get("enabled", True) or not row.get("exists", True):
            continue
        ref = row.get("filename") or row.get("name") or ""
        trigger = _slug_trigger(ref)
        if not trigger or trigger in ("readme", "index"):
            continue
        items.append(SkillItem(
            kind="sop",
            name=trigger,
            display_name=str(row.get("name") or trigger),
            description=str(row.get("description") or ""),
            sop_id=str(row.get("id") or ""),
        ))

    # 2. Effective MCP services (only granted + ready)
    if mcp_user_id:
        try:
            from agent.mcp_client import resolve_effective_services

            services = await resolve_effective_services(int(mcp_user_id))
        except Exception as exc:  # noqa: BLE001
            logger.debug("[skill] resolve MCP services failed user=%s: %s", mcp_user_id, exc)
            services = []
        for svc in services:
            name = str(svc.get("name") or "").strip()
            if not name:
                continue
            trigger = _slug_trigger(name)
            if not trigger:
                continue
            items.append(SkillItem(
                kind="mcp",
                name=trigger,
                display_name=name,
                description=str(svc.get("description") or ""),
                service=name,
            ))

    # 3. Deduplicate (first-seen wins: SOP before MCP)
    by_name: dict[str, SkillItem] = {}
    out: list[SkillItem] = []
    for it in items:
        key = _norm(it.name)
        if key in by_name:
            continue
        by_name[key] = it
        out.append(it)

    return SkillCatalog(items=out, by_name=by_name)


def parse_skill_tokens(text: str, catalog: SkillCatalog) -> list[str]:
    """Extract matched skill trigger keys from text (inline anywhere).

    Rules:
    - Strips code fences (```...```) before scanning.
    - Excludes URLs (https://x/web), relative paths (./foo, ../x), absolute paths (/etc/hosts).
    - Excludes pure digits (/123) and tokens with trailing slashes (/dir/).
    - Accepts case-insensitive matching; accepts "-sop" suffix fallback.
    - Returns ordered, deduplicated normalized trigger keys.
    """
    if not text or not catalog.by_name:
        return []

    scrubbed = _CODE_FENCE_RE.sub(" ", text)
    matched: list[str] = []
    seen: set[str] = set()

    for m in _CANDIDATE_RE.finditer(scrubbed):
        tok = m.group("tok").rstrip(_TRAILING_PUNCT)
        if not tok or tok.isdigit():
            continue
        # Avoid path segments like "/etc/hosts"
        after_pos = m.end()
        if after_pos < len(scrubbed) and scrubbed[after_pos] == "/":
            continue

        # -/ _ 互通 + "-sop" 后缀兜底；命中后返回**目录里的存储键**
        # （by_name 的 key），保证 collect 能直接回查。
        key = _norm(tok)
        hit = None
        stored_key = ""
        for cand in (key, key.replace("-", "_")):
            if cand in catalog.by_name:
                hit = catalog.by_name[cand]
                stored_key = cand
                break
        if not hit and key.endswith("-sop"):
            for cand in (key[:-4], key[:-4].replace("-", "_")):
                if cand in catalog.by_name:
                    hit = catalog.by_name[cand]
                    stored_key = cand
                    break

        if hit and hit.enabled and stored_key not in seen:
            seen.add(stored_key)
            matched.append(stored_key)

    return matched


async def collect_activated_skills(
    conv_id: str,
    agent_id: int | None,
    *,
    mcp_user_id: int | None = None,
    history: list[dict[str, Any]] | None = None,
    current_text: str | None = None,
    max_skills: int = _MAX_SKILL_PROMOTIONS,
    catalog: SkillCatalog | None = None,
) -> list[SkillItem]:
    """Scan conversation user messages to derive the activated skill set for this turn.

    Scans the full user-message history in chronological order. Returns up to
    `max_skills` SkillItem instances, deduplicated preserving order of first appearance.
    """
    catalog = catalog or await build_catalog(agent_id, mcp_user_id=mcp_user_id)
    if not catalog.by_name:
        return []

    texts: list[str] = []
    if history is None:
        try:
            from agent import conversation_store

            history = await conversation_store.get_messages(conv_id)
        except Exception as exc:  # noqa: BLE001
            logger.debug("[skill] get_messages failed conv=%s: %s", conv_id, exc)
            history = []

    for msg in history:
        if (msg.get("role") or "") != "user":
            continue
        content = msg.get("content")
        if isinstance(content, str) and content:
            texts.append(content)

    if current_text:
        texts.append(current_text)

    seen: set[str] = set()
    activated: list[SkillItem] = []
    for text in texts:
        for key in parse_skill_tokens(text, catalog):
            if key in seen:
                continue
            seen.add(key)
            item = catalog.by_name.get(key)
            if item:
                activated.append(item)
                if len(activated) >= max_skills:
                    return activated

    return activated


async def apply_skill_activations(
    agent: Any,
    *,
    conv_id: str,
    agent_id: int | None,
    mcp_user_id: int | None = None,
    history: list[dict[str, Any]] | None = None,
    current_text: str | None = None,
    max_skills: int = _MAX_SKILL_PROMOTIONS,
) -> list[SkillItem]:
    """Compute and apply skill activations to a GenericAgent before _ensure_resources.

    Sets `_skill_services` and `_skill_sops` on the agent instance so that
    _ensure_resources inlines the corresponding full bodies into the prompt.
    """
    activated = await collect_activated_skills(
        conv_id,
        agent_id,
        mcp_user_id=mcp_user_id,
        history=history,
        current_text=current_text,
        max_skills=max_skills,
    )
    agent._skill_services = tuple(
        s.service for s in activated if s.kind == "mcp" and s.service
    )
    agent._skill_sops = tuple(
        (s.sop_id, s.display_name or s.name)
        for s in activated
        if s.kind == "sop" and s.sop_id
    )
    if activated:
        logger.info(
            "[skill] activated conv=%s agent=%s: %s",
            conv_id,
            agent_id,
            [s.name for s in activated],
        )
    return activated
