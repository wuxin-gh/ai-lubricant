"""Thin dotenv persistence shim for the node control service.

Historically this read/wrote the root ``env.ini``; it now delegates to the
shared ``dotenv_loader`` so generated secrets are persisted to ``.env``.
"""
from __future__ import annotations

from dotenv_loader import ENV_FILE, update_env_vars


def update_ini_section(section: str, values: dict[str, str]) -> None:
    """Persist ``values`` to ``.env``.

    ``section`` is retained for call-site compatibility (the control service
    still passes ``"monkeycode"``) but is not used: dotenv stores flat
    ``KEY=VALUE`` pairs with no sections.
    """
    import dotenv_loader

    update_env_vars(values, path=dotenv_loader.ENV_FILE)
