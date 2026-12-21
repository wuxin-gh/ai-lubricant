"""知识库维度（kb）—— 平台级知识库服务包。

与 ``testing_platform`` 平级，共用同一 PG；表前缀 ``mc_kb_*``，不绑测试项目。

* :mod:`.models`  —— 四张表（DDL 双轨 + Tortoise Model）
* :mod:`.service` —— 摄入（解析/分块/embedding）+ 混合检索
* :mod:`.methods` —— 能力面方法（``kb.*``，自动投影到 HTTP + MCP）

``methods`` 由 ``testing_platform.surface`` 在 import 期聚合（见
``testing_platform/surface/__init__.py``），本包顶层不主动 import 它，避免循环。
"""
from __future__ import annotations

from . import models

__all__ = ["models"]
