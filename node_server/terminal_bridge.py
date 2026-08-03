"""Host-shell terminal sessions over a node's NodeConnect stream.

Sits on top of the node registry (Connection objects), like
:mod:`node_connect_manager` does for the forward HTTP proxy. Provides a
high-level API to open an interactive PTY shell on a node's *host* machine,
push stdin/resize into it, and iterate its output — all multiplexed over the
single long-lived NodeConnect stream by ``terminal_id``.

The node is the party that actually spawns the shell in a pseudo-terminal (see
``nodes/common/agent/terminal.go``); this module only frames the requests and
demultiplexes the replies.

Used by the admin console websocket route (``routes_nodes_terminal``).

Security note: a terminal here is equivalent to shell access on the node host.
Authorization is the caller's responsibility and is enforced at the route
layer (platform admin only).
"""
from __future__ import annotations

import uuid
from typing import AsyncIterator, Optional

from loguru import logger

from . import agentcompose_v2_pb2 as pb
from . import crypto
from .registry import Connection, Registry


class NodeTerminalSession:
    """One interactive host-shell terminal on a node.

    Lifecycle: :meth:`open` (sends ``terminal_open``) → :meth:`iter_output`
    consumed by the websocket writer while :meth:`send_input`/:meth:`resize`
    are driven by the websocket reader → :meth:`close`.
    """

    def __init__(self, conn: Connection, terminal_id: Optional[str] = None):
        self.terminal_id = terminal_id or str(uuid.uuid4())
        self._conn = conn
        # Open the receive queue BEFORE the open frame goes out so no early
        # output frame can arrive with nowhere to land.
        self._recv_queue = conn.open_terminal(self.terminal_id)
        self._closed = False

    @property
    def closed(self) -> bool:
        return self._closed

    def _frame(self) -> "pb.NodeDownstreamFrame":
        return pb.NodeDownstreamFrame(
            server_frame_id=str(uuid.uuid4()),
            created_at=crypto.rfc3339nano(crypto.utc_now()),
        )

    def open(
        self,
        *,
        shell: str = "",
        cwd: str = "",
        rows: int = 24,
        cols: int = 80,
        session_id: str = "",
    ) -> None:
        """Ask the node to spawn the shell.

        ``shell``/``cwd`` empty let the node pick its platform default and the
        node user's home directory respectively. There is no ack frame: the
        first output (or a ``terminal_exit`` carrying an error) is the answer,
        which keeps an interactive stream from paying a round-trip up front.

        ``session_id`` opts into workspace-rooted shells: the node resolves that
        session's own working tree and starts there, so the server never has to
        know (or send) a node-local absolute path. An unknown session on the node
        degrades to ``cwd``/home rather than failing.
        """
        frame = self._frame()
        spec = pb.NodeTerminalOpen(
            terminal_id=self.terminal_id, shell=shell, cwd=cwd, session_id=session_id
        )
        spec.terminal_size.rows = max(int(rows or 0), 0)
        spec.terminal_size.cols = max(int(cols or 0), 0)
        frame.terminal_open.CopyFrom(spec)
        self._send(frame)

    def send_input(self, data: bytes) -> None:
        """Write stdin bytes into the shell."""
        if not data:
            return
        frame = self._frame()
        frame.terminal_input.CopyFrom(
            pb.NodeTerminalInput(terminal_id=self.terminal_id, data=data)
        )
        self._send(frame)

    def resize(self, rows: int, cols: int) -> None:
        """Resize the shell's PTY window."""
        rows, cols = int(rows or 0), int(cols or 0)
        if rows <= 0 or cols <= 0:
            return
        frame = self._frame()
        spec = pb.NodeTerminalResize(terminal_id=self.terminal_id)
        spec.terminal_size.rows = rows
        spec.terminal_size.cols = cols
        frame.terminal_resize.CopyFrom(spec)
        self._send(frame)

    async def iter_output(self) -> AsyncIterator[bytes]:
        """Yield PTY output chunks until the shell exits or the node drops.

        Ends (returns) on ``terminal_exit``, on the connection-closed ``None``
        sentinel, or when the terminal is closed locally. No idle timeout: an
        interactive shell is legitimately silent for long stretches — liveness
        is the node connection's own concern (heartbeat + reaper).
        """
        try:
            while True:
                item = await self._recv_queue.get()
                if item is None:  # connection closed
                    return
                if isinstance(item, pb.NodeTerminalExit):
                    err = (item.error or "").strip()
                    if err:
                        logger.debug(
                            "[nodeserver] terminal {} exited with error: {}",
                            self.terminal_id,
                            err,
                        )
                    return
                data = bytes(getattr(item, "data", b"") or b"")
                if data:
                    yield data
        finally:
            self._release()

    def close(self) -> None:
        """Tell the node to kill the shell, then release local state."""
        if self._closed:
            return
        try:
            frame = self._frame()
            frame.terminal_close.CopyFrom(
                pb.NodeTerminalClose(terminal_id=self.terminal_id)
            )
            self._send(frame)
        except Exception as exc:  # noqa: BLE001 - node may already be gone
            logger.debug("[nodeserver] terminal close send failed: {}", exc)
        finally:
            self._release()

    def _send(self, frame: "pb.NodeDownstreamFrame") -> None:
        if self._closed:
            raise ConnectionError("terminal is closed")
        self._conn.send(frame)

    def _release(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self._conn.close_terminal(self.terminal_id)
        except Exception:  # noqa: BLE001
            pass


class NodeTerminalManager:
    """Open host-shell terminals on connected nodes."""

    def __init__(self, registry: Registry):
        self._registry = registry

    def open(
        self,
        node_id: str,
        *,
        shell: str = "",
        cwd: str = "",
        rows: int = 24,
        cols: int = 80,
        session_id: str = "",
    ) -> NodeTerminalSession:
        """Open a terminal on ``node_id``. Raises ConnectionError if offline.

        ``session_id`` roots the shell in that node session's workspace (the node
        resolves the path itself); empty keeps the host-home behavior.
        """
        conn = self._registry.lookup(node_id)
        if conn is None or conn.closed:
            raise ConnectionError(f"node {node_id} is not connected")
        session = NodeTerminalSession(conn)
        try:
            session.open(
                shell=shell, cwd=cwd, rows=rows, cols=cols, session_id=session_id
            )
        except Exception:
            session._release()
            raise
        return session
