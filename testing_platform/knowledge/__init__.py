"""Knowledge ingestion layer (``09-knowledge-system.md`` §4.7 "tool as extractor").

Architecture: a third-party extractor (Graphify) is a *stateless producer*;
we own mapping + idempotent storage + unified queries. Each extractor gets one
adapter (``run() -> parse() -> upsert()``); downstream consumers only ever
read our tables (``mc_knowledge_*``), never call the tools.

Public surface::

    from testing_platform.knowledge import GraphifyAdapter, GraphifyRunner
    result = await GraphifyAdapter().run(project_path)
    stats   = await adapter.upsert(project_id, result.nodes, result.edges)
"""
from __future__ import annotations

from .adapter import (
    ExtractionResult,
    GraphifyAdapter,
    MappedEdge,
    MappedNode,
    NodeIdentity,
    ParsedGraph,
    UpsertStats,
)
from .graphify_runner import GraphifyNotInstalled, GraphifyRunner
from .models import (
    DDL,
    KnowledgeAnchor,
    KnowledgeEdge,
    KnowledgeItem,
    TestProfile,
    create_tables_via_pg,
)
from .service import list_anchors, list_items

__all__ = [
    "DDL",
    "ExtractionResult",
    "GraphifyAdapter",
    "GraphifyNotInstalled",
    "GraphifyRunner",
    "KnowledgeAnchor",
    "KnowledgeEdge",
    "KnowledgeItem",
    "MappedEdge",
    "MappedNode",
    "NodeIdentity",
    "ParsedGraph",
    "TestProfile",
    "UpsertStats",
    "create_tables_via_pg",
    "list_anchors",
    "list_items",
]
