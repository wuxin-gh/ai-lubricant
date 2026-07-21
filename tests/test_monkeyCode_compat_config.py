"""Contract tests for the optional MonkeyCode compatibility layer.

These tests do not require a real database: they only assert that the module
imports cleanly when the optional deps are missing, and that the config
defaults keep the layer disabled.
"""
from __future__ import annotations

import importlib
import os


def _isolate_from_real_ini(monkeypatch):
    """Point bootstrap CONFIG_FILE at a nonexistent path so the real env.ini
    (which the operator may have flipped to compat_enabled=true) never leaks
    into these default-value contract tests. Defaults then come from env/builtin."""
    import bootstrap_config
    from pathlib import Path

    monkeypatch.setattr(bootstrap_config, "CONFIG_FILE", Path("__no_such_env__.ini"))


def test_compat_disabled_by_default(monkeypatch):
    """Without env flags the layer must be disabled and init must be a no-op."""
    _isolate_from_real_ini(monkeypatch)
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
    _isolate_from_real_ini(monkeypatch)
    monkeypatch.delenv("MONKEYCODE_SYSTEM_USER_ID", raising=False)
    import monkeycode_compat.config as cfg

    importlib.reload(cfg)
    assert cfg.settings.system_user_id == "00000000-0000-0000-0000-000000000001"
