"""Phase C tests: agent-compose client safety.

These tests avoid a real database and a running orchestrator. They assert the
critical safety property: when agent-compose is disabled (the default), every
orchestration call short-circuits with ``AgentComposeDisabled`` and never
attempts a network request — so the task surface degrades to storage/read only
without ever blocking the main app.
"""
from __future__ import annotations

import asyncio

import pytest


def test_agent_compose_disabled_by_default(monkeypatch):
    for key in ("AGENT_COMPOSE_ENABLED", "AGENT_COMPOSE_BASE_URL"):
        monkeypatch.delenv(key, raising=False)
    import importlib

    import monkeycode_compat.config as cfg

    importlib.reload(cfg)
    assert cfg.settings.agent_compose_enabled is False


def test_disabled_client_raises_without_network(monkeypatch):
    """A disabled client must raise before any network call is attempted."""
    for key in ("AGENT_COMPOSE_ENABLED", "AGENT_COMPOSE_BASE_URL"):
        monkeypatch.delenv(key, raising=False)
    import importlib

    import monkeycode_compat.config as cfg

    importlib.reload(cfg)
    import monkeycode_compat.agent_compose_client as acc

    importlib.reload(acc)

    client = acc.AgentComposeClient()
    assert client.enabled is False

    async def _run():
        with pytest.raises(acc.AgentComposeDisabled):
            await client.create_vm({"user_id": "u", "task_id": "t"})
        with pytest.raises(acc.AgentComposeDisabled):
            await client.stop_task("t")

    asyncio.run(_run())


def test_enabled_requires_base_url(monkeypatch):
    """Enabling the flag without a base URL must stay disabled (no half-on)."""
    monkeypatch.setenv("AGENT_COMPOSE_ENABLED", "1")
    monkeypatch.delenv("AGENT_COMPOSE_BASE_URL", raising=False)
    import importlib

    import monkeycode_compat.config as cfg

    importlib.reload(cfg)
    import monkeycode_compat.agent_compose_client as acc

    importlib.reload(acc)

    assert acc.AgentComposeClient().enabled is False
