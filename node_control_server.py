"""Deprecated shim — the node control service now lives in ``node_server``.

Run the control service with ``python -m node_server`` instead. This file
remains only so existing process managers that call
``python node_control_server.py`` keep working; it delegates to the
self-contained :mod:`node_server` package and shares no code with the data
service (``monkeycode_compat``).
"""
from __future__ import annotations

import node_server.__main__ as _entry

if __name__ == "__main__":
    import asyncio

    asyncio.run(_entry._serve())
