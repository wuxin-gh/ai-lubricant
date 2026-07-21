"""Team users / groups / audit domain service (pure CRUD).

Backs the MonkeyCode team-admin surface (``/api/v1/teams/*``) for platform
users, team groups and the audit log. Everything here is storage only — it
never touches the model request pipeline or any VM/orchestration runtime.

All read views return plain Python dict/list; the frontend endpoint map wraps
them in the Go ``web.Resp`` ``{code, message, data}`` envelope, so this layer
never adds an envelope itself. Timestamps are emitted as unix seconds (int).
"""
from __future__ import annotations

import secrets
import string
import uuid
from typing import Any

from .crypto import hash_password, verify_password
from .models import (
    Team,
    TeamGroup,
    TeamGroupMember,
    TeamMember,
    User,
)
from .models_team_admin import Audit
from .validation import normalize_email

# Password rules for generated + user-chosen passwords.
_GENERATED_PASSWORD_LEN = 12
_MIN_CHANGE_PASSWORD_LEN = 8
_MAX_CHANGE_PASSWORD_LEN = 32
_PASSWORD_ALPHABET = string.ascii_letters + string.digits


# ── serialization helpers ────────────────────────────────────────────────────


def _unix(dt: Any) -> int | None:
    """Convert a datetime to unix seconds (int), or None when absent."""
    if dt is None:
        return None
    return int(dt.timestamp())


def _domain_user(user: User) -> dict:
    """DomainUser shape shared across the team surface."""
    return {
        "id": str(user.id),
        "name": user.name,
        "email": user.email,
        "avatar_url": user.avatar_url,
        "role": user.role,
        "status": user.status,
        "has_password": bool(user.password),
        "is_blocked": bool(user.is_blocked),
        "team": None,
        "identities": [],
    }


def _generate_password() -> str:
    """Generate a 12-char random password (letters + digits)."""
    return "".join(secrets.choice(_PASSWORD_ALPHABET) for _ in range(_GENERATED_PASSWORD_LEN))


def _maybe_uuid(value: Any) -> uuid.UUID | None:
    if not value:
        return None
    try:
        return uuid.UUID(str(value))
    except (ValueError, TypeError):
        return None


class TeamUsersService:
    """Team-scoped users / groups / audit CRUD."""

    # ── users ────────────────────────────────────────────────────────────────

    async def list_users(self, team_id: str, *, role: str | None = None) -> dict:
        """Members of a team (optionally filtered by member role)."""
        query = TeamMember.filter(team_id=uuid.UUID(team_id))
        if role:
            query = query.filter(role=role)
        members = await query.order_by("created_at")

        user_ids = [m.user_id for m in members]
        users_by_id: dict[str, User] = {}
        if user_ids:
            rows = await User.filter(id__in=user_ids, is_deleted=False)
            users_by_id = {str(r.id): r for r in rows}

        team = await Team.get_or_none(id=uuid.UUID(team_id))
        member_limit = int(team.member_limit) if team else 0

        result_members = []
        for m in members:
            user = users_by_id.get(str(m.user_id))
            if user is None:
                continue
            result_members.append(
                {
                    "created_at": _unix(m.created_at),
                    "last_active_at": _unix(m.last_active_at),
                    "role": m.role,
                    "user": _domain_user(user),
                }
            )
        return {"member_limit": member_limit, "members": result_members}

    async def status(self, user: User, team_id: str) -> dict:
        """Current user + their team summary."""
        team = await Team.get_or_none(id=uuid.UUID(team_id))
        team_view = {"id": str(team.id), "name": team.name} if team else None
        return {"team": team_view, "user": _domain_user(user)}

    async def create_users_with_password(
        self, team_id: str, emails: list[str], group_id: str | None = None
    ) -> dict:
        """Create users with generated passwords and enroll them into the team.

        Existing (non-deleted) users are reused rather than recreated; a fresh
        password is only generated for newly created rows. Members are added to
        the team (idempotently) and, when ``group_id`` is given, to that group.
        """
        team_uuid = uuid.UUID(team_id)
        group_uuid = _maybe_uuid(group_id)

        created_or_reused: list[User] = []
        passwords: list[dict] = []
        for raw_email in emails:
            email = normalize_email(raw_email)
            if not email:
                continue
            existing = await User.filter(email=email, is_deleted=False).first()
            if existing is not None:
                user = existing
            else:
                plain = _generate_password()
                user = await User.create(
                    id=uuid.uuid4(),
                    name=email.split("@", 1)[0] or email,
                    email=email,
                    password=hash_password(plain),
                    role="user",
                    status="active",
                )
                passwords.append({"email": email, "password": plain})

            await TeamMember.get_or_create(
                team_id=team_uuid,
                user_id=user.id,
                defaults={"role": "user"},
            )
            if group_uuid is not None:
                await TeamGroupMember.get_or_create(
                    group_id=group_uuid,
                    user_id=user.id,
                )
            created_or_reused.append(user)

        team = await Team.get_or_none(id=team_uuid)
        team_view = {"id": str(team.id), "name": team.name} if team else None
        users = [{"team": team_view, "user": _domain_user(u)} for u in created_or_reused]
        return {"users": users, "passwords": passwords}

    async def _first_admin_id(self) -> str | None:
        """The oldest (by creation) active admin — the one that must never be
        demoted or deleted, so the console can't lock itself out. Returns the
        user id string, or None when there are no admins yet."""
        first = (
            await User.filter(role="admin", is_deleted=False)
            .order_by("created_at")
            .first()
        )
        return str(first.id) if first is not None else None

    async def list_all_users(self, team_id: str) -> dict:
        """Every platform user as one flat list, each annotated with whether it
        is an admin and whether it is the protected first admin.

        This backs the unified "用户与权限" page: a single user table with an
        ``管理员`` toggle per row (no separate admin/member lists, no groups).
        Members are joined to their team-membership timestamps when present.
        """
        team_uuid = uuid.UUID(team_id)
        members = await TeamMember.filter(team_id=team_uuid)
        member_by_uid = {str(m.user_id): m for m in members}

        rows = await User.filter(is_deleted=False).order_by("created_at")
        first_admin_id = await self._first_admin_id()

        team = await Team.get_or_none(id=team_uuid)
        member_limit = int(team.member_limit) if team else 0

        users = []
        for u in rows:
            m = member_by_uid.get(str(u.id))
            users.append(
                {
                    "created_at": _unix(m.created_at) if m else _unix(u.created_at),
                    "last_active_at": _unix(m.last_active_at) if m else None,
                    "is_admin": u.role == "admin",
                    "is_first_admin": str(u.id) == first_admin_id,
                    "user": _domain_user(u),
                }
            )
        return {"member_limit": member_limit, "users": users}

    async def set_admin(self, team_id: str, user_id: str, is_admin: bool) -> dict:
        """Flip a user's platform role between ``admin`` and ``user``.

        Guard: the first admin can never be demoted, so the management console
        always retains at least one administrator (can't lock itself out).
        Raises ValueError('user_not_found' | 'protected_first_admin').
        """
        uid = _maybe_uuid(user_id)
        user = await User.get_or_none(id=uid) if uid is not None else None
        if user is None or user.is_deleted:
            raise ValueError("user_not_found")
        if not is_admin and str(user.id) == await self._first_admin_id():
            raise ValueError("protected_first_admin")
        user.role = "admin" if is_admin else "user"
        await user.save(update_fields=["role", "updated_at"])
        # Keep team-membership role loosely aligned so team-scoped views agree.
        await TeamMember.filter(team_id=uuid.UUID(team_id), user_id=user.id).update(
            role="admin" if is_admin else "user"
        )
        return {"is_admin": user.role == "admin"}

    async def create_user(
        self, team_id: str, email: str, name: str | None, is_admin: bool
    ) -> dict:
        """Create one platform user (admin or normal) with a generated password.

        Reuses an existing non-deleted user with the same email rather than
        failing. Returns the domain user plus the one-time generated password
        (only present for freshly created rows).
        """
        team_uuid = uuid.UUID(team_id)
        email = normalize_email(email)
        if not email:
            raise ValueError("invalid_email")
        role = "admin" if is_admin else "user"

        existing = await User.filter(email=email, is_deleted=False).first()
        password: str | None = None
        if existing is not None:
            user = existing
            if user.role != role:
                user.role = role
                await user.save(update_fields=["role", "updated_at"])
        else:
            plain = _generate_password()
            user = await User.create(
                id=uuid.uuid4(),
                name=(name or email.split("@", 1)[0]).strip() or email,
                email=email,
                password=hash_password(plain),
                role=role,
                status="active",
            )
            password = plain

        await TeamMember.get_or_create(
            team_id=team_uuid,
            user_id=user.id,
            defaults={"role": role},
        )
        team = await Team.get_or_none(id=team_uuid)
        team_view = {"id": str(team.id), "name": team.name} if team else None
        return {
            "user": {"team": team_view, "user": _domain_user(user)},
            "password": password,
        }

    async def update_user(
        self, user_id: str, *, name: str | None = None, is_blocked: bool | None = None
    ) -> dict:
        """Edit basic user fields (display name, blocked flag)."""
        uid = _maybe_uuid(user_id)
        user = await User.get_or_none(id=uid) if uid is not None else None
        if user is None or user.is_deleted:
            raise ValueError("user_not_found")
        fields: list[str] = []
        if name is not None and name.strip():
            user.name = name.strip()
            fields.append("name")
        if is_blocked is not None:
            user.is_blocked = bool(is_blocked)
            fields.append("is_blocked")
        if fields:
            fields.append("updated_at")
            await user.save(update_fields=fields)
        return {"user": _domain_user(user)}

    async def delete_user(self, user_id: str) -> dict:
        """Soft-delete a platform user (team relationships are left intact).

        Guard: the first admin can never be deleted (lock-out protection).
        """
        uid = _maybe_uuid(user_id)
        if uid is not None:
            if str(uid) == await self._first_admin_id():
                raise ValueError("protected_first_admin")
            await User.filter(id=uid).update(is_deleted=True)
        return {}

    async def change_password(
        self, user: User, current_password: str | None, new_password: str
    ) -> dict:
        """Change the current user's password after verifying the old one."""
        if not new_password or not (
            _MIN_CHANGE_PASSWORD_LEN <= len(new_password) <= _MAX_CHANGE_PASSWORD_LEN
        ):
            raise ValueError("weak_password")
        # Verify current password when the user already has one set.
        if user.password:
            if not current_password or not verify_password(current_password, user.password):
                raise ValueError("invalid_current_password")
        user.password = hash_password(new_password)
        await user.save(update_fields=["password", "updated_at"])
        return {}

    async def reset_password(self, user_id: str) -> dict:
        """Admin reset: assign a new generated password to the target user."""
        uid = _maybe_uuid(user_id)
        user = await User.get_or_none(id=uid) if uid is not None else None
        if user is None or user.is_deleted:
            raise ValueError("user_not_found")
        plain = _generate_password()
        user.password = hash_password(plain)
        await user.save(update_fields=["password", "updated_at"])
        return {"email": user.email, "password": plain}

    # ── groups ────────────────────────────────────────────────────────────────

    async def _group_users(self, group_id: uuid.UUID) -> list[dict]:
        links = await TeamGroupMember.filter(group_id=group_id)
        user_ids = [link.user_id for link in links]
        if not user_ids:
            return []
        rows = await User.filter(id__in=user_ids, is_deleted=False).order_by("created_at")
        return [_domain_user(r) for r in rows]

    async def _domain_group(self, group: TeamGroup) -> dict:
        return {
            "id": str(group.id),
            "name": group.name,
            "created_at": _unix(group.created_at),
            "updated_at": _unix(group.updated_at),
            "users": await self._group_users(group.id),
        }

    async def list_groups(self, team_id: str) -> dict:
        groups = await TeamGroup.filter(
            team_id=uuid.UUID(team_id), is_deleted=False
        ).order_by("created_at")
        return {"groups": [await self._domain_group(g) for g in groups]}

    async def create_group(self, team_id: str, name: str) -> dict:
        name = (name or "").strip()
        if not name:
            raise ValueError("name_required")
        group = await TeamGroup.create(
            id=uuid.uuid4(),
            team_id=uuid.UUID(team_id),
            name=name,
        )
        return await self._domain_group(group)

    async def _owned_group(self, team_id: str, group_id: str) -> TeamGroup | None:
        gid = _maybe_uuid(group_id)
        if gid is None:
            return None
        group = await TeamGroup.get_or_none(
            id=gid, team_id=uuid.UUID(team_id), is_deleted=False
        )
        return group

    async def rename_group(self, team_id: str, group_id: str, name: str) -> dict:
        name = (name or "").strip()
        if not name:
            raise ValueError("name_required")
        group = await self._owned_group(team_id, group_id)
        if group is None:
            raise ValueError("group_not_found")
        group.name = name
        await group.save(update_fields=["name", "updated_at"])
        return await self._domain_group(group)

    async def delete_group(self, team_id: str, group_id: str) -> dict:
        group = await self._owned_group(team_id, group_id)
        if group is not None:
            group.is_deleted = True
            await group.save(update_fields=["is_deleted", "updated_at"])
        return {}

    async def set_group_users(self, team_id: str, group_id: str, user_ids: list[str]) -> dict:
        """Overwrite the group's membership with ``user_ids`` (delete + rebuild)."""
        group = await self._owned_group(team_id, group_id)
        if group is None:
            raise ValueError("group_not_found")
        await TeamGroupMember.filter(group_id=group.id).delete()
        seen: set[str] = set()
        for raw in user_ids or []:
            uid = _maybe_uuid(raw)
            if uid is None or str(uid) in seen:
                continue
            seen.add(str(uid))
            await TeamGroupMember.get_or_create(group_id=group.id, user_id=uid)
        users = await self._group_users(group.id)
        return {"users": users}

    # ── audits ────────────────────────────────────────────────────────────────

    async def list_audits(
        self,
        team_id: str,
        *,
        cursor: str | None = None,
        limit: int = 20,
        operation: str | None = None,
        user_id: str | None = None,
    ) -> dict:
        """Cursor-paginated audit log (newest first).

        The cursor is the ``created_at`` unix-seconds boundary of the last item
        on the previous page; rows strictly older than it start the next page.
        ``has_next_page`` is decided by over-fetching one row.
        """
        try:
            limit = int(limit)
        except (TypeError, ValueError):
            limit = 20
        limit = max(1, min(limit, 100))

        query = Audit.filter(team_id=uuid.UUID(team_id))
        if operation:
            query = query.filter(operation=operation)
        target_user = _maybe_uuid(user_id)
        if target_user is not None:
            query = query.filter(user_id=target_user)
        if cursor:
            try:
                from datetime import datetime, timezone

                boundary = datetime.fromtimestamp(int(cursor), tz=timezone.utc)
                query = query.filter(created_at__lt=boundary)
            except (ValueError, TypeError, OSError):
                pass

        rows = await query.order_by("-created_at").limit(limit + 1)
        has_next = len(rows) > limit
        page_rows = rows[:limit]

        # Resolve the users referenced by this page in one query.
        uids = [r.user_id for r in page_rows if r.user_id is not None]
        users_by_id: dict[str, User] = {}
        if uids:
            users = await User.filter(id__in=uids)
            users_by_id = {str(u.id): u for u in users}

        audits = []
        for r in page_rows:
            user = users_by_id.get(str(r.user_id)) if r.user_id is not None else None
            audits.append(
                {
                    "id": str(r.id),
                    "operation": r.operation,
                    "request": r.request,
                    "response": r.response,
                    "source_ip": r.source_ip,
                    "user_agent": r.user_agent,
                    "created_at": _unix(r.created_at),
                    "user": _domain_user(user) if user is not None else None,
                }
            )

        next_cursor = None
        if has_next and page_rows:
            next_cursor = str(_unix(page_rows[-1].created_at))
        return {
            "audits": audits,
            "page": {"cursor": next_cursor, "has_next_page": has_next},
        }


team_users_service = TeamUsersService()
