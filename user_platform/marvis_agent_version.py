"""marvis-agent 版本闸：解析与比较（平台侧唯一口径）。

为什么要闸：agent 1.1.0 起头部口径、登录动作、macOS 出票通道全变了；1.0.0 连上来
照样能收任务，但发消息会稳定 403（4100404）或 extract 直接失败。让旧版连进来「看起来
在线、实际发不出去」，比直接告诉它升级更糟。

口径：MAJOR.MINOR.PATCH（可带 v 前缀或多余段，缺段按 0 补齐比较）。
阈值可用环境变量 MARVIS_AGENT_MIN_VERSION 覆盖，默认见 DEFAULT_MIN_VERSION。
"""
from __future__ import annotations

import os
import re

# 1.1.0 = login_state + macOS cookie 导入 + node 出票通道 + 新头部口径
DEFAULT_MIN_VERSION = "1.1.0"


def min_agent_version() -> str:
    return (os.environ.get("MARVIS_AGENT_MIN_VERSION") or DEFAULT_MIN_VERSION).strip()


def version_tuple(value: str) -> tuple[int, ...]:
    """把 "v1.2.3-beta" 解析成 (1, 2, 3)；非数字段就此截断。解析不出返回 ()。"""
    out: list[int] = []
    text = str(value or "").strip().lstrip("vV")
    for seg in text.split("."):
        m = re.match(r"\d+", seg)
        if not m:
            break
        out.append(int(m.group(0)))
        if m.end() != len(seg):  # 0-beta 这类：取到数字后停止
            break
    return tuple(out)


def too_old(version: str, minimum: str | None = None) -> bool:
    """version 低于阈值（空版本一律判旧）。"""
    floor = version_tuple(minimum or min_agent_version())
    got = version_tuple(version)
    if not got:
        return True
    if not floor:
        return False
    width = max(len(got), len(floor))
    return got + (0,) * (width - len(got)) < floor + (0,) * (width - len(floor))
