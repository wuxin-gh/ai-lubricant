"""Minimal INI reader/writer for node_server bootstrap config.

Copied from bootstrap_config to break the import cycle. The node_server
package must be self-contained and cannot import from the parent.
"""
from __future__ import annotations

import configparser
from pathlib import Path


def _ini_path() -> Path:
    """Return the env.ini path (two levels up from this file)."""
    return Path(__file__).parent.parent / "env.ini"


def read_ini_section(section: str) -> dict[str, str]:
    """Read all keys from the given section; return empty dict when absent."""
    ini = _ini_path()
    if not ini.exists():
        return {}
    parser = configparser.ConfigParser()
    parser.read(ini, encoding="utf-8")
    return dict(parser.items(section)) if parser.has_section(section) else {}


def update_ini_section(section: str, values: dict[str, str]) -> None:
    """Update or create keys in the given section, preserving other keys."""
    ini = _ini_path()
    parser = configparser.ConfigParser()
    if ini.exists():
        parser.read(ini, encoding="utf-8")
    if not parser.has_section(section):
        parser.add_section(section)
    for key, value in values.items():
        parser.set(section, key, value)
    with ini.open("w", encoding="utf-8") as f:
        parser.write(f)
