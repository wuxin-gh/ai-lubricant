"""Safe browser adapter boundary for GenericAgent.

The real cdp-bridge-mcp integration is intentionally deferred until the
external dependency becomes available and configured in this environment.
"""
from __future__ import annotations

import importlib
from typing import Any

from agent.config import AgentConfig


class BrowserUnavailableError(RuntimeError):
    """Raised when browser automation is unavailable or not configured."""


class BrowserAdapter:
    """Browser adapter stub that fails safely with explicit guidance."""

    def __init__(self, config: AgentConfig | None = None) -> None:
        self.config = config or AgentConfig()
        self._client: Any | None = None

    def connect(self) -> None:
        if not self.config.browser_enabled:
            raise BrowserUnavailableError(
                "Browser automation is disabled by config (browser_enabled=False); "
                "cdp-bridge-mcp is unavailable or not configured."
            )

        try:
            importlib.import_module("cdp_bridge_mcp")
        except ModuleNotFoundError as exc:
            raise BrowserUnavailableError(
                "Browser automation is unavailable: cdp-bridge-mcp dependency "
                "is not installed or not published in the current registry, so "
                "browser support cannot be configured yet."
            ) from exc

        raise BrowserUnavailableError(
            "Browser automation is unavailable: cdp-bridge-mcp integration "
            "has not been wired in this build yet."
        )

    def navigate(self, url: str) -> dict[str, Any]:
        _ = url
        raise self._operation_error("navigate")

    def scan(self, text_only: bool = False) -> dict[str, Any]:
        _ = text_only
        raise self._operation_error("scan")

    def execute_js(self, script: str) -> dict[str, Any]:
        _ = script
        raise self._operation_error("execute_js")

    def screenshot(self) -> str:
        raise self._operation_error("screenshot")

    def close(self) -> None:
        raise self._operation_error("close")

    def _operation_error(self, operation: str) -> BrowserUnavailableError:
        prefix = "Browser automation is disabled by config" if not self.config.browser_enabled else "Browser automation is unavailable"
        return BrowserUnavailableError(
            f"{prefix}; cannot {operation} because cdp-bridge-mcp dependency/setup is unavailable or not configured."
        )


CDPBridgeBrowser = BrowserAdapter
