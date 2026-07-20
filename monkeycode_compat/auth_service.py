"""C-side user authentication service.

Password login + session issuance/revocation for the multi-user platform
surface. Fully independent from the admin-token auth used by ``/admin/*``.

The service is intentionally thin: it validates credentials against the
``mc_users`` table (bcrypt) and delegates session storage to the Redis-backed
``session_store``. It never touches the model request pipeline.
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass

from loguru import logger

from .crypto import verify_password
from .models import User, UserIdentity
from .session import SessionStore, USER_SESSION_COOKIE, session_store


@dataclass(frozen=True)
class AuthedUser:
    id: str
    name: str
    email: str | None
    role: str
    status: str


def _to_authed(user: User) -> AuthedUser:
    return AuthedUser(
        id=str(user.id),
        name=user.name,
        email=user.email,
        role=user.role,
        status=user.status,
    )


class AuthService:
    """Password login + session lifecycle for C-side users."""

    def __init__(self, store: SessionStore | None = None) -> None:
        self._store = store or session_store

    async def password_login(self, email: str, password: str) -> tuple[AuthedUser, str]:
        """Validate credentials; return (user, session_cookie) on success."""
        user = await User.filter(email=email, is_deleted=False).first()
        if user is None or not user.password:
            raise ValueError("invalid_credentials")
        if user.is_blocked or user.status != "active":
            raise ValueError("user_disabled")
        if not verify_password(password, user.password):
            raise ValueError("invalid_credentials")
        cookie = await self._store.save(
            USER_SESSION_COOKIE,
            str(user.id),
            {"uid": str(user.id), "role": user.role},
        )
        return _to_authed(user), cookie

    async def resolve_session(self, cookie: str) -> AuthedUser | None:
        """Resolve the current user from a session cookie, or None."""
        data = await self._store.get(USER_SESSION_COOKIE, cookie)
        if data is None:
            return None
        try:
            user = await User.filter(id=uuid.UUID(data.uid), is_deleted=False).first()
        except (ValueError, TypeError):
            return None
        if user is None or user.is_blocked or user.status != "active":
            return None
        return _to_authed(user)

    async def logout(self, uid: str, cookie: str) -> None:
        await self._store.delete(USER_SESSION_COOKIE, uid, cookie)


auth_service = AuthService()
