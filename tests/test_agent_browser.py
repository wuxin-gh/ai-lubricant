import os
import sys
from unittest.mock import Mock

import pytest

_proj = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _proj not in sys.path:
    sys.path.insert(0, _proj)

from agent.browser import BrowserAdapter, BrowserUnavailableError, CDPBridgeBrowser
from agent.config import AgentConfig


def test_connect_when_browser_disabled_raises_without_import(monkeypatch: pytest.MonkeyPatch) -> None:
    import_attempt = Mock(side_effect=AssertionError("import should not be attempted"))
    monkeypatch.setattr("agent.browser.importlib.import_module", import_attempt)

    adapter = BrowserAdapter(AgentConfig(browser_enabled=False))

    with pytest.raises(BrowserUnavailableError, match="(?i)browser.*disabled"):
        adapter.connect()

    import_attempt.assert_not_called()


def test_connect_when_dependency_missing_raises_clear_error(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    def fake_import(name: str):
        calls.append(name)
        raise ModuleNotFoundError("No module named 'cdp_bridge_mcp'")

    monkeypatch.setattr("agent.browser.importlib.import_module", fake_import)

    adapter = BrowserAdapter(AgentConfig(browser_enabled=True, cdp_bridge_token="token"))

    with pytest.raises(BrowserUnavailableError, match="cdp-bridge-mcp") as exc_info:
        adapter.connect()

    assert "unavailable" in str(exc_info.value).lower()
    assert calls == ["cdp_bridge_mcp"]


@pytest.mark.parametrize(
    ("method_name", "kwargs"),
    [
        ("navigate", {"url": "https://example.com"}),
        ("scan", {}),
        ("scan", {"text_only": True}),
        ("execute_js", {"script": "return 1;"}),
        ("screenshot", {}),
        ("close", {}),
    ],
)
def test_browser_operations_raise_clear_unavailable_error(
    method_name: str,
    kwargs: dict,
) -> None:
    adapter = BrowserAdapter(AgentConfig(browser_enabled=False))

    with pytest.raises(BrowserUnavailableError, match="unavailable|disabled|configured"):
        getattr(adapter, method_name)(**kwargs)


def test_cdp_bridge_browser_aliases_browser_adapter() -> None:
    assert CDPBridgeBrowser is BrowserAdapter
