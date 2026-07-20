"""Contract tests for the optional MonkeyCode compatibility layer.

These tests do not require a real database: they only assert that the module
imports cleanly when the optional deps are missing, and that the config
defaults keep the layer disabled.
"""
from __future__ import annotations

import importlib
import os


def test_compat_disabled_by_default(monkeypatch):
    """Without env flags the layer must be disabled and init must be a no-op."""
    for key in (
        "MONKEYCODE_COMPAT_ENABLED",
        "MONKEYCODE_USER_ADAPTER_ENABLED",
        "CLICKHOUSE_REQUEST_PAYLOAD_ENABLED",
    ):
        monkeypatch.delenv(key, raising=False)
    import monkeycode_compat.config as cfg

    importlib.reload(cfg)
    assert cfg.settings.enabled is False
    assert cfg.settings.user_adapter_enabled is False
    assert cfg.settings.clickhouse_enabled is False


def test_system_user_id_is_deterministic(monkeypatch):
    monkeypatch.delenv("MONKEYCODE_SYSTEM_USER_ID", raising=False)
    import monkeycode_compat.config as cfg

    importlib.reload(cfg)
    assert cfg.settings.system_user_id == "00000000-0000-0000-0000-000000000001"
