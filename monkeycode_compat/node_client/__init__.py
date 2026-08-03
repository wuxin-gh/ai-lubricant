"""Remote node-control client adapters for the data service.

This package is intentionally independent of the control implementation in
``node_server``. It knows only the on-wire HTTP/Connect contracts.
"""
from .client import NodeClient, NodeServerUnavailable, get_local_node_client
from .errors import Code, RPCError
from .session_bindings import get_editor_workspace_session_node_id

__all__ = [
    "Code",
    "NodeClient",
    "NodeServerUnavailable",
    "RPCError",
    "get_editor_workspace_session_node_id",
    "get_local_node_client",
]
