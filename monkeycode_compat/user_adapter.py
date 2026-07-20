"""Idempotent system user bootstrap.

Creates exactly one deterministic system user used to anchor legacy/global
resources. Multiple startups must converge to the same row, never duplicate.
"""
from __future__ import annotations

import uuid

from loguru import logger

from .config import settings
from .models import SystemUser


async def ensure_system_user() -> SystemUser:
    """Idempotently upsert the deterministic system user."""
    user_id = uuid.UUID(settings.system_user_id)
    user, created = await SystemUser.get_or_create(
        id=user_id,
        defaults={
            "name": settings.system_user_name,
            "email": settings.system_user_email,
            "role": "system_admin",
            "status": "active",
        },
    )
    if created:
        logger.info("[monkeycode-compat] system user created id={}", user_id)
    return user
