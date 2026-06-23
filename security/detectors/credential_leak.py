"""凭据泄露检测器

扫描请求消息中的凭据模式（API Key、Bearer Token 等）。
参考 agentfw 的 risk/secret-leak.ts。

检测器签名: (ScanRequest) -> list[RiskTag]
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from security.types import RiskTag, ScanRequest

# 凭据模式列表
# 注意：顺序重要，更具体的模式在前
_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    # Anthropic API Key (sk-ant-...)
    ("secret:anthropic-key", re.compile(r"sk-ant-[a-zA-Z0-9_-]{20,}")),
    # OpenAI API Key (sk-... / sk-proj-...)，排除 sk-ant- 和 sk_live_
    ("secret:openai-key", re.compile(r"\bsk-(?!ant-)(?:proj-)?[a-zA-Z0-9_-]{20,}\b")),
    # Stripe Secret Key (sk_live_... / rk_live_...)
    ("secret:stripe-key", re.compile(r"\b[sr]k_live_[a-zA-Z0-9]{20,}\b")),
    # GitHub PAT (ghp_ / gho_ / ghs_ / github_pat_)
    ("secret:github-pat", re.compile(r"\b(?:ghp|gho|ghs|ghr|github_pat)_[a-zA-Z0-9_]{20,}\b")),
    # AWS Access Key ID (AKIA...)
    ("secret:aws-akid", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    # Google API Key (AIza...)
    ("secret:google-key", re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b")),
    # Slack Token (xoxb- / xoxp- / ...)
    ("secret:slack-token", re.compile(r"\bxox[baprs]-[a-zA-Z0-9-]{10,}\b")),
    # Bearer Token (Authorization header value)
    ("secret:bearer-token", re.compile(r"Bearer\s+[A-Za-z0-9._\-=]{20,}")),
    # AWS Secret Access Key (40 chars after aws_secret_access_key=)
    ("secret:aws-secret", re.compile(r"(?:aws_secret_access_key|AWS_SECRET_ACCESS_KEY)\s*[=:]\s*[A-Za-z0-9/+=]{30,}")),
]


def _collect_message_text(messages: list[dict]) -> str:
    """提取消息列表中的所有文本内容"""
    parts: list[str] = []
    for msg in messages:
        content = msg.get("content")
        if isinstance(content, str):
            parts.append(content)
        elif isinstance(content, list):
            for part in content:
                if isinstance(part, dict):
                    text = part.get("text")
                    if isinstance(text, str):
                        parts.append(text)
    return "\n".join(parts)


def detect(req: ScanRequest) -> list[RiskTag]:
    """检测请求中的凭据泄露"""
    from security.types import RiskTag

    # 合并所有文本：消息内容 + 额外文本（system prompt 等）
    text = _collect_message_text(req.messages)
    if req.extra_text:
        text = text + "\n" + req.extra_text

    if not text:
        return []

    tags: list[RiskTag] = []
    seen: set[str] = set()

    for tag_name, pattern in _PATTERNS:
        match = pattern.search(text)
        if match and tag_name not in seen:
            seen.add(tag_name)
            # 只记录前 6 字符，不泄露完整密钥
            tags.append(RiskTag(
                tag=tag_name,
                severity="high",
                detail={"prefix": match.group(0)[:6]},
            ))

    return tags
