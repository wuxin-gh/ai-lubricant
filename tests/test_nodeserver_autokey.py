"""node_server bootstrap INI persistence (atomic section updates).

The control service generates and persists a credential encryption key / internal token once,
so they survive restarts. These tests exercise the node_server-local INI
reader/writer against a temp file — they never touch the real repo env.ini.
"""
from __future__ import annotations

import pytest


@pytest.fixture
def temp_ini(tmp_path, monkeypatch):
    ini = tmp_path / "env.ini"
    ini.write_text("[monkeycode]\ncompat_enabled = true\n", encoding="utf-8")
    import node_server.bootstrap_ini as bootstrap_ini

    monkeypatch.setattr(bootstrap_ini, "_ini_path", lambda: ini)
    return ini, bootstrap_ini


def test_update_and_read_round_trip(temp_ini):
    ini, bootstrap_ini = temp_ini
    bootstrap_ini.update_ini_section("monkeycode", {"node_credential_encryption_key": "abc"})
    assert dict(bootstrap_ini.read_ini_section("monkeycode"))["node_credential_encryption_key"] == "abc"
    assert "compat_enabled" in bootstrap_ini.read_ini_section("monkeycode")  # preserved


def test_update_creates_missing_section(temp_ini):
    ini, bootstrap_ini = temp_ini
    bootstrap_ini.update_ini_section("other", {"foo": "bar"})
    assert dict(bootstrap_ini.read_ini_section("other"))["foo"] == "bar"


def test_read_returns_empty_for_missing_section(temp_ini):
    _ini, bootstrap_ini = temp_ini
    assert bootstrap_ini.read_ini_section("nope") == {}


def test_read_returns_empty_when_file_missing(tmp_path, monkeypatch):
    import node_server.bootstrap_ini as bootstrap_ini

    monkeypatch.setattr(bootstrap_ini, "_ini_path", lambda: tmp_path / "does-not-exist.ini")
    assert bootstrap_ini.read_ini_section("monkeycode") == {}
