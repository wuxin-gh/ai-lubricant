"""iOS 签名配置与 WDA 产物存储（Stage 3）。

签名材料（App Store Connect p8 / p12+mobileprovision）服务端托管，job 启动时
经 TLS NodeConnect 一次性下发到节点；secret_data 永不回显（GET 仅返 id/name/kind）。

WDA artifact 由用户/管理员上传，sha256 去重，全节点共享。
"""
from __future__ import annotations

from typing import Any

from server.db import PostgresClient


async def create_signing_profile(
    owner_user_id: str, name: str, kind: str, secret_data: dict[str, Any]
) -> dict:
    """Create an iOS signing profile (asc or p12).

    kind='asc': secret_data must contain {p8_key, key_id, issuer_id, team_id}
    kind='p12': secret_data must contain {p12_base64, p12_password, mobileprovision_base64}
    """
    if kind not in ("asc", "p12"):
        raise ValueError(f"Invalid signing profile kind: {kind}")
    async with PostgresClient.pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            INSERT INTO ios_signing_profiles (owner_user_id, name, kind, secret_data)
            VALUES ($1, $2, $3, $4)
            RETURNING id, owner_user_id, name, kind, created_at
            """,
            owner_user_id,
            name,
            kind,
            secret_data,
        )
        return dict(row)


async def get_signing_profile(profile_id: int, owner_user_id: str | None = None) -> dict | None:
    """Retrieve one signing profile metadata (without secret_data).

    If owner_user_id is given, enforce ownership check.
    """
    async with PostgresClient.pool.acquire() as conn:
        if owner_user_id is not None:
            row = await conn.fetchrow(
                """
                SELECT id, owner_user_id, name, kind, created_at
                FROM ios_signing_profiles
                WHERE id = $1 AND owner_user_id = $2
                """,
                profile_id,
                owner_user_id,
            )
        else:
            row = await conn.fetchrow(
                """
                SELECT id, owner_user_id, name, kind, created_at
                FROM ios_signing_profiles
                WHERE id = $1
                """,
                profile_id,
            )
        return dict(row) if row else None


async def get_signing_profile_secret(profile_id: int, owner_user_id: str) -> dict | None:
    """Retrieve the full signing profile including secret_data (job dispatch only)."""
    async with PostgresClient.pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            SELECT id, owner_user_id, name, kind, secret_data, created_at
            FROM ios_signing_profiles
            WHERE id = $1 AND owner_user_id = $2
            """,
            profile_id,
            owner_user_id,
        )
        return dict(row) if row else None


async def list_signing_profiles(owner_user_id: str) -> list[dict]:
    """List all signing profiles owned by the user (no secret_data)."""
    async with PostgresClient.pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT id, owner_user_id, name, kind, created_at
            FROM ios_signing_profiles
            WHERE owner_user_id = $1
            ORDER BY created_at DESC
            """,
            owner_user_id,
        )
        return [dict(r) for r in rows]


async def delete_signing_profile(profile_id: int, owner_user_id: str) -> bool:
    """Delete a signing profile (owner-check enforced)."""
    async with PostgresClient.pool.acquire() as conn:
        result = await conn.execute(
            "DELETE FROM ios_signing_profiles WHERE id = $1 AND owner_user_id = $2",
            profile_id,
            owner_user_id,
        )
        return result.split()[-1] != "0"


async def create_wda_artifact(
    owner_user_id: str | None,
    name: str,
    version: str,
    sha256: str,
    size_bytes: int,
    storage_path: str,
) -> dict:
    """Create a WDA artifact record (owner_user_id=None for global artifacts)."""
    async with PostgresClient.pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            INSERT INTO ios_wda_artifacts (owner_user_id, name, version, sha256, size_bytes, storage_path)
            VALUES ($1, $2, $3, $4, $5, $6)
            ON CONFLICT (sha256) DO UPDATE SET
                name = EXCLUDED.name,
                version = EXCLUDED.version,
                size_bytes = EXCLUDED.size_bytes,
                storage_path = EXCLUDED.storage_path
            RETURNING id, owner_user_id, name, version, sha256, size_bytes, storage_path, created_at
            """,
            owner_user_id,
            name,
            version,
            sha256,
            size_bytes,
            storage_path,
        )
        return dict(row)


async def get_wda_artifact(artifact_id: int) -> dict | None:
    """Retrieve one WDA artifact by id."""
    async with PostgresClient.pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            SELECT id, owner_user_id, name, version, sha256, size_bytes, storage_path, created_at
            FROM ios_wda_artifacts
            WHERE id = $1
            """,
            artifact_id,
        )
        return dict(row) if row else None


async def get_wda_artifact_by_sha256(sha256: str) -> dict | None:
    """Retrieve one WDA artifact by sha256."""
    async with PostgresClient.pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            SELECT id, owner_user_id, name, version, sha256, size_bytes, storage_path, created_at
            FROM ios_wda_artifacts
            WHERE sha256 = $1
            """,
            sha256,
        )
        return dict(row) if row else None


async def list_wda_artifacts(owner_user_id: str | None = None) -> list[dict]:
    """List WDA artifacts (owner_user_id=None returns all visible to the user)."""
    async with PostgresClient.pool.acquire() as conn:
        if owner_user_id is not None:
            rows = await conn.fetch(
                """
                SELECT id, owner_user_id, name, version, sha256, size_bytes, storage_path, created_at
                FROM ios_wda_artifacts
                WHERE owner_user_id = $1 OR owner_user_id IS NULL
                ORDER BY created_at DESC
                """,
                owner_user_id,
            )
        else:
            rows = await conn.fetch(
                """
                SELECT id, owner_user_id, name, version, sha256, size_bytes, storage_path, created_at
                FROM ios_wda_artifacts
                WHERE owner_user_id IS NULL
                ORDER BY created_at DESC
                """
            )
        return [dict(r) for r in rows]


async def delete_wda_artifact(artifact_id: int, owner_user_id: str | None = None) -> bool:
    """Delete a WDA artifact (owner_user_id=None allows admin deletion)."""
    async with PostgresClient.pool.acquire() as conn:
        if owner_user_id is not None:
            result = await conn.execute(
                "DELETE FROM ios_wda_artifacts WHERE id = $1 AND owner_user_id = $2",
                artifact_id,
                owner_user_id,
            )
        else:
            result = await conn.execute(
                "DELETE FROM ios_wda_artifacts WHERE id = $1", artifact_id
            )
        return result.split()[-1] != "0"
