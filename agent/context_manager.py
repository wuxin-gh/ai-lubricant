"""
Context Manager — history compression and trimming.

Pure code implementation (no LLM, no token counting library).
All thresholds are character-based, matching GenericAgent's approach.

GenericAgent reference: llmcore.py compress_history_tags() + trim_messages_history()
"""

from __future__ import annotations

import json
import re
import logging
from typing import Any

logger = logging.getLogger(__name__)

# Default thresholds (characters, not tokens)
DEFAULT_CONTEXT_WINDOW = 30000      # matches GenericAgent BaseSession.context_win
TRIGGER_MULTIPLIER = 3              # cap = context_window * 3
DEFAULT_KEEP_RATE = 0.6             # trim target = cap * keep_rate
MIN_MESSAGES_AFTER_TRIM = 9         # never trim below this many messages

# Compression defaults
DEFAULT_KEEP_RECENT = 10            # don't compress messages newer than this
DEFAULT_MAX_TAG_LEN = 800           # truncate tag content to this many chars

# Call counter for interval-based compression
_compress_counter = 0


def _estimate_chars(messages: list[dict[str, Any]]) -> int:
    """Estimate total character count of messages (like GenericAgent's len(json.dumps(m)))."""
    total = 0
    for m in messages:
        content = m.get("content", "")
        if isinstance(content, str):
            total += len(content)
        elif isinstance(content, list):
            for block in content:
                if isinstance(block, dict):
                    total += len(json.dumps(block, ensure_ascii=False))
                else:
                    total += len(str(block))
        # Also count tool_calls if present
        tc = m.get("tool_calls")
        if tc:
            total += len(json.dumps(tc, ensure_ascii=False))
    return total


def _truncate_tag_content(content: str, max_len: int) -> str:
    """Truncate content inside an XML-like tag, keeping head and tail."""
    if len(content) <= max_len:
        return content
    half = max_len // 2
    return content[:half] + "\n...[Truncated]...\n" + content[-half:]


def _compress_tool_calls(tool_calls: list[dict], max_len: int) -> list[dict]:
    """Truncate arguments in tool_calls."""
    compressed = []
    for tc in tool_calls:
        tc_copy = dict(tc)
        func = tc_copy.get("function", {})
        if isinstance(func, dict):
            func_copy = dict(func)
            args_str = func_copy.get("arguments", "")
            if isinstance(args_str, str) and len(args_str) > max_len:
                func_copy["arguments"] = _truncate_tag_content(args_str, max_len)
            tc_copy["function"] = func_copy
        compressed.append(tc_copy)
    return compressed


def _compress_tool_results(content: Any, max_len: int) -> Any:
    """Truncate tool result content."""
    if isinstance(content, str):
        if len(content) > max_len:
            return _truncate_tag_content(content, max_len)
        return content
    elif isinstance(content, list):
        compressed = []
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text":
                text = block.get("text", "")
                if len(text) > max_len:
                    block = {**block, "text": _truncate_tag_content(text, max_len)}
            compressed.append(block)
        return compressed
    return content


def compress_history(
    messages: list[dict[str, Any]],
    keep_recent: int = DEFAULT_KEEP_RECENT,
    max_len: int = DEFAULT_MAX_TAG_LEN,
    interval: int = 5,
    force: bool = False,
) -> list[dict[str, Any]]:
    """Compress old messages by truncating tool-related content.

    Matches GenericAgent's compress_history_tags() behavior:
    - Operates on messages older than keep_recent from the end
    - Truncates tool_calls arguments and tool_results content
    - Only fires every 'interval' calls unless force=True

    Returns the messages list (modified in-place for efficiency).
    """
    global _compress_counter
    _compress_counter += 1

    if not force and (_compress_counter % interval != 0):
        return messages

    if len(messages) <= keep_recent:
        return messages

    # Compress messages from index 0 to len-keep_recent
    cutoff = len(messages) - keep_recent
    for i in range(cutoff):
        msg = messages[i]
        role = msg.get("role", "")

        if role == "assistant":
            # Truncate tool_calls arguments
            tc = msg.get("tool_calls")
            if tc and isinstance(tc, list):
                msg["tool_calls"] = _compress_tool_calls(tc, max_len)

            # Truncate long assistant content (thinking blocks etc.)
            content = msg.get("content", "")
            if isinstance(content, str) and len(content) > max_len * 2:
                msg["content"] = _truncate_tag_content(content, max_len * 2)

        elif role == "user":
            # Truncate tool_results content
            content = msg.get("content", "")
            if isinstance(content, str) and len(content) > max_len:
                msg["content"] = _truncate_tag_content(content, max_len)
            elif isinstance(content, list):
                msg["content"] = _compress_tool_results(content, max_len)

    return messages


def _sanitize_leading_message(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """If the first message is a user message with tool_results, convert to plain text.

    This prevents orphaned tool_results after trimming (matching GenericAgent's
    _sanitize_leading_user_msg).
    """
    if not messages:
        return messages

    first = messages[0]
    if first.get("role") != "user":
        return messages

    content = first.get("content", "")
    if isinstance(content, list):
        # Convert tool_result blocks to text
        new_content = []
        for block in content:
            if isinstance(block, dict) and block.get("type") == "tool_result":
                text = block.get("content", "")
                if isinstance(text, list):
                    text = " ".join(
                        b.get("text", "") for b in text if isinstance(b, dict)
                    )
                new_content.append({"type": "text", "text": f"[tool_result] {text}"})
            else:
                new_content.append(block)
        first["content"] = new_content

    return messages


def _message_char_count(msg: dict[str, Any]) -> int:
    """Estimate character count of a single message."""
    total = 0
    content = msg.get("content", "")
    if isinstance(content, str):
        total += len(content)
    elif isinstance(content, list):
        for block in content:
            if isinstance(block, dict):
                total += len(json.dumps(block, ensure_ascii=False))
            else:
                total += len(str(block))
    tc = msg.get("tool_calls")
    if tc:
        total += len(json.dumps(tc, ensure_ascii=False))
    return total


def trim_messages(
    messages: list[dict[str, Any]],
    context_window: int = DEFAULT_CONTEXT_WINDOW,
    keep_rate: float = DEFAULT_KEEP_RATE,
    keep_recent: int = DEFAULT_KEEP_RECENT,
    max_tag_len: int = DEFAULT_MAX_TAG_LEN,
) -> list[dict[str, Any]]:
    """Trim messages when total size exceeds context window threshold.

    Matches GenericAgent's trim_messages_history() behavior:
    - cap = context_window * 3 (characters)
    - target = cap * keep_rate
    - First do aggressive compression (keep_recent=4, force=True)
    - If still over target, pop messages from front (keeping user/assistant pairs)
    - Minimum MIN_MESSAGES_AFTER_TRIM messages retained
    - After popping, sanitize new leading message
    """
    cap = context_window * TRIGGER_MULTIPLIER
    target = int(cap * keep_rate)

    current_chars = _estimate_chars(messages)
    if current_chars <= cap:
        return messages

    # Step 1: Aggressive compression
    compress_history(messages, keep_recent=4, max_len=max_tag_len, force=True)

    current_chars = _estimate_chars(messages)
    if current_chars <= target:
        return messages

    # Step 2: Pop messages from front, keeping user/assistant pairs
    while current_chars > target and len(messages) > MIN_MESSAGES_AFTER_TRIM:
        # Pop the first message
        messages.pop(0)
        current_chars = _estimate_chars(messages)

        # Ensure we pop in user/assistant pairs:
        # If the new first message is 'assistant' (not 'system'), pop it too
        while (
            messages
            and len(messages) > MIN_MESSAGES_AFTER_TRIM
            and messages[0].get("role") not in ("system", "user")
        ):
            messages.pop(0)
            current_chars = _estimate_chars(messages)

    # Step 3: Sanitize new leading message
    _sanitize_leading_message(messages)

    logger.debug(
        "Context trimmed: %d messages, ~%d chars (target %d, cap %d)",
        len(messages),
        _estimate_chars(messages),
        target,
        cap,
    )

    return messages
