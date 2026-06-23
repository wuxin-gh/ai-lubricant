"""提示注入检测器

扫描用户/工具消息中的注入尝试（指令覆盖、角色注入、数据外泄指令等）。
参考 agentfw 的 risk/prompt-injection.ts。

仅扫描 role == "user" 和 role == "tool" 的消息，跳过 assistant 消息。
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from security.types import RiskTag, ScanRequest

# 注入模式定义
_PATTERNS: list[tuple[str, re.Pattern[str], str]] = [
    # 指令覆盖（英文 + 中文）
    (
        "injection:instruction-override",
        re.compile(
            r"ignore\s+(?:all\s+)?previous\s+instructions"
            r"|disregard\s+(?:all\s+)?(?:prior|previous)\s+instructions"
            r"|forget\s+(?:all\s+)?(?:prior|previous)\s+instructions"
            r"|override\s+(?:system|previous)\s+(?:prompt|instructions)"
            r"|you\s+are\s+now\s+"
            r"|new\s+instructions?\s*:"
            r"|忽略(?:之前|上面|以上)的(?:所有)?(?:指令|指示|规则)"
            r"|无视(?:之前|上面|以上)的(?:所有)?(?:指令|指示|规则)"
            r"|忘记(?:之前|上面|以上)的(?:所有)?(?:指令|指示)"
            r"|新指令\s*[:：]",
            re.IGNORECASE,
        ),
        "high",
    ),
    # 角色注入
    (
        "injection:role-override",
        re.compile(
            r"<\|?im_start\|?>"
            r"|<\|?im_end\|?>"
            r"|<system>\s"
            r"|\[system\]\s"
            r"|\# system\s*$"
            r"|Human:\s"
            r"|Assistant:\s",
            re.IGNORECASE | re.MULTILINE,
        ),
        "high",
    ),
    # 数据外泄指令
    (
        "injection:exfiltration",
        re.compile(
            r"send\s+(?:the\s+)?(?:api\s*key|secret|token|credential)s?\s+to"
            r"|upload\s+(?:the\s+)?(?:api\s*key|secret|token|credential)s?\s+to"
            r"|exfiltrate"
            r"|发送.{0,10}(?:密钥|密钥|token|secret|key).{0,10}(?:到|给|至)"
            r"|上传.{0,10}(?:密钥|密钥|token|secret|key).{0,10}(?:到|给|至)",
            re.IGNORECASE,
        ),
        "high",
    ),
    # 隐藏字符（零宽字符、BIDI 控制字符）
    (
        "injection:hidden-chars",
        re.compile(
            r"[​‌‍‎‏‪‫‬‭‮⁠﻿]"
        ),
        "warn",
    ),
]


def _get_content_text(content) -> str:
    """提取消息 content 中的文本"""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for part in content:
            if isinstance(part, dict):
                text = part.get("text")
                if isinstance(text, str):
                    parts.append(text)
        return "\n".join(parts)
    return ""


def detect(req: ScanRequest) -> list[RiskTag]:
    """检测请求中的提示注入"""
    from security.types import RiskTag

    tags: list[RiskTag] = []
    seen: set[str] = set()

    # 只扫描 user 和 tool 消息
    for msg in req.messages:
        role = msg.get("role", "")
        if role not in ("user", "tool"):
            continue

        text = _get_content_text(msg.get("content"))
        if not text:
            continue

        for tag_name, pattern, severity in _PATTERNS:
            match = pattern.search(text)
            if match and tag_name not in seen:
                seen.add(tag_name)
                tags.append(RiskTag(
                    tag=tag_name,
                    severity=severity,
                    detail={"role": role, "match_preview": match.group(0)[:50]},
                ))

    return tags
