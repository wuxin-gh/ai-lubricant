"""FastAPI dependencies for C-side user authentication.

These dependencies resolve the current platform user from the independent
Redis-backed session cookie. They are completely separate from the admin-side
``admin token`` auth used by ``/admin/*`` and never touch the model request
pipeline.
"""
from __future__ import annotations

from fastapi import Depends, HTTPException, Request

from .models import User
from .session import USER_SESSION_COOKIE, session_store


async def get_current_user_id(request: Request) -> str:
    """Resolve the current user id from the session cookie, 401 if absent."""
    cookie = request.cookies.get(USER_SESSION_COOKIE)
    data = await session_store.get(USER_SESSION_COOKIE, cookie or "")
    if data is None:
        raise HTTPException(status_code=401, detail="未登录")
    return data.uid


async def get_optional_user_id(request: Request) -> str | None:
    """Resolve the current user id if present, otherwise None (no 401)."""
    cookie = request.cookies.get(USER_SESSION_COOKIE)
    if not cookie:
        return None
    data = await session_store.get(USER_SESSION_COOKIE, cookie)
    return data.uid if data else None


async def get_current_user(user_id: str = Depends(get_current_user_id)) -> User:
    """Load the current user row, 401 if the user no longer exists/active."""
    user = await User.get_or_none(id=user_id)
    if user is None or user.is_deleted:
        raise HTTPException(status_code=401, detail="用户不存在")
    if user.is_blocked or user.status != "active":
        raise HTTPException(status_code=403, detail="账号已停用")
    return user
