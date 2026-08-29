"""Contract tests for the optional MonkeyCode compatibility layer.

These tests do not require a real database: they only assert that the module
imports cleanly when the optional deps are missing, and that the config
defaults keep the layer disabled.
"""
from __future__ import annotations

import importlib
import os


def _isolate_from_real_env(monkeypatch):
    """Strip any real .env-supplied variables so these default-value contract
    tests see only the builtin defaults unless the test sets a variable."""
    for key in (
        "MONKEYCODE_COMPAT_ENABLED",
        "MONKEYCODE_USER_ADAPTER_ENABLED",
        "MONKEYCODE_SYSTEM_USER_ID",
        "MONKEYCODE_SYSTEM_USER_NAME",
        "MONKEYCODE_SYSTEM_USER_EMAIL",
        "MONKEYCODE_DATABASE_URL",
    ):
        monkeypatch.delenv(key, raising=False)


def test_compat_disabled_by_default(monkeypatch):
    """Without env flags the layer must be disabled and init must be a no-op."""
    _isolate_from_real_env(monkeypatch)
    for key in (
        "MONKEYCODE_COMPAT_ENABLED",
        "MONKEYCODE_USER_ADAPTER_ENABLED",
    ):
        monkeypatch.delenv(key, raising=False)
    import monkeycode_compat.config as cfg

    importlib.reload(cfg)
    assert cfg.settings.enabled is False
    assert cfg.settings.user_adapter_enabled is False


def test_system_user_id_is_deterministic(monkeypatch):
    _isolate_from_real_env(monkeypatch)
    monkeypatch.delenv("MONKEYCODE_SYSTEM_USER_ID", raising=False)
    import monkeycode_compat.config as cfg

    importlib.reload(cfg)
    assert cfg.settings.system_user_id == "00000000-0000-0000-0000-000000000001"
