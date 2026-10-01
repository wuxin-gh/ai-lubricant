"""知识域查询服务（``09-knowledge-system.md`` §4.6 统一查询）。

薄查询层：按 ``project_id`` 列知识条目 / 代码锚点，供能力面
（``knowledge.list``）与后续画像/影响分析复用。全异步，返回 Tortoise
模型行——序列化为 JSON 文档由调用方（surface :func:`_item_document`）负责。
"""
from __future__ import annotations

from typing import Any, Optional

from .models import KnowledgeAnchor, KnowledgeItem


async def list_items(
    project_id: Any,
    *,
    kind: Optional[str] = None,
    status: Optional[str] = None,
) -> list[KnowledgeItem]:
    """按项目列知识条目（可按 ``kind`` / ``status`` 收窄），按 kind/key 排序。"""
    qs = KnowledgeItem.filter(project_id=project_id)
    if kind:
        qs = qs.filter(kind=kind)
    if status:
        qs = qs.filter(status=status)
    return await qs.order_by("kind", "key")


async def list_anchors(project_id: Any) -> list[KnowledgeAnchor]:
    """按项目列代码锚点，按 kind/path/symbol 排序。"""
    return await KnowledgeAnchor.filter(project_id=project_id).order_by("kind", "path", "symbol")


__all__ = ["list_anchors", "list_items"]