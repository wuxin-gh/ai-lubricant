# -*- coding: utf-8 -*-
"""NPS 三段账本（服务端池 / 创空间池 / 隧道）：签名、面板解析、主备决策、工件、心跳。

不起数据库的纯函数 + 一个内存 sqlite 的账本/收敛测试（ModelScope 与面板全部桩掉）。
"""
from __future__ import annotations

import hashlib
import uuid

import pytest
import pytest_asyncio
from tortoise import Tortoise

from user_platform import nps_api, nps_studio_artifacts
from user_platform import nps_studio_service as svc
from user_platform.models_nps_studio import NpsServer, NpsStudio, NpsTunnel


# ── NPS 面板签名 ────────────────────────────────────────────────────────────


def test_signature_is_md5_of_auth_key_plus_timestamp():
    digest, ts = nps_api.signature("secret-key", timestamp=1700000000)
    assert ts == "1700000000"
    assert digest == hashlib.md5(b"secret-key1700000000").hexdigest()


def test_signature_uses_now_when_timestamp_omitted(monkeypatch):
    monkeypatch.setattr(nps_api._time, "time", lambda: 1700000123.9)
    digest, ts = nps_api.signature("k")
    assert ts == "1700000123"
    assert digest == hashlib.md5(b"k1700000123").hexdigest()


def test_client_online_reads_is_connect_pascal_case():
    assert nps_api.client_online({"IsConnect": True}) is True
    assert nps_api.client_online({"IsConnect": "true"}) is True
    assert nps_api.client_online({"IsConnect": 1}) is True
    assert nps_api.client_online({"IsConnect": False}) is False
    assert nps_api.client_online({}) is False


def test_pick_client_matches_verify_key():
    rows = [{"Id": 1, "VerifyKey": "aaa"}, {"Id": 2, "VerifyKey": "bbb"}]
    assert nps_api.pick_client(rows, "bbb")["Id"] == 2
    assert nps_api.pick_client(rows, "zzz") is None
    assert nps_api.pick_client(rows, "") is None


# ── 主备决策（纯函数）───────────────────────────────────────────────────────


def _probe(runtime: str, online, heartbeat=None):
    return {"runtime_status": runtime, "npc_online": online, "heartbeat_ok": heartbeat}


def test_decide_stays_on_healthy_primary():
    role, _ = svc.decide_role(
        prefer_primary=True, active_role="primary",
        nodes={"primary": _probe("Running", True, True),
               "backup": _probe("Running", True, True)},
    )
    assert role == "primary"


def test_decide_switches_to_backup_before_primary_sleeps():
    role, reason = svc.decide_role(
        prefer_primary=True, active_role="primary",
        nodes={"primary": _probe("Sleeping", False, False),
               "backup": _probe("Running", True, True)},
    )
    assert role == "backup"
    assert "切到 backup" in reason


def test_decide_switches_back_when_primary_recovers():
    role, reason = svc.decide_role(
        prefer_primary=True, active_role="backup",
        nodes={"primary": _probe("Running", True, True),
               "backup": _probe("Running", True, True)},
    )
    assert role == "primary"
    assert "切回主" in reason


def test_decide_keeps_backup_when_prefer_primary_off():
    role, _ = svc.decide_role(
        prefer_primary=False, active_role="backup",
        nodes={"primary": _probe("Running", True, True),
               "backup": _probe("Running", True, True)},
    )
    assert role == "backup"


def test_decide_does_not_switch_into_closing_backup():
    role, reason = svc.decide_role(
        prefer_primary=True, active_role="primary",
        nodes={"primary": _probe("Sleeping", False, False),
               "backup": _probe("Stopped", False, False)},
    )
    assert role == "primary"
    assert "无可用备用" in reason


def test_decide_switches_when_heartbeat_stale():
    """心跳超时即不可用——哪怕 runtime 说 Running、面板读不到。"""
    role, _ = svc.decide_role(
        prefer_primary=True, active_role="primary",
        nodes={"primary": _probe("Running", None, False),
               "backup": _probe("Running", None, True)},
    )
    assert role == "backup"


def test_decide_switches_when_npc_disconnected_despite_fresh_heartbeat():
    """心跳新鲜但面板说断线 → npc 进程挂了，仍判不可用。"""
    role, _ = svc.decide_role(
        prefer_primary=True, active_role="primary",
        nodes={"primary": _probe("Running", False, True),
               "backup": _probe("Running", True, True)},
    )
    assert role == "backup"


def test_decide_heartbeat_disabled_falls_back_to_runtime():
    """没配心跳地址时退回旧口径：只看 runtime Running。"""
    role, _ = svc.decide_role(
        prefer_primary=True, active_role="primary",
        nodes={"primary": _probe("Running", None, None),
               "backup": _probe("Running", None, None)},
    )
    assert role == "primary"


# ── 工件渲染 ────────────────────────────────────────────────────────────────


def test_artifacts_contain_watchdog_and_no_secrets():
    files = nps_studio_artifacts.build_artifacts(
        service_name="测试隧道", role="primary", studio_name="nps-abcd1234",
    )
    assert set(files) == {"Dockerfile", "watchdog.sh", "www/index.html", "README.md"}
    joined = "\n".join(files.values())
    assert "NPS_ADDR" in joined and "NPS_VKEY" in joined
    assert "STUDIO_ID" in joined and "STUDIO_SECRET" in joined
    # vkey 一律经环境变量注入，仓库里不出现字面量
    assert '-vkey="$NPS_VKEY"' in files["watchdog.sh"]
    assert files["watchdog.sh"].startswith("#!/bin/sh")
    assert "/opt/npc/npc -server=" in files["watchdog.sh"]
    assert "/api/v1/nps-studios/heartbeat" in files["watchdog.sh"]


def test_dockerfile_pins_npc_url_and_7860():
    df = nps_studio_artifacts.render_dockerfile("https://example.test/npc.tar.gz")
    assert "https://example.test/npc.tar.gz" in df
    assert "EXPOSE 7860" in df
    assert "FROM alpine" in df
    assert 'CMD ["/opt/npc/watchdog.sh"]' in df


def test_health_page_hides_endpoint_and_vkey():
    html = nps_studio_artifacts.render_health_html()
    assert "NPS" in html
    assert "http://" not in html and "https://" not in html
    assert ":8024" not in html


# ── 校验与脱敏 ──────────────────────────────────────────────────────────────


def test_validate_host_rejects_scheme():
    with pytest.raises(svc.NpsStudioError):
        svc._validate_host("http://nps.local")
    assert svc._validate_host(" nps.local ") == "nps.local"


def test_validate_port_bounds():
    assert svc._validate_port("", 8024) == 8024
    assert svc._validate_port(9000, 8024) == 9000
    with pytest.raises(svc.NpsStudioError):
        svc._validate_port(70000, 8024)
    with pytest.raises(svc.NpsStudioError):
        svc._validate_port("abc", 8024)


def test_is_masked_treats_masked_and_empty_as_keep():
    assert svc._is_masked("********abcd") is True
    assert svc._is_masked("") is True
    assert svc._is_masked(None) is True
    assert svc._is_masked("real-vkey") is False


def test_random_studio_name_is_prefixed_and_unique():
    names = {svc.random_studio_name() for _ in range(50)}
    assert len(names) == 50
    assert all(n.startswith("nps-") and len(n) == 12 for n in names)


# ── 账本与收敛（内存 sqlite，桩掉 ModelScope / 面板）────────────────────────


@pytest_asyncio.fixture
async def db():
    await Tortoise.init(
        config={
            "connections": {"user_platform": "sqlite://:memory:"},
            "apps": {
                "user_platform": {
                    "models": ["user_platform.models_nps_studio"],
                    "default_connection": "user_platform",
                }
            },
        },
        use_tz=False,
        _enable_global_fallback=True,
    )
    await Tortoise.generate_schemas()
    try:
        yield
    finally:
        await Tortoise.close_connections()


SERVER_PAYLOAD = {
    "name": "NPS-A",
    "nps_host": "nps.example.com",
    "nps_port": 8024,
    "vkey": "vkey-primary-1234",
    "backup_host": "nps2.example.com",
    "backup_port": 8024,
    "backup_vkey": "vkey-backup-5678",
    "panel_url": "http://nps.example.com:8081",
    "auth_key": "authkey-xyz",
}


async def _server(**overrides):
    return await svc.create_server(uuid.uuid4(), {**SERVER_PAYLOAD, **overrides})


async def _studio(**overrides):
    payload = {"name": "创空间-1", "account_token": "ms-token-abc",
               "server_url": "https://platform.example.com", "heartbeat_interval_seconds": 30}
    payload.update(overrides)
    return await svc.create_studio(uuid.uuid4(), payload)


async def _tunnel(server_id, studio_id, backup_id="", **overrides):
    payload = {"server_id": str(server_id), "studio_id": str(studio_id),
               "backup_studio_id": str(backup_id) if backup_id else ""}
    payload.update(overrides)
    return await svc.create_tunnel(uuid.uuid4(), payload)


@pytest.mark.asyncio
async def test_server_pool_crud_and_masking(db):
    row = await _server()
    item = await svc.get_server(row.id)
    assert item["vkey"].endswith("1234") and "vkey-primary" not in item["vkey"]
    assert item["backup_vkey"].endswith("5678")
    assert "authkey-xyz" not in item["auth_key"]
    assert svc.open_secret(row.vkey_enc) == "vkey-primary-1234"
    items = await svc.list_servers()
    assert items[0]["tunnel_count"] == 0


@pytest.mark.asyncio
async def test_server_update_masked_vkey_keeps_original(db):
    row = await _server()
    masked = (await svc.get_server(row.id))["vkey"]
    updated = await svc.update_server(row.id, {"vkey": masked, "name": "改名"})
    assert updated.name == "改名"
    assert svc.open_secret(updated.vkey_enc) == "vkey-primary-1234"


@pytest.mark.asyncio
async def test_server_backup_requires_vkey(db):
    with pytest.raises(svc.NpsStudioError, match="备用 vkey"):
        await _server(backup_host="nps2.example.com", backup_vkey="")


@pytest.mark.asyncio
async def test_server_in_use_cannot_be_deleted(db):
    server = await _server()
    studio = await _studio()
    tunnel = await _tunnel(server.id, studio.id)
    with pytest.raises(svc.NpsStudioError, match="在用"):
        await svc.delete_server(server.id)
    assert await NpsTunnel.get(id=tunnel.id) is not None


@pytest.mark.asyncio
async def test_studio_pool_crud_and_masking(db):
    row = await _studio()
    item = await svc.get_studio(row.id)
    assert item["studio_name"].startswith("nps-")
    assert item["account_token"].startswith("*") and "ms-token" not in item["account_token"]
    assert svc.open_secret(row.account_token_enc) == "ms-token-abc"


@pytest.mark.asyncio
async def test_studio_requires_account_token(db):
    with pytest.raises(svc.NpsStudioError, match="令牌"):
        await svc.create_studio(uuid.uuid4(), {"account_token": ""})


@pytest.mark.asyncio
async def test_studio_rejects_bad_heartbeat_url(db):
    with pytest.raises(svc.NpsStudioError, match="http"):
        await svc.create_studio(uuid.uuid4(), {"account_token": "t", "server_url": "platform.example"})


@pytest.mark.asyncio
async def test_tunnel_create_picks_server_and_studio(db):
    server = await _server()
    studio = await _studio()
    backup = await _studio()
    tunnel = await _tunnel(server.id, studio.id, backup.id)
    item = await svc.get_tunnel(tunnel.id)
    assert item["server"]["name"] == "NPS-A"
    assert item["studio"]["studio_name"] == studio.studio_name
    assert item["backup_studio"]["studio_name"] == backup.studio_name
    assert item["active_role"] == "primary"

    studios = await svc.list_studios()
    by_id = {s["id"]: s for s in studios}
    assert by_id[str(studio.id)]["bound_tunnels"][0]["role"] == "primary"
    assert by_id[str(backup.id)]["bound_tunnels"][0]["role"] == "backup"


@pytest.mark.asyncio
async def test_tunnel_cannot_share_a_studio(db):
    server = await _server()
    studio = await _studio()
    await _tunnel(server.id, studio.id)
    with pytest.raises(svc.NpsStudioError, match="占用"):
        await _tunnel(server.id, studio.id)


@pytest.mark.asyncio
async def test_tunnel_backup_cannot_equal_primary(db):
    server = await _server()
    studio = await _studio()
    with pytest.raises(svc.NpsStudioError, match="不能与主创空间相同"):
        await _tunnel(server.id, studio.id, studio.id)


@pytest.mark.asyncio
async def test_tunnel_switch_requires_own_studio(db):
    server = await _server()
    studio = await _studio()
    other = await _studio()
    tunnel = await _tunnel(server.id, studio.id)
    with pytest.raises(svc.NpsStudioError, match="不属于"):
        await svc.role_of_studio(tunnel.id, other.id)
    with pytest.raises(svc.NpsStudioError, match="没有备用"):
        await svc.switch_active(tunnel.id, "backup")


@pytest.mark.asyncio
async def test_prepared_backup_does_not_start(db, monkeypatch):
    """备用先备不启：只推码写变量，不调 deploy。"""
    server = await _server()
    studio = await _studio()
    backup = await _studio()
    tunnel = await _tunnel(server.id, studio.id, backup.id)
    deployed: list[str] = []

    async def fake_resolve_owner(_row):
        return "owner-under-test"

    async def fake_ensure_studio(owner, name, *, token, display_name="", description=""):
        return {}, True

    async def fake_push(**kwargs):
        pass

    async def fake_set_vars(owner, name, values, *, token):
        assert values["STUDIO_ID"] == str(backup.id)
        assert values["STUDIO_SECRET"]

    async def fake_deploy(owner, name, *, token):
        deployed.append(name)

    monkeypatch.setattr(svc, "_resolve_owner", fake_resolve_owner)
    monkeypatch.setattr(svc.studio_api, "ensure_studio", fake_ensure_studio)
    monkeypatch.setattr(svc.studio_deploy, "push_files", fake_push)
    monkeypatch.setattr(svc.studio_api, "set_variables", fake_set_vars)
    monkeypatch.setattr(svc.studio_api, "deploy", fake_deploy)

    result = await svc.deploy_studio(tunnel.id, backup.id, start=False)
    assert result["ok"] is True and result["prepared"] is True
    assert deployed == []
    refreshed = await NpsStudio.get(id=backup.id)
    assert refreshed.deploy_status == "prepared"


@pytest.mark.asyncio
async def test_deploy_starts_when_start_true(db, monkeypatch):
    server = await _server()
    studio = await _studio()
    tunnel = await _tunnel(server.id, studio.id)
    deployed: list[str] = []
    written: dict[str, str] = {}

    async def fake_resolve_owner(_row):
        return "owner-under-test"

    async def fake_ensure_studio(owner, name, *, token, display_name="", description=""):
        return {}, True

    async def fake_push(**kwargs):
        pass

    async def fake_set_vars(owner, name, values, *, token):
        written.update(values)

    async def fake_deploy(owner, name, *, token):
        deployed.append(name)

    monkeypatch.setattr(svc, "_resolve_owner", fake_resolve_owner)
    monkeypatch.setattr(svc.studio_api, "ensure_studio", fake_ensure_studio)
    monkeypatch.setattr(svc.studio_deploy, "push_files", fake_push)
    monkeypatch.setattr(svc.studio_api, "set_variables", fake_set_vars)
    monkeypatch.setattr(svc.studio_api, "deploy", fake_deploy)

    result = await svc.deploy_studio(tunnel.id, studio.id, start=True)
    assert result["ok"] is True
    assert deployed == [studio.studio_name]
    assert written["NPS_ADDR"] == "nps.example.com:8024"
    assert written["NPS_VKEY"] == "vkey-primary-1234"
    assert written["SERVER_URL"] == "https://platform.example.com"
    refreshed = await NpsStudio.get(id=studio.id)
    assert refreshed.deploy_status == "deploying"


@pytest.mark.asyncio
async def test_backup_studio_uses_backup_endpoint_and_vkey(db, monkeypatch):
    """备用创空间用备用服务端那组地址/vkey——两条链路才互不干扰。"""
    server = await _server()
    studio = await _studio()
    backup = await _studio()
    tunnel = await _tunnel(server.id, studio.id, backup.id)
    written: dict[str, str] = {}

    async def fake_resolve_owner(_row):
        return "owner-under-test"

    async def fake_ensure_studio(owner, name, *, token, display_name="", description=""):
        return {}, True

    async def fake_push(**kwargs):
        pass

    async def fake_set_vars(owner, name, values, *, token):
        written.update(values)

    async def fake_deploy(owner, name, *, token):
        return {}

    monkeypatch.setattr(svc, "_resolve_owner", fake_resolve_owner)
    monkeypatch.setattr(svc.studio_api, "ensure_studio", fake_ensure_studio)
    monkeypatch.setattr(svc.studio_deploy, "push_files", fake_push)
    monkeypatch.setattr(svc.studio_api, "set_variables", fake_set_vars)
    monkeypatch.setattr(svc.studio_api, "deploy", fake_deploy)

    result = await svc.deploy_studio(tunnel.id, backup.id, start=True)
    assert result["role"] == "backup"
    assert written["NPS_ADDR"] == "nps2.example.com:8024"
    assert written["NPS_VKEY"] == "vkey-backup-5678"


@pytest.mark.asyncio
async def test_record_heartbeat_accepts_valid_secret(db):
    studio = await _studio()
    secret = svc.open_secret(studio.secret_enc)
    assert secret
    ok = await svc.record_heartbeat(str(studio.id), secret, npc_alive=True)
    assert ok is True
    refreshed = await NpsStudio.get(id=studio.id)
    assert refreshed.last_heartbeat_at is not None


@pytest.mark.asyncio
async def test_record_heartbeat_rejects_wrong_secret(db):
    studio = await _studio()
    ok = await svc.record_heartbeat(str(studio.id), "not-the-secret", npc_alive=True)
    assert ok is False
    refreshed = await NpsStudio.get(id=studio.id)
    # 失败的心跳不能刷新时间，否则「最近心跳」会变成假信号
    assert refreshed.last_heartbeat_at is None


@pytest.mark.asyncio
async def test_heartbeat_stale_means_unusable(db, monkeypatch):
    studio = await _studio()
    studio.last_heartbeat_at = svc._utcnow() - svc._dt.timedelta(seconds=600)
    await studio.save()
    server = await _server()
    probe = await svc.probe_studio(studio, server, "primary", store=False)
    assert probe["heartbeat_ok"] is False
    assert svc._healthy(probe) is False


@pytest.mark.asyncio
async def test_fresh_heartbeat_is_usable_even_when_runtime_unknown(db, monkeypatch):
    """心跳是主判据：runtime 读不到不影响可用性。"""
    studio = await _studio()
    studio.last_heartbeat_at = svc._utcnow()
    await studio.save()

    async def fake_get_studio(owner, name, *, token):
        raise RuntimeError("ModelScope 暂时不可用")

    monkeypatch.setattr(svc.studio_api, "get_studio", fake_get_studio)
    probe = await svc.probe_studio(studio, None, "primary", store=False)
    assert probe["heartbeat_ok"] is True
    assert svc._healthy(probe) is True


@pytest.mark.asyncio
async def test_reconcile_switches_to_backup_when_primary_sleeping(db, monkeypatch):
    server = await _server()
    primary = await _studio()
    backup = await _studio()
    tunnel = await _tunnel(server.id, primary.id, backup.id)
    runtime = {str(primary.id): "Sleeping", str(backup.id): "Running"}
    online = {str(primary.id): False, str(backup.id): True}
    hearts = {str(primary.id): 0, str(backup.id): 0}

    async def fake_get_studio(owner, name, *, token):
        return {"runtime": {"status": runtime[name]}}

    class FakePanel:
        def __init__(self, base_url, auth_key):
            pass

        async def list_clients(self):
            return [
                {"Id": 1, "VerifyKey": "vkey-primary-1234", "IsConnect": online["primary"]},
                {"Id": 2, "VerifyKey": "vkey-backup-5678", "IsConnect": online["backup"]},
            ]

    deployed: list[tuple[str, str]] = []

    async def fake_deploy(tunnel_id, studio_id, *, start=True):
        deployed.append((str(studio_id), "primary" if str(studio_id) == str(primary.id) else "backup"))
        return {"ok": True}

    monkeypatch.setattr(svc.studio_api, "get_studio", fake_get_studio)
    monkeypatch.setattr(svc.nps_api, "NpsPanel", FakePanel)
    monkeypatch.setattr(svc, "deploy_studio", fake_deploy)

    summary = await svc.reconcile_tunnel(tunnel)
    refreshed = await NpsTunnel.get(id=tunnel.id)
    assert refreshed.active_role == "backup"
    assert summary["switched"] is True
    # 切过去后备用要立刻启动；主也要顺手唤醒（否则永远等不到恢复）
    assert (str(backup.id), "backup") in deployed
    assert (str(primary.id), "primary") in deployed


@pytest.mark.asyncio
async def test_reconcile_skips_backup_preparation_once_ready(db, monkeypatch):
    """备用已 ready → 不再推码（先备不启只做一次）。"""
    server = await _server()
    primary = await _studio()
    backup = await _studio()
    tunnel = await _tunnel(server.id, primary.id, backup.id)
    backup.deploy_status = "ready"
    await backup.save()

    async def fake_get_studio(owner, name, *, token):
        return {"runtime": {"status": "Running"}}

    class FakePanel:
        def __init__(self, base_url, auth_key):
            pass

        async def list_clients(self):
            return [{"Id": 1, "VerifyKey": "vkey-primary-1234", "IsConnect": True}]

    prepared: list[str] = []

    async def fake_deploy(tunnel_id, studio_id, *, start=False):
        prepared.append(str(studio_id))
        return {"ok": True}

    monkeypatch.setattr(svc.studio_api, "get_studio", fake_get_studio)
    monkeypatch.setattr(svc.nps_api, "NpsPanel", FakePanel)
    monkeypatch.setattr(svc, "deploy_studio", fake_deploy)

    # 主：心跳新鲜 + 已部署过 → 本轮不该再被重启（pending 状态会触发一次部署，
    # 那是另一条路径，不属于本用例要验的「备用只预备一次」）。
    primary.last_heartbeat_at = svc._utcnow()
    primary.deploy_status = "ready"
    await primary.save()

    summary = await svc.reconcile_tunnel(tunnel)
    assert prepared == []
    assert summary["switched"] is False


@pytest.mark.asyncio
async def test_list_proxies_without_panel_reports_reason(db):
    server = await _server(panel_url="", auth_key="")
    studio = await _studio()
    tunnel = await _tunnel(server.id, studio.id)
    result = await svc.list_proxies(tunnel.id)
    assert result["ok"] is False
    assert "面板" in result["error"]


@pytest.mark.asyncio
async def test_list_proxies_reads_client_and_tunnels(db, monkeypatch):
    server = await _server()
    studio = await _studio()
    backup = await _studio()
    tunnel = await _tunnel(server.id, studio.id, backup.id)
    calls: list[tuple] = []

    class FakePanel:
        def __init__(self, base_url, auth_key):
            calls.append(("panel", base_url, auth_key))

        async def list_clients(self):
            return [
                {"Id": 1, "VerifyKey": "vkey-primary-1234", "IsConnect": True, "Remark": "主"},
                {"Id": 2, "VerifyKey": "vkey-backup-5678", "IsConnect": False, "Remark": "备"},
            ]

        async def client_tunnels(self, client_id):
            return [{"Id": 11, "Name": "t1", "Target": "127.0.0.1:8080"}]

    monkeypatch.setattr(svc.nps_api, "NpsPanel", FakePanel)
    result = await svc.list_proxies(tunnel.id)

    assert result["ok"] is True
    by_role = {item["role"]: item for item in result["clients"]}
    assert by_role["primary"]["online"] is True
    assert by_role["primary"]["remark"] == "主"
    assert by_role["primary"]["tunnels"][0]["Name"] == "t1"
    assert by_role["backup"]["online"] is False


@pytest.mark.asyncio
async def test_reconcile_all_skips_disabled_tunnels(db, monkeypatch):
    server = await _server()
    studio = await _studio()
    disabled = await _tunnel(server.id, studio.id, enabled=False)

    async def fake_probe(_studio, _server, _role, *, store=False):
        return {"runtime_status": "", "npc_online": None, "heartbeat_ok": None, "error": ""}

    monkeypatch.setattr(svc, "probe_studio", fake_probe)
    # 只剩一条禁用隧道 → 不参与收敛
    assert await svc.reconcile_all() == 0
    assert disabled is not None
