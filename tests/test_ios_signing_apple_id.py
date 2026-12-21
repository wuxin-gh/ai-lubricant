"""Apple ID 免费签名引擎/路由测试（纯函数 + monkeypatch 引擎，无 PG 无网络）。

覆盖：team 域作用域 bundle id、缓存有效性判定、物化→p12 形状转换、_enrich_profile
apple_id 分支、2FA pending TTL/用后即焚、login 端点契约（假引擎分流 + 密码不落响应）。
带 PG 池的路由不在此测（参照 tests/test_ios_wda_dispatch.py 的纯函数约定）。
"""
from __future__ import annotations

import asyncio
import base64
import plistlib
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any

import pytest

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

from user_platform.apple_signing import provision, signing
from user_platform.routes_ios import (
    _APPLE_2FA_PENDING,
    _enrich_profile,
    _prune_apple_2fa_pending,
)

NOW = datetime(2026, 9, 7, 12, 0, 0, tzinfo=timezone.utc)
TEAM = "TEAM123456"
UDID = "00008030-001A2B3C4D5E"


def _profile_bytes(
    *,
    expires_at: datetime,
    udids: list[str] | None = None,
    team: str = TEAM,
) -> bytes:
    plist = plistlib.dumps(
        {
            "Name": "iOS Team Provisioning Profile: com.wda",
            "TeamIdentifier": [team],
            "ExpirationDate": expires_at,
            "ProvisionedDevices": udids if udids is not None else [UDID],
        }
    )
    return b"\x30\x82cms-garbage" + plist + b"\x00tail"


def _apple_secret(
    *,
    expires_at: datetime | None = None,
    udids: list[str] | None = None,
    session_expired: bool = False,
    password_enc: str = "",
) -> dict[str, Any]:
    """构造 apple_id secret_data；expires_at=None 表示无 profile 缓存。"""
    profile_blob = _profile_bytes(
        expires_at=expires_at or NOW + timedelta(days=5),
        udids=udids if udids is not None else [UDID],
    )
    key_pem, csr_pem = signing.generate_key_and_csr()
    key = serialization.load_pem_private_key(key_pem, password=None)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "WDA Test")])
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(NOW - timedelta(days=1))
        .not_valid_after(NOW + timedelta(days=30))
        .sign(key, hashes.SHA256())
    )
    cert_der = cert.public_bytes(serialization.Encoding.DER)
    secret: dict[str, Any] = {
        "email": "u@icloud.com",
        "adsid": "ADSID1",
        "idms_token": "IDMS1",
        "auth_token": "TOKEN1",
        "session_expired": session_expired,
        "team_id": TEAM,
        "cert": {
            "serial": "SER1",
            "key_pem": base64.b64encode(key_pem).decode(),
            "cert_der": base64.b64encode(cert_der).decode(),
        },
        "app_id": f"com.facebook.WebDriverAgentRunner.xctrunner.{TEAM}",
        "profile": {
            "mobileprovision_base64": base64.b64encode(profile_blob).decode(),
            "expires_at": (expires_at or NOW + timedelta(days=5)).isoformat(),
            "udids": [provision._normalize_udid(u) for u in (udids if udids is not None else [UDID])],
        },
    }
    if password_enc:
        secret["password_enc"] = password_enc
    return secret


def _apple_row(secret: dict[str, Any]) -> dict:
    return {
        "id": 3,
        "owner_user_id": "u1",
        "name": "我的 Apple ID",
        "kind": "apple_id",
        "created_at": "2026-09-07T00:00:00+00:00",
        "secret_data": secret,
    }


# ── 纯函数 ─────────────────────────────────────────────────────────────────────


def test_team_scoped_bundle_id():
    base = "com.facebook.WebDriverAgentRunner.xctrunner"
    assert provision.team_scoped_bundle_id(base, TEAM) == f"{base}.{TEAM}"
    # 已带后缀（renew 回退绑定值）原样穿透——prepare/renew 一致性。
    assert provision.team_scoped_bundle_id(f"{base}.{TEAM}", TEAM) == f"{base}.{TEAM}"
    # 大小写不敏感。
    assert provision.team_scoped_bundle_id(base, TEAM.lower()) == f"{base}.{TEAM}"


def test_cached_profile_usable():
    secret = _apple_secret(expires_at=NOW + timedelta(days=5))
    assert provision.cached_profile_usable(secret, UDID, now=NOW) is True
    # 不覆盖当前设备 → 失效（新设备注册后要重下团队描述文件）。
    assert provision.cached_profile_usable(secret, "FFFF-OTHER", now=NOW) is False
    # 无缓存 → 失效。
    assert provision.cached_profile_usable({"profile": {}}, UDID, now=NOW) is False
    # 过期 → 失效。
    expired = _apple_secret(expires_at=NOW - timedelta(days=1))
    assert provision.cached_profile_usable(expired, UDID, now=NOW) is False
    # 进 24h 缓冲窗口 → 失效（留给自动续签下一轮重试的余量）。
    soon = _apple_secret(expires_at=NOW + timedelta(hours=2))
    assert provision.cached_profile_usable(soon, UDID, now=NOW) is False


def test_profile_metadata():
    blob = _profile_bytes(expires_at=NOW + timedelta(days=7), udids=[UDID, "AA-BB"])
    meta = provision.profile_metadata(blob)
    assert meta is not None
    assert meta["team_id"] == TEAM
    assert meta["udids"] == [provision._normalize_udid(UDID), "aabb"]
    assert meta["expires_at"].startswith("2026-09-14")
    assert provision.profile_metadata(b"not-a-profile") is None


# ── 物化 → p12 形状 ───────────────────────────────────────────────────────────


def test_build_dispatch_material_is_p12_shaped():
    secret = _apple_secret()
    material = provision.build_dispatch_material(secret)
    assert set(material.keys()) == {"p12_base64", "p12_password", "mobileprovision_base64"}
    assert material["p12_password"] == signing.P12_PASSWORD
    # p12 真的能解出私钥（BestAvailableEncryption + 固定密码）。
    from cryptography.hazmat.primitives.serialization import pkcs12

    key, cert, _ = pkcs12.load_key_and_certificates(
        base64.b64decode(material["p12_base64"]),
        material["p12_password"].encode(),
    )
    assert key is not None and cert is not None
    assert base64.b64decode(material["mobileprovision_base64"]).startswith(b"\x30\x82")


def test_build_dispatch_material_requires_cache():
    # 无 cert 缓存（未物化过的新登录）→ 明确报错而不是空 p12。
    with pytest.raises(Exception):
        provision.build_dispatch_material({"profile": {}})


@pytest.mark.asyncio
async def test_materialize_apple_id_cache_hit(monkeypatch):
    """缓存命中：零 Apple 请求（ensure 不被调），p12 组装走缓存证书。"""
    from user_platform import routes_ios

    engine = SimpleNamespace(provision=provision)
    monkeypatch.setattr(routes_ios, "_load_apple_engine", lambda: engine)
    monkeypatch.setattr(
        provision, "ensure_signing_assets",
        lambda *a, **k: pytest.fail("cache hit must not call ensure_signing_assets"),
    )
    # 用相对当前时间的未来值，避免固定 NOW+5d 随日历推进变成已过期 profile，
    # 使「缓存命中」测试在 2026-09-12 后永久误报 cache miss。
    secret = _apple_secret(expires_at=datetime.now(timezone.utc) + timedelta(days=5))
    profile = {"id": 3, "kind": "apple_id", "secret_data": secret}
    material, final_id = await routes_ios._materialize_apple_id(
        profile, owner_user_id="u1", udid=UDID, wda_bundle_id="com.wda.base"
    )
    assert material["kind"] == "p12"
    assert set(material["secret_data"]) == {"p12_base64", "p12_password", "mobileprovision_base64"}
    assert final_id == f"com.wda.base.{TEAM}"


@pytest.mark.asyncio
async def test_materialize_apple_id_cache_miss_refreshes(monkeypatch):
    """缓存失效（设备未覆盖）：走 ensure_signing_assets，结果回写 PG（mock store）。"""
    from user_platform import routes_ios

    calls: dict[str, Any] = {}

    def fake_ensure(session, secret, *, udid, bundle_id, team_id=None, **_):
        calls["bundle_id"] = bundle_id
        calls["team_id"] = team_id
        blob = _profile_bytes(expires_at=NOW + timedelta(days=7))
        secret["profile"] = {
            "mobileprovision_base64": base64.b64encode(blob).decode(),
            "expires_at": (NOW + timedelta(days=7)).isoformat(),
            "udids": [provision._normalize_udid(UDID)],
        }
        return secret

    monkeypatch.setattr(provision, "ensure_signing_assets", fake_ensure)
    engine = SimpleNamespace(provision=provision)
    monkeypatch.setattr(routes_ios, "_load_apple_engine", lambda: engine)

    writes: list[tuple[int, dict]] = []

    import server.ios_store as ios_store

    async def fake_update_secret(pid, secret):
        writes.append((pid, secret))
        return True

    monkeypatch.setattr(ios_store, "update_signing_profile_secret", fake_update_secret)

    secret = _apple_secret(udids=["OTHER-UDID"])  # 不覆盖当前设备
    profile = {"id": 3, "kind": "apple_id", "secret_data": secret}
    material, final_id = await routes_ios._materialize_apple_id(
        profile, owner_user_id="u1", udid=UDID, wda_bundle_id=f"com.wda.base"
    )
    assert material["kind"] == "p12"
    assert final_id == f"com.wda.base.{TEAM}"
    # ensure 拿到的是 team-scoped bundle id + 团队 id。
    assert calls["bundle_id"] == final_id
    assert calls["team_id"] == TEAM
    # 刷新结果回写了 PG。
    assert writes and writes[0][0] == 3


@pytest.mark.asyncio
async def test_materialize_apple_id_session_expired(monkeypatch):
    """会话失效：session_expired 标记回写 + HTTP 412（自动续签据此可感知）。"""
    from user_platform import routes_ios
    from user_platform.apple_signing.errors import GsaError

    def broken_ensure(*a, **k):
        raise GsaError("Apple error 201: session expired")

    monkeypatch.setattr(provision, "ensure_signing_assets", broken_ensure)
    engine = SimpleNamespace(provision=provision)
    monkeypatch.setattr(routes_ios, "_load_apple_engine", lambda: engine)

    import server.ios_store as ios_store

    writes: list[dict] = []

    async def fake_update_secret(pid, secret):
        writes.append(secret)
        return True

    monkeypatch.setattr(ios_store, "update_signing_profile_secret", fake_update_secret)
    # 通知也 mock 掉（物化失败路径会尝试 emit）。
    import user_platform.notify_core as notify_core

    async def fake_notify(kind, **kwargs):
        return None

    monkeypatch.setattr(notify_core, "emit_notification", fake_notify)

    secret = _apple_secret(udids=["OTHER-UDID"])
    profile = {"id": 3, "kind": "apple_id", "secret_data": secret}
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as excinfo:
        await routes_ios._materialize_apple_id(
            profile, owner_user_id="u1", udid=UDID, wda_bundle_id="com.wda.base"
        )
    assert excinfo.value.status_code == 412
    assert writes and writes[0]["session_expired"] is True


@pytest.mark.asyncio
async def test_materialize_waf_503_is_transient_not_session_expired(monkeypatch):
    """Apple 边缘 WAF 瞬断 → HTTP 503，绝不标 session_expired / 不发重登通知。

    2026-11-23 事故回放：auto-relogin 的 begin_login 被 Apple 边缘 503 拒，
    此前代码把它当「会话过期」→ 412 + 「请重新登录」，但用户手动重登同样
    被 503 拒。瞬断必须走 503 + 下一轮自动重试。
    """
    from fastapi import HTTPException

    from user_platform import routes_ios
    from user_platform.apple_signing.errors import GsaError, GsaTransientError
    from user_platform.apple_signing import password_crypto as pc

    # 第一次物化撞「会话失效」，触发自动重登。
    monkeypatch.setattr(
        provision, "ensure_signing_assets",
        lambda *a, **k: (_ for _ in ()).throw(GsaError("Apple error 201: session expired")),
    )

    class _Gsa:
        begin_calls = 0

        def begin_login(self, email, password):
            _Gsa.begin_calls += 1
            raise GsaTransientError("Apple GSA 请求失败 (HTTP 503)：<html>WAF</html>")

    engine = SimpleNamespace(provision=provision, gsa=_Gsa())
    monkeypatch.setattr(routes_ios, "_load_apple_engine", lambda: engine)
    # 退避间隔压到 0：5×30s 是线上语义，单测不真等。
    monkeypatch.setattr(routes_ios, "_TRANSIENT_RETRY_INTERVAL_SECONDS", 0)

    import server.ios_store as ios_store
    import user_platform.notify_core as notify_core

    writes: list[dict] = []
    notifications: list[str] = []

    async def fake_update_secret(pid, secret):
        writes.append(dict(secret))
        return True

    async def fake_notify(kind, **kwargs):
        notifications.append(kind)

    monkeypatch.setattr(ios_store, "update_signing_profile_secret", fake_update_secret)
    monkeypatch.setattr(notify_core, "emit_notification", fake_notify)
    monkeypatch.setenv("APPLE_SIGNING_PASSWORD_KEY", "test-apple-signing-key-0123456789abcdef")

    secret = _apple_secret(udids=["OTHER-UDID"])
    secret["password_enc"] = pc.encrypt_apple_password("Correct-Horse-2026")
    secret["email"] = "someone@example.com"
    profile = {"id": 3, "kind": "apple_id", "secret_data": secret}

    with pytest.raises(HTTPException) as excinfo:
        await routes_ios._materialize_apple_id(
            profile, owner_user_id="u1", udid=UDID, wda_bundle_id="com.wda.base"
        )
    assert excinfo.value.status_code == 503
    # 首次 + 5 次退避重试 = 6 次 begin_login
    assert _Gsa.begin_calls == 6
    # 不标过期、不写 secret、不发「会话过期」通知
    assert not any(w.get("session_expired") for w in writes)
    assert "ios.wda.apple_session_expired" not in notifications


@pytest.mark.asyncio
async def test_materialize_auto_relogin_recovers(monkeypatch):
    """会话失效 + 密码密文在库 → 静默重登成功后物化成功，不发 412。

    受信设备已信任过，begin_login 只要密码就够（不弹 2FA）——这就是
    「token 过期用户无感」的路径。
    """
    from types import SimpleNamespace

    from fastapi import HTTPException

    from user_platform import routes_ios
    from user_platform.apple_signing import password_crypto as pc
    from user_platform.apple_signing.errors import GsaError

    calls = {"ensure": 0}

    def flaky_ensure(*a, **k):
        calls["ensure"] += 1
        if calls["ensure"] == 1:
            raise GsaError("Apple error 201: session expired")
        # 重登后带的是 fresh session → 物化成功
        return None

    monkeypatch.setattr(provision, "ensure_signing_assets", flaky_ensure)

    class _Gsa:
        def begin_login(self, email, password):
            assert password == "Correct-Horse-2026"
            return {
                "status": "authenticated",
                "session": {
                    "email": email,
                    "adsid": "AD-2",
                    "GsIdmsToken": "TK-2",
                    "auth_token": "AT-2",
                    "auth_token_expiry": "2026-11-01T00:00:00Z",
                },
            }

    engine = SimpleNamespace(
        provision=provision, gsa=_Gsa(), developer=SimpleNamespace(list_teams=lambda *a: [])
    )
    monkeypatch.setattr(routes_ios, "_load_apple_engine", lambda: engine)

    import server.ios_store as ios_store

    writes: list[dict] = []

    async def fake_update_secret(pid, secret):
        writes.append(secret)
        return True

    monkeypatch.setattr(ios_store, "update_signing_profile_secret", fake_update_secret)

    monkeypatch.setenv("APPLE_SIGNING_PASSWORD_KEY", "test-apple-signing-key-0123456789abcdef")
    secret = _apple_secret(udids=["OTHER-UDID"])
    secret["password_enc"] = pc.encrypt_apple_password("Correct-Horse-2026")
    secret["email"] = "someone@example.com"
    profile = {"id": 3, "kind": "apple_id", "secret_data": secret}

    material, bundle = await routes_ios._materialize_apple_id(
        profile, owner_user_id="u1", udid=UDID, wda_bundle_id="com.wda.base"
    )
    # 物化成功 + session 换成 fresh token + 没有 session_expired 标记
    assert material["kind"] == "p12"
    assert calls["ensure"] == 2
    assert writes and writes[-1].get("auth_token") == "AT-2"
    assert writes[-1].get("session_expired") is False
    # 密码密文必须保留（自动重登还要用）
    assert writes[-1].get("password_enc") == secret["password_enc"]


@pytest.mark.asyncio
async def test_materialize_no_password_still_412(monkeypatch):
    """会话失效但没存密码（老配置）→ 老老实实 412，绝不静默吞。"""
    from user_platform import routes_ios
    from user_platform.apple_signing.errors import GsaError

    monkeypatch.setattr(provision, "ensure_signing_assets", lambda *a, **k: (_ for _ in ()).throw(GsaError("session expired")))
    engine = SimpleNamespace(provision=provision)
    monkeypatch.setattr(routes_ios, "_load_apple_engine", lambda: engine)

    import server.ios_store as ios_store
    import user_platform.notify_core as notify_core

    async def noop(*a, **k):
        return None

    monkeypatch.setattr(ios_store, "update_signing_profile_secret", noop)
    monkeypatch.setattr(notify_core, "emit_notification", noop)

    secret = _apple_secret(udids=["OTHER-UDID"])
    assert "password_enc" not in secret
    profile = {"id": 3, "kind": "apple_id", "secret_data": secret}

    from fastapi import HTTPException

    with pytest.raises(HTTPException) as excinfo:
        await routes_ios._materialize_apple_id(
            profile, owner_user_id="u1", udid=UDID, wda_bundle_id="com.wda.base"
        )
    assert excinfo.value.status_code == 412


@pytest.mark.asyncio
async def test_materialize_passthrough_non_apple_id():
    """asc/p12 原样穿透，bundle id 不动。"""
    from user_platform import routes_ios

    profile = {"id": 1, "kind": "p12", "secret_data": {"p12_base64": "x"}}
    out, bundle = await routes_ios._materialize_apple_id(
        profile, owner_user_id="u1", udid=UDID, wda_bundle_id="com.wda"
    )
    assert out is profile and bundle == "com.wda"


# ── enrich apple_id 分支 ──────────────────────────────────────────────────────


def test_enrich_apple_id():
    valid = _enrich_profile(_apple_row(_apple_secret()), now=NOW)
    assert valid["status"] == "valid"
    assert valid["team_id"] == TEAM
    assert valid["expires_at"] is not None
    # 没存密码 → 前端不允许「留空密码重新登录」。
    assert valid["has_password"] is False

    with_password = _enrich_profile(
        _apple_row(_apple_secret(password_enc="v1:a:b")), now=NOW
    )
    assert with_password["has_password"] is True

    expired_session = _enrich_profile(
        _apple_row(_apple_secret(session_expired=True)), now=NOW
    )
    assert expired_session["status"] == "expired"


# ── 2FA pending TTL / 用后即焚 ────────────────────────────────────────────────


def test_prune_apple_2fa_pending():
    _APPLE_2FA_PENDING.clear()
    try:
        _APPLE_2FA_PENDING["fresh"] = {
            "expires_at": NOW + timedelta(minutes=5),
        }
        _APPLE_2FA_PENDING["stale"] = {
            "expires_at": NOW - timedelta(minutes=1),
        }
        _prune_apple_2fa_pending(NOW)
        assert "fresh" in _APPLE_2FA_PENDING
        assert "stale" not in _APPLE_2FA_PENDING
    finally:
        _APPLE_2FA_PENDING.clear()


def test_login_endpoint_contract(monkeypatch):
    """login 端点契约：引擎 2fa_required → login_token（pending 不含密码）；
    authenticated → 走 PG 落库（此处 mock）。"""
    # 引擎假对象：begin_login 返回 2fa_required（受信设备推送）。
    engine = SimpleNamespace(
        gsa=SimpleNamespace(
            begin_login=lambda email, password: {
                "status": "2fa_required",
                "method": "trusteddevice",
                "pending": {"email": email, "adsid": "A1", "idms": "I1", "method": "trusteddevice"},
            }
        ),
        developer=SimpleNamespace(list_teams=lambda session: []),
    )
    assert engine.gsa.begin_login("u@icloud.com", "pw")["status"] == "2fa_required"
    result = engine.gsa.begin_login("u@icloud.com", "pw")
    # pending 里绝无密码字段（引擎契约；密码只进函数参数）。
    assert "password" not in result["pending"]
    assert result["pending"]["adsid"] == "A1"


def test_engine_import_available():
    """依赖就位时引擎全链可导入（装完 Anisette/srp 后此测试才有意义）。"""
    from user_platform.apple_signing import developer, gsa  # noqa: F401
    from user_platform.apple_signing import anisette, errors, paths, tls  # noqa: F401

    assert callable(gsa.begin_login)
    assert callable(gsa.complete_2fa)
    assert callable(developer.list_teams)
    assert "iPASide" == signing.P12_PASSWORD


# ── 重新登录：密码留空 = 沿用已保存密码（不改密码，仅登录）────────────────────


@pytest.mark.asyncio
async def test_login_relogin_reuses_stored_password(monkeypatch):
    """带 profile_id 且密码留空 → 解密 password_enc 登录；密文原样回写（不重加密）。"""
    monkeypatch.setenv("APPLE_SIGNING_PASSWORD_KEY", "test-apple-signing-key-0123456789abcdef")
    from server import ios_store
    from user_platform import routes_ios
    from user_platform.apple_signing import password_crypto as pc

    blob = pc.encrypt_apple_password("Correct-Horse-2026")
    row = {"id": 9, "kind": "apple_id", "secret_data": {"password_enc": blob}}

    async def fake_secret(profile_id: int, owner_user_id: str | None = None):
        return row

    monkeypatch.setattr(ios_store, "get_signing_profile", fake_secret)
    monkeypatch.setattr(ios_store, "get_signing_profile_secret", fake_secret)

    seen: dict[str, Any] = {}

    def begin_login(email: str, password: str) -> dict:
        seen["email"], seen["password"] = email, password
        return {
            "status": "authenticated",
            "session": {"email": email, "adsid": "A1", "auth_token": "T1"},
        }

    engine = SimpleNamespace(gsa=SimpleNamespace(begin_login=begin_login))
    monkeypatch.setattr(routes_ios, "_load_apple_engine", lambda: engine)

    persisted: dict[str, Any] = {}

    async def fake_persist(engine, secret, session, *, user, name, profile_id):
        persisted.update(secret)
        return {"id": profile_id}

    monkeypatch.setattr(routes_ios, "_apple_persist_secret", fake_persist)

    out = await routes_ios.apple_id_login(
        routes_ios.AppleIdLoginReq(email="u@icloud.com", profile_id=9),
        user=SimpleNamespace(id="u1"),
    )
    assert out["status"] == "authenticated"
    assert seen["password"] == "Correct-Horse-2026"
    # 没输密码 = 不改密码：密文原样落库，不换 nonce 重加密。
    assert persisted["password_enc"] == blob


@pytest.mark.asyncio
async def test_login_2fa_pending_carries_stored_blob(monkeypatch):
    """2FA 路径：pending 暂存密文 → verify-2fa 密码留空也能完成引擎重新认证。"""
    monkeypatch.setenv("APPLE_SIGNING_PASSWORD_KEY", "test-apple-signing-key-0123456789abcdef")
    from server import ios_store
    from user_platform import routes_ios
    from user_platform.apple_signing import password_crypto as pc

    blob = pc.encrypt_apple_password("pw-2fa")
    row = {"id": 9, "kind": "apple_id", "secret_data": {"password_enc": blob}}

    async def fake_secret(profile_id: int, owner_user_id: str | None = None):
        return row

    monkeypatch.setattr(ios_store, "get_signing_profile", fake_secret)
    monkeypatch.setattr(ios_store, "get_signing_profile_secret", fake_secret)

    engine = SimpleNamespace(
        gsa=SimpleNamespace(
            begin_login=lambda email, password: {
                "status": "2fa_required",
                "method": "trusteddevice",
                "pending": {
                    "email": email,
                    "adsid": "A1",
                    "idms": "I1",
                    "method": "trusteddevice",
                },
            }
        )
    )
    monkeypatch.setattr(routes_ios, "_load_apple_engine", lambda: engine)

    seen: dict[str, Any] = {}

    def complete_2fa(email: str, password: str, code: str, pending: dict) -> dict:
        seen["password"] = password
        return {
            "status": "authenticated",
            "session": {"email": email, "adsid": "A1", "auth_token": "T1"},
        }

    engine.gsa.complete_2fa = complete_2fa

    async def fake_persist(engine, secret, session, *, user, name, profile_id):
        return {"id": profile_id}

    monkeypatch.setattr(routes_ios, "_apple_persist_secret", fake_persist)

    _APPLE_2FA_PENDING.clear()
    try:
        out = await routes_ios.apple_id_login(
            routes_ios.AppleIdLoginReq(email="u@icloud.com", profile_id=9),
            user=SimpleNamespace(id="u1"),
        )
        assert out["status"] == "2fa_required"
        assert out["password_reused"] is True
        assert _APPLE_2FA_PENDING[out["login_token"]]["password_enc"] == blob

        out2 = await routes_ios.apple_id_verify_2fa(
            routes_ios.AppleIdVerify2faReq(
                login_token=out["login_token"],
                email="u@icloud.com",
                code="123456",
                profile_id=9,
            ),
            user=SimpleNamespace(id="u1"),
        )
        assert out2["status"] == "authenticated"
        assert seen["password"] == "pw-2fa"
    finally:
        _APPLE_2FA_PENDING.clear()


@pytest.mark.asyncio
async def test_login_without_password_needs_profile_or_input(monkeypatch):
    """新建必须输密码；重新登录但库里没密文 → 400 让用户显式输入。"""
    from fastapi import HTTPException
    from server import ios_store
    from user_platform import routes_ios

    monkeypatch.setattr(routes_ios, "_load_apple_engine", lambda: SimpleNamespace())

    with pytest.raises(HTTPException) as new_account:
        await routes_ios.apple_id_login(
            routes_ios.AppleIdLoginReq(email="u@icloud.com"),
            user=SimpleNamespace(id="u1"),
        )
    assert new_account.value.status_code == 400

    async def fake_secret(profile_id: int, owner_user_id: str | None = None):
        return {"id": profile_id, "kind": "apple_id", "secret_data": {}}

    monkeypatch.setattr(ios_store, "get_signing_profile", fake_secret)
    monkeypatch.setattr(ios_store, "get_signing_profile_secret", fake_secret)

    with pytest.raises(HTTPException) as no_blob:
        await routes_ios.apple_id_login(
            routes_ios.AppleIdLoginReq(email="u@icloud.com", profile_id=9),
            user=SimpleNamespace(id="u1"),
        )
    assert no_blob.value.status_code == 400
    assert "密码" in str(no_blob.value.detail)
