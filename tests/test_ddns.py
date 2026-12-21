"""DDNS manager: validation + IP acquisition + provider syncs + scheduler.

Pure logic — no network, no real Postgres: validation runs against plain
dicts; acquire_ip and the providers run over monkey-patched node client /
aiohttp request stubs / the aliyun SDK import surface. The scheduler runs on an
in-memory sqlite with the DDNS model registered.
"""
from __future__ import annotations

import sys
import types
from typing import Any

import pytest
import pytest_asyncio
from tortoise import Tortoise

from user_platform import ddns_service as svc
from user_platform import ddns_sync as sync


# ── provider profile validation ───────────────────────────────────────────


def _cred(provider, **extra):
    base = {"access_key_id": "id", "access_key_secret": "sec"} if provider == "aliyun" else {"api_token": "tok"}
    base.update(extra)
    return base


def _target(provider, **extra):
    base = {"domain": "example.com", "names": ["@"]}
    if provider == "cloudflare":
        base.update({"proxied": False, "comment": "ddns"})
    base.update(extra)
    return base


def test_provider_rejects_unknown_kind():
    with pytest.raises(svc.DdnsServiceError):
        svc.validate_provider_config("rackspace", _cred("aliyun"))


def test_provider_aliyun_requires_credentials():
    with pytest.raises(svc.DdnsServiceError):
        svc.validate_provider_config("aliyun", {"access_key_id": "id"})
    with pytest.raises(svc.DdnsServiceError):
        svc.validate_provider_config("cloudflare", {})


def test_provider_aliyun_defaults_region():
    config = svc.validate_provider_config("aliyun", _cred("aliyun"))
    assert config["region_id"] == "cn-hangzhou"


# ── record validation ─────────────────────────────────────────────────────


def test_validate_node_source_requires_node_id():
    with pytest.raises(svc.DdnsServiceError):
        svc.validate_record_shape(
            provider="aliyun", ip_source="node", node_id=None, proxy=None,
            config=_target("aliyun"),
        )


def test_validate_node_proxy_requires_node_id():
    with pytest.raises(svc.DdnsServiceError):
        svc.validate_record_shape(
            provider="cloudflare", ip_source="node_proxy", node_id=None, proxy=None,
            config=_target("cloudflare"),
        )


def test_validate_server_source_rejects_node_id():
    with pytest.raises(svc.DdnsServiceError):
        svc.validate_record_shape(
            provider="aliyun", ip_source="server", node_id="node-1", proxy=None,
            config=_target("aliyun"),
        )


def test_validate_rejects_unknown_ip_source():
    with pytest.raises(svc.DdnsServiceError):
        svc.validate_record_shape(
            provider="aliyun", ip_source="moon", node_id=None, proxy=None,
            config=_target("aliyun"),
        )


def test_validate_normalizes_domain_and_dedupes_names():
    ip_source, proxy, config = svc.validate_record_shape(
        provider="cloudflare", ip_source="server", node_id=None, proxy=None,
        config=_target("cloudflare", domain="Example.COM.", names=["@", "www", "www", "  "],
                       proxied=True, comment="c"),
    )
    assert ip_source == "server" and proxy is None
    assert config["domain"] == "example.com"
    assert config["names"] == ["@", "www"]
    assert config["proxied"] is True


def test_validate_aliyun_drops_proxied_keeps_comment():
    # proxied is Cloudflare-only; comment is the managed marker (kept on both).
    _, _, config = svc.validate_record_shape(
        provider="aliyun", ip_source="server", node_id=None, proxy=None,
        config=_target("aliyun", proxied=True, comment="mymark"),
    )
    assert "proxied" not in config and config["comment"] == "mymark"


def test_validate_comment_defaults_to_empty_not_ddns():
    # The marker default is empty (takeover), never "ddns" — otherwise takeover
    # mode (adopt user records in the list) could never be reached.
    _, _, config = svc.validate_record_shape(
        provider="aliyun", ip_source="server", node_id=None, proxy=None,
        config=_target("aliyun"),
    )
    assert "comment" not in config, "empty comment must not be stored at all"


def test_validate_requires_names():
    with pytest.raises(svc.DdnsServiceError):
        svc.validate_record_shape(
            provider="cloudflare", ip_source="server", node_id=None, proxy=None,
            config={"domain": "example.com", "names": []},
        )


def test_validate_types_defaults_to_both():
    # Records created before ``types`` existed keep managing both families.
    _, _, config = svc.validate_record_shape(
        provider="aliyun", ip_source="server", node_id=None, proxy=None,
        config=_target("aliyun"),
    )
    assert config["types"] == ["A", "AAAA"]


def test_validate_types_normalizes_upper_and_dedupes():
    _, _, config = svc.validate_record_shape(
        provider="aliyun", ip_source="server", node_id=None, proxy=None,
        config=_target("aliyun", types=["aaaa", "A", "a", "AAAA", "A"]),
    )
    assert config["types"] == ["A", "AAAA"]


def test_validate_types_rejects_unknown_and_empty():
    with pytest.raises(svc.DdnsServiceError):
        svc.validate_record_shape(
            provider="aliyun", ip_source="server", node_id=None, proxy=None,
            config=_target("aliyun", types=["CNAME"]),
        )
    with pytest.raises(svc.DdnsServiceError):
        svc.validate_record_shape(
            provider="aliyun", ip_source="server", node_id=None, proxy=None,
            config=_target("aliyun", types=[]),
        )


def test_validate_proxy_url_shape():
    _, proxy, _ = svc.validate_record_shape(
        provider="cloudflare", ip_source="server", node_id=None,
        proxy="http://user:pass@host:3128", config=_target("cloudflare"),
    )
    assert proxy == "http://user:pass@host:3128"


def test_validate_rejects_bad_proxy():
    with pytest.raises(svc.DdnsServiceError):
        svc.validate_record_shape(
            provider="cloudflare", ip_source="server", node_id=None,
            proxy="not-a-url", config=_target("cloudflare"),
        )


def test_validate_node_source_drops_proxy():
    # A proxy on a "node" record is meaningless → silently dropped, not rejected.
    _, proxy, _ = svc.validate_record_shape(
        provider="cloudflare", ip_source="node", node_id="n1",
        proxy="http://host:3128", config=_target("cloudflare"),
    )
    assert proxy is None


# ── provider config projection (no masking) ────────────────────────────────


def test_provider_dict_returns_credentials_verbatim():
    row = types.SimpleNamespace(
        id="11111111-1111-1111-1111-111111111111", name="n", provider="aliyun",
        config={"access_key_id": "LTAIxyz", "access_key_secret": "supersecret",
                "api_token": "abcdef0123456789", "region_id": "cn-hangzhou"},
        enabled=True, created_at=None, updated_at=None,
    )
    out = svc._provider_dict(row)
    assert out["config"]["api_token"] == "abcdef0123456789"
    assert out["config"]["access_key_secret"] == "supersecret"
    assert out["config"]["access_key_id"] == "LTAIxyz"
    assert out["config"]["region_id"] == "cn-hangzhou"


def test_record_dict_does_not_mask_targets():
    # Record config carries no secrets and passes through verbatim.
    row = types.SimpleNamespace(
        id="11111111-1111-1111-1111-111111111111", provider_id="22222222-2222-2222-2222-222222222222",
        provider="cloudflare", name="r", ip_source="server", node_id=None, proxy=None,
        config={"domain": "e.com", "names": ["@"], "proxied": True, "comment": "c"},
        interval_seconds=120, enabled=True, last_ipv4=None, last_ipv6=None,
        last_sync_at=None, last_status="pending", last_error=None, last_changes=None,
        created_at=None, updated_at=None,
    )
    out = svc._record_dict(row)
    assert out["config"]["domain"] == "e.com"
    assert out["provider_id"] == "22222222-2222-2222-2222-222222222222"


# ── resolve_ip_lookup_urls ────────────────────────────────────────────────


def _patch_client(monkeypatch, client):
    import user_platform.node_client as nc

    monkeypatch.setattr(nc, "get_local_node_client", lambda: client)


@pytest.mark.asyncio
async def test_resolve_urls_accepts_camel_case(monkeypatch):
    class _C:
        async def get_public_ip_lookup_config(self):
            return {"revision": 1, "ipv4Urls": ["https://a.test/ip"], "ipv6Urls": ["https://b.test/ip"]}
    _patch_client(monkeypatch, _C())
    v4, v6 = await sync.resolve_ip_lookup_urls()
    assert v4 == ["https://a.test/ip"]
    assert v6 == ["https://b.test/ip"]


@pytest.mark.asyncio
async def test_resolve_urls_falls_back_when_empty(monkeypatch):
    class _C:
        async def get_public_ip_lookup_config(self):
            return {}
    _patch_client(monkeypatch, _C())
    v4, v6 = await sync.resolve_ip_lookup_urls()
    assert v4 == sync.FALLBACK_IPV4_URLS
    assert v6 == sync.FALLBACK_IPV6_URLS


@pytest.mark.asyncio
async def test_resolve_urls_swallows_rpc_failure(monkeypatch):
    class _C:
        async def get_public_ip_lookup_config(self):
            raise RuntimeError("control plane down")
    _patch_client(monkeypatch, _C())
    v4, v6 = await sync.resolve_ip_lookup_urls()
    assert v4 and v6, "fallback must be returned, never raised"


# ── server-source acquire_ip ──────────────────────────────────────────────


@pytest.mark.asyncio
async def test_acquire_server_uses_get_best_ip(monkeypatch):
    seen: dict[str, Any] = {}

    async def fake_best(urls, reg, proxy=None):
        seen.setdefault("proxies", []).append(proxy)
        return "1.2.3.4" if urls == ["https://v4.test"] else "::1"

    async def fake_resolve():
        return (["https://v4.test"], ["https://v6.test"])

    monkeypatch.setattr(sync, "get_best_ip", fake_best)
    monkeypatch.setattr(sync, "resolve_ip_lookup_urls", fake_resolve)

    rec = types.SimpleNamespace(ip_source="server", node_id=None, proxy="http://px:3128")
    ipv4, ipv6 = await sync.acquire_ip(rec)
    assert (ipv4, ipv6) == ("1.2.3.4", "::1")
    assert seen["proxies"] == ["http://px:3128", "http://px:3128"]


# ── node-source acquire_ip ────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_acquire_node_reads_reported_ip(monkeypatch):
    class _C:
        async def list_nodes(self):
            return [{"node_id": "n1", "online": True,
                     "capabilities": {"public_ip": "9.9.9.9", "public_ipv6": "fe80::1"}}]
    _patch_client(monkeypatch, _C())
    rec = types.SimpleNamespace(ip_source="node", node_id="n1", proxy=None)
    assert await sync.acquire_ip(rec) == ("9.9.9.9", "fe80::1")


@pytest.mark.asyncio
async def test_acquire_node_missing_ip_raises(monkeypatch):
    class _C:
        async def list_nodes(self):
            return [{"node_id": "n1", "online": True, "capabilities": {}}]
    _patch_client(monkeypatch, _C())
    rec = types.SimpleNamespace(ip_source="node", node_id="n1", proxy=None)
    with pytest.raises(sync.DdnsSyncError):
        await sync.acquire_ip(rec)


@pytest.mark.asyncio
async def test_acquire_node_unknown_raises(monkeypatch):
    class _C:
        async def list_nodes(self):
            return []
    _patch_client(monkeypatch, _C())
    rec = types.SimpleNamespace(ip_source="node", node_id="ghost", proxy=None)
    with pytest.raises(sync.DdnsSyncError):
        await sync.acquire_ip(rec)


# ── node_proxy-source acquire_ip ──────────────────────────────────────────


@pytest.mark.asyncio
async def test_acquire_node_proxy_parses_stdout(monkeypatch):
    class _C:
        async def list_nodes(self):
            return [{"node_id": "n1", "online": True,
                     "capabilities": {"host_exec": "true", "os": "linux"}}]

        async def host_exec(self, node_id, command, *, cwd="", timeout_ms=0, max_output_bytes=0):
            return {"stdout": "5.5.5.5\n", "stderr": "", "exit_code": 0, "success": True}
    _patch_client(monkeypatch, _C())

    async def fake_resolve():
        return (["https://v4.test"], ["https://v6.test"])
    monkeypatch.setattr(sync, "resolve_ip_lookup_urls", fake_resolve)

    rec = types.SimpleNamespace(ip_source="node_proxy", node_id="n1", proxy=None)
    ipv4, ipv6 = await sync.acquire_ip(rec)
    assert ipv4 == "5.5.5.5"
    assert ipv6 is None


@pytest.mark.asyncio
async def test_acquire_node_proxy_requires_host_exec(monkeypatch):
    class _C:
        async def list_nodes(self):
            return [{"node_id": "n1", "online": True, "capabilities": {"os": "linux"}}]
    _patch_client(monkeypatch, _C())
    async def fake_resolve():
        return (["https://v4.test"], ["https://v6.test"])
    monkeypatch.setattr(sync, "resolve_ip_lookup_urls", fake_resolve)
    rec = types.SimpleNamespace(ip_source="node_proxy", node_id="n1", proxy=None)
    with pytest.raises(sync.DdnsSyncError):
        await sync.acquire_ip(rec)


def test_probe_command_posix_has_proxy():
    cmd = sync.probe_command(["https://a.test/ip"], "http://u:p@host:3128", 4, is_windows=False)
    assert "curl" in cmd and "--proxy" in cmd and "-4" in cmd
    assert "https://a.test/ip" in cmd


def test_probe_command_windows_chains_curl():
    cmd = sync.probe_command(["https://a.test/ip", "https://b.test/ip"], None, 6, is_windows=True)
    assert cmd.count("curl") == 2 and "&" in cmd and "-6" in cmd
    assert "--proxy" not in cmd


# ── per-record decision (pure) ───────────────────────────────────────────


def _row(rid, name, rtype, value, remark=None):
    return {"id": rid, "name": name, "type": rtype, "value": value, "remark": remark}


def test_normalize_ip_canonicalizes_ipv6_spellings():
    # 同一个地址的不同写法必须比较相等，否则每轮都判成「变了」并重写。
    assert sync.normalize_ip("::1") == sync.normalize_ip("0:0:0:0:0:0:0:1")
    assert sync.normalize_ip("2001:DB8::1") == sync.normalize_ip("2001:db8:0:0:0:0:0:1")
    assert sync.normalize_ip(" 1.2.3.4 ") == "1.2.3.4"
    assert sync.normalize_ip(None) == ""
    assert sync.normalize_ip("not-an-ip") == "not-an-ip"


def test_decide_noop_when_our_remark_and_value_match():
    # 有我们备注名、值也一致 → 什么都不做（这是「IP 没变不写」的核心）。
    rows = [_row("1", "www", "A", "8.8.8.8", remark="ddns")]
    assert sync.decide_existing(rows, ip="8.8.8.8", comment="ddns") == ("noop", rows[0])


def test_decide_noop_ignores_ipv6_spelling_differences():
    rows = [_row("1", "www", "AAAA", "2001:DB8::1", remark="ddns")]
    action, _ = sync.decide_existing(rows, ip="2001:db8:0:0:0:0:0:1", comment="ddns")
    assert action == "noop"


def test_decide_updates_our_record_when_value_differs():
    rows = [_row("1", "www", "A", "9.9.9.9", remark="ddns")]
    assert sync.decide_existing(rows, ip="8.8.8.8", comment="ddns") == ("update", rows[0])


def test_decide_ignores_records_with_a_different_remark():
    # 备注名不相等就不是我们的：不动它，另建一条自己的。
    rows = [_row("1", "www", "A", "9.9.9.9", remark="other")]
    assert sync.decide_existing(rows, ip="8.8.8.8", comment="ddns") == ("add", None)


def test_decide_adopts_identical_unmarked_record():
    # 值已经对了但没备注名 → 只补备注名，不能 Add（会被判重复）。
    rows = [_row("1", "www", "A", "8.8.8.8", remark=None)]
    assert sync.decide_existing(rows, ip="8.8.8.8", comment="ddns") == ("adopt", rows[0])


def test_decide_leaves_a_different_remark_alone():
    # 备注名对不上就不是我们的：不更新它，另建一条自己的。
    rows = [_row("1", "www", "A", "9.9.9.9", remark="oldmark")]
    assert sync.decide_existing(rows, ip="8.8.8.8", comment="ddns") == ("add", None)


def test_decide_adds_when_no_record_matches():
    assert sync.decide_existing([], ip="8.8.8.8", comment="ddns") == ("add", None)


def test_decide_takeover_claims_any_record():
    # 备注留空 = 接管模式：该子域上已有记录都算我们的。
    rows = [_row("1", "www", "A", "9.9.9.9", remark=None)]
    assert sync.decide_existing(rows, ip="8.8.8.8", comment="") == ("update", rows[0])


def test_decide_takeover_noop_when_value_matches():
    rows = [_row("1", "www", "A", "8.8.8.8", remark="whatever")]
    assert sync.decide_existing(rows, ip="8.8.8.8", comment="")[0] == "noop"


# ── cloudflare provider ───────────────────────────────────────────────────


def _cf_stub(prov, monkeypatch, records):
    """按 ``params`` 的 name/type 过滤 records，模拟 CF 的精确查询。"""
    seen: list[dict] = []
    mutations: list[tuple[str, str, dict]] = []

    async def fake_request(session, method, path, **kw):
        if method == "GET" and path == "/zones":
            return [{"id": "z1", "name": prov.domain}]
        if method == "GET":
            params = dict(kw.get("params") or {})
            seen.append(params)
            return [
                r for r in records
                if r["name"] == params.get("name") and r["type"] == params.get("type")
            ]
        mutations.append((method, path, dict(kw.get("json") or {})))
        return {"id": "new"}

    monkeypatch.setattr(prov, "_request", fake_request)
    return seen, mutations


@pytest.mark.asyncio
async def test_cloudflare_does_not_write_when_ip_is_unchanged(monkeypatch):
    # 这就是那个问题的正解：IP 没变 → 一次写都不发。
    prov = sync.CloudflareProvider(
        {"domain": "example.com", "names": ["@", "www"],
         "api_token": "tok", "proxied": False, "comment": "ddns", "types": ["A"]}
    )
    records = [
        {"id": "r1", "name": "example.com", "type": "A", "content": "1.1.1.1", "comment": "ddns"},
        {"id": "r2", "name": "www.example.com", "type": "A", "content": "1.1.1.1", "comment": "ddns"},
    ]
    seen, mutations = _cf_stub(prov, monkeypatch, records)

    changes = await prov.sync(ipv4="1.1.1.1", ipv6=None)
    assert changes == [], "IP 没变就不该有任何写入"
    assert mutations == []
    # 每条子域都按 name + type 精确查，不读整域
    assert seen == [
        {"name": "example.com", "type": "A"},
        {"name": "www.example.com", "type": "A"},
    ]


@pytest.mark.asyncio
async def test_cloudflare_updates_only_the_stale_one(monkeypatch):
    prov = sync.CloudflareProvider(
        {"domain": "example.com", "names": ["@", "www"],
         "api_token": "tok", "proxied": False, "comment": "ddns", "types": ["A"]}
    )
    records = [
        {"id": "r1", "name": "example.com", "type": "A", "content": "1.1.1.1", "comment": "ddns"},
        {"id": "r2", "name": "www.example.com", "type": "A", "content": "9.9.9.9", "comment": "ddns"},
    ]
    _, mutations = _cf_stub(prov, monkeypatch, records)

    changes = await prov.sync(ipv4="1.1.1.1", ipv6=None)
    assert [(c["action"], c["record"]) for c in changes] == [("updated", "www.example.com")]
    assert len(mutations) == 1 and mutations[0][0] == "PUT"
    assert mutations[0][1] == "/zones/z1/dns_records/r2"


@pytest.mark.asyncio
async def test_cloudflare_adds_missing(monkeypatch):
    prov = sync.CloudflareProvider(
        {"domain": "example.com", "names": ["api"],
         "api_token": "tok", "proxied": False, "comment": "ddns", "types": ["A", "AAAA"]}
    )
    _, mutations = _cf_stub(prov, monkeypatch, [])

    changes = await prov.sync(ipv4="8.8.8.8", ipv6="::1")
    assert {(c["record"], c["type"], c["action"]) for c in changes} == {
        ("api.example.com", "A", "added"),
        ("api.example.com", "AAAA", "added"),
    }
    assert all(m[0] == "POST" for m in mutations)


@pytest.mark.asyncio
async def test_cloudflare_adopts_instead_of_posting_duplicate(monkeypatch):
    # 值已经对了但没备注名 → 只 PUT 补备注名，不能 POST（CF 判重复）。
    prov = sync.CloudflareProvider(
        {"domain": "example.com", "names": ["www"],
         "api_token": "tok", "proxied": False, "comment": "ddns", "types": ["A"]}
    )
    records = [
        {"id": "r1", "name": "www.example.com", "type": "A", "content": "8.8.8.8", "comment": ""},
    ]
    _, mutations = _cf_stub(prov, monkeypatch, records)

    changes = await prov.sync(ipv4="8.8.8.8", ipv6=None)
    assert changes == [], "收编不是解析变更"
    assert [m[0] for m in mutations] == ["PUT"], mutations
    assert mutations[0][2]["comment"] == "ddns"


@pytest.mark.asyncio
async def test_cloudflare_never_queries_an_unselected_family(monkeypatch):
    prov = sync.CloudflareProvider(
        {"domain": "example.com", "names": ["www"],
         "api_token": "tok", "proxied": False, "comment": "ddns", "types": ["A"]}
    )
    seen, mutations = _cf_stub(prov, monkeypatch, [])

    await prov.sync(ipv4="8.8.8.8", ipv6="::1")
    assert [p["type"] for p in seen] == ["A"], "只勾 A 就不该碰 AAAA"
    assert len(mutations) == 1


@pytest.mark.asyncio
async def test_cloudflare_skips_a_family_with_no_address(monkeypatch):
    # 这轮没探到 IPv6 → AAAA 完全不动（不查、不删）
    prov = sync.CloudflareProvider(
        {"domain": "example.com", "names": ["www"],
         "api_token": "tok", "proxied": False, "comment": "ddns", "types": ["A", "AAAA"]}
    )
    seen, mutations = _cf_stub(prov, monkeypatch, [])

    await prov.sync(ipv4="8.8.8.8", ipv6=None)
    assert [p["type"] for p in seen] == ["A"]
    assert len(mutations) == 1


# ── aliyun provider ───────────────────────────────────────────────────────


class _AliyunReq:
    """Stand-in for the SDK request objects: records the set_* calls."""

    def __init__(self):
        self.fields: dict[str, Any] = {}

    def set_DomainName(self, v): self.fields["DomainName"] = v
    def set_PageSize(self, v): self.fields["PageSize"] = v
    def set_SubDomain(self, v): self.fields["SubDomain"] = v
    def set_RecordId(self, v): self.fields["RecordId"] = v
    def set_RR(self, v): self.fields["RR"] = v
    def set_Type(self, v): self.fields["Type"] = v
    def set_Value(self, v): self.fields["Value"] = v
    def set_Remark(self, v): self.fields["Remark"] = v
    def set_Lang(self, v): self.fields["Lang"] = v


def _install_fake_alidns(monkeypatch):
    """让 SDK 的 import 面解析到 :class:`_AliyunReq`；``_build_client`` 与
    ``_do`` 另外打桩，所以 aliyunsdkcore 不会真的跑。"""

    def _inner(name):
        m = types.ModuleType(name)
        setattr(m, name.rsplit(".", 1)[-1], _AliyunReq)
        return m

    pkg = types.ModuleType("aliyunsdkalidns.request.v20150109")
    for cls in (
        "AddDomainRecordRequest",
        "DescribeSubDomainRecordsRequest",
        "UpdateDomainRecordRequest",
        "UpdateDomainRecordRemarkRequest",
    ):
        setattr(pkg, cls, _inner(f"aliyunsdkalidns.request.v20150109.{cls}"))

    for name, mod in {
        "aliyunsdkalidns": types.ModuleType("aliyunsdkalidns"),
        "aliyunsdkalidns.request": types.ModuleType("aliyunsdkalidns.request"),
        "aliyunsdkalidns.request.v20150109": pkg,
    }.items():
        monkeypatch.setitem(sys.modules, name, mod)


def _aliyun_stub(prov, monkeypatch, by_subdomain):
    """``by_subdomain``: {子域名全称: [记录]}；按 DescribeSubDomainRecords 的
    SubDomain/Type 参数过滤，模拟「按名字查一条」。"""
    calls: list[dict] = []

    def fake_do(client, request):
        fields = request.fields
        calls.append(fields)
        if "SubDomain" in fields:
            rows = by_subdomain.get(fields["SubDomain"], [])
            rows = [r for r in rows if r.get("Type") == fields.get("Type")]
            return {"DomainRecords": {"Record": rows}}
        if "Value" in fields:
            return {"RecordId": "900"}
        return {}

    monkeypatch.setattr(prov, "_build_client", lambda cfg: object(), raising=False)
    monkeypatch.setattr(prov, "_do", fake_do)
    return calls


def _aliyun_prov(**extra):
    cfg = {"domain": "example.com", "names": ["@", "www"],
           "access_key_id": "id", "access_key_secret": "sec",
           "region_id": "cn-hangzhou", "comment": "ddns", "types": ["A"]}
    cfg.update(extra)
    return sync.AliyunProvider(cfg)


@pytest.mark.asyncio
async def test_aliyun_does_not_write_when_ip_is_unchanged(monkeypatch):
    # IP 没变 → 一个写请求都不该有（只有两条查询）。
    _install_fake_alidns(monkeypatch)
    prov = _aliyun_prov()
    calls = _aliyun_stub(prov, monkeypatch, {
        "example.com": [{"RecordId": "100", "RR": "@", "Type": "A",
                         "Value": "1.1.1.1", "Remark": "ddns"}],
        "www.example.com": [{"RecordId": "200", "RR": "www", "Type": "A",
                               "Value": "1.1.1.1", "Remark": "ddns"}],
    })

    changes = await prov.sync(ipv4="1.1.1.1", ipv6=None)
    assert changes == [], changes
    assert [c.get("SubDomain") for c in calls] == ["example.com", "www.example.com"]
    assert not any("Value" in c or "Remark" in c for c in calls)


@pytest.mark.asyncio
async def test_aliyun_updates_only_the_stale_subdomain(monkeypatch):
    _install_fake_alidns(monkeypatch)
    prov = _aliyun_prov()
    calls = _aliyun_stub(prov, monkeypatch, {
        "example.com": [{"RecordId": "100", "RR": "@", "Type": "A",
                         "Value": "1.1.1.1", "Remark": "ddns"}],
        "www.example.com": [{"RecordId": "200", "RR": "www", "Type": "A",
                               "Value": "9.9.9.9", "Remark": "ddns"}],
    })

    changes = await prov.sync(ipv4="1.1.1.1", ipv6=None)
    assert [(c["action"], c["record"]) for c in changes] == [("updated", "www")]
    writes = [c for c in calls if "Value" in c]
    assert [w["RecordId"] for w in writes] == ["200"]


@pytest.mark.asyncio
async def test_aliyun_ignores_records_with_another_remark(monkeypatch):
    # 备注名不相等就不是我们的：不动它，另建一条自己的。
    _install_fake_alidns(monkeypatch)
    prov = _aliyun_prov(names=["www"])
    calls = _aliyun_stub(prov, monkeypatch, {
        "www.example.com": [{"RecordId": "200", "RR": "www", "Type": "A",
                               "Value": "9.9.9.9", "Remark": "someone-else"}],
    })

    changes = await prov.sync(ipv4="8.8.8.8", ipv6=None)
    assert [(c["action"], c["record"]) for c in changes] == [("added", "www")]
    assert not any(c.get("RecordId") == "200" for c in calls)


@pytest.mark.asyncio
async def test_aliyun_add_sets_remark_once(monkeypatch):
    # 新记录没有备注名 → Add 之后补一次。
    _install_fake_alidns(monkeypatch)
    prov = _aliyun_prov(names=["api"])
    calls = _aliyun_stub(prov, monkeypatch, {})

    changes = await prov.sync(ipv4="8.8.8.8", ipv6=None)
    assert [(c["action"], c["record"]) for c in changes] == [("added", "api")]
    adds = [c for c in calls if "Value" in c]
    remarks = [c for c in calls if "Remark" in c]
    assert len(adds) == 1 and adds[0]["RR"] == "api"
    assert len(remarks) == 1 and remarks[0]["RecordId"] == "900"
    assert remarks[0]["Remark"] == "ddns"


@pytest.mark.asyncio
async def test_aliyun_never_adds_when_identical_record_exists(monkeypatch):
    # 值已经对了但没备注名 → 只补备注名，绝不 Add（会被判 DomainRecordDuplicate）。
    _install_fake_alidns(monkeypatch)
    prov = _aliyun_prov(names=["www"])
    calls = _aliyun_stub(prov, monkeypatch, {
        "www.example.com": [{"RecordId": "100", "RR": "www", "Type": "A",
                               "Value": "8.8.8.8", "Remark": None}],
    })

    changes = await prov.sync(ipv4="8.8.8.8", ipv6=None)
    assert changes == [], "收编同值记录不是解析变更"
    assert not any("Value" in c for c in calls)
    remarks = [c for c in calls if "Remark" in c]
    assert len(remarks) == 1 and remarks[0]["RecordId"] == "100"


@pytest.mark.asyncio
async def test_aliyun_refreshes_remark_when_comment_changed(monkeypatch):
    # 值本来就对，只有备注名要更新 → 不是解析变更，但备注要刷。
    _install_fake_alidns(monkeypatch)
    prov = _aliyun_prov(names=["www"], comment="newmark")
    calls = _aliyun_stub(prov, monkeypatch, {
        "www.example.com": [{"RecordId": "100", "RR": "www", "Type": "A",
                               "Value": "8.8.8.8", "Remark": "oldmark"}],
    })

    changes = await prov.sync(ipv4="8.8.8.8", ipv6=None)
    assert changes == []
    assert not any("Value" in c for c in calls), "值没变就不该写值"
    remarks = [c for c in calls if "Remark" in c]
    assert len(remarks) == 1 and remarks[0]["Remark"] == "newmark"


@pytest.mark.asyncio
async def test_aliyun_types_a_only_never_queries_or_writes_aaaa(monkeypatch):
    _install_fake_alidns(monkeypatch)
    prov = _aliyun_prov(names=["www"], types=["A"])
    calls = _aliyun_stub(prov, monkeypatch, {
        "www.example.com": [{"RecordId": "100", "RR": "www", "Type": "A",
                               "Value": "9.9.9.9", "Remark": "ddns"}],
    })

    changes = await prov.sync(ipv4="8.8.8.8", ipv6="::1")
    assert [(c["action"], c["type"]) for c in changes] == [("updated", "A")]
    assert all(c.get("Type") in (None, "A") for c in calls), calls


@pytest.mark.asyncio
async def test_aliyun_takeover_mode_claims_existing_record(monkeypatch):
    # 备注留空 = 接管模式：该子域上已有记录都算我们的，改值但不打标记。
    _install_fake_alidns(monkeypatch)
    prov = _aliyun_prov(names=["www"], comment="")
    calls = _aliyun_stub(prov, monkeypatch, {
        "www.example.com": [{"RecordId": "100", "RR": "www", "Type": "A",
                               "Value": "9.9.9.9", "Remark": None}],
    })

    changes = await prov.sync(ipv4="8.8.8.8", ipv6=None)
    assert [(c["action"], c["record"]) for c in changes] == [("updated", "www")]
    assert not any("Remark" in c for c in calls), "接管模式不写备注名"


# ── scheduler + two-level service (sqlite) ───────────────────────────────


@pytest_asyncio.fixture
async def db():
    await Tortoise.init(
        config={
            "connections": {"user_platform": "sqlite://:memory:"},
            "apps": {"user_platform": {
                "models": ["user_platform.models_ddns"], "default_connection": "user_platform",
            }},
        },
        use_tz=False,
        _enable_global_fallback=True,
    )
    await Tortoise.generate_schemas()
    try:
        yield
    finally:
        await Tortoise.close_connections()


def _stub_run_record(monkeypatch, ran: list[str]):
    async def fake_record(record):
        ran.append(str(record.id))
        return {"ok": True, "last_status": "ok", "last_changes": []}

    monkeypatch.setattr(sync, "run_record", fake_record)


UID = "00000000-0000-0000-0000-000000000001"


async def _make_provider(**kw) -> str:
    row = await svc.create_provider(
        UID, name=kw.get("name", "acct"), provider=kw.get("provider", "cloudflare"),
        config=_cred(kw.get("provider", "cloudflare")), enabled=kw.get("enabled", True),
    )
    return row["id"]


async def _make_record(provider_id: str, **kw) -> str:
    row = await svc.create_record(
        UID, provider_id=provider_id, name=kw.get("name", "r"),
        ip_source=kw.get("ip_source", "server"), node_id=kw.get("node_id"),
        proxy=kw.get("proxy"), config=_target("cloudflare"),
        interval_seconds=kw.get("interval_seconds", 120), enabled=kw.get("enabled", True),
    )
    return row["id"]


@pytest.mark.asyncio
async def test_scheduler_skips_not_due(db, monkeypatch):
    from datetime import datetime, timezone

    from user_platform.ddns_scheduler import DdnsScheduler
    from user_platform.models_ddns import DdnsRecord

    pid = await _make_provider()
    await _make_record(pid)
    # Just-synced with a 1h interval → not due.
    await DdnsRecord.filter(provider_id=pid).update(
        interval_seconds=3600, last_sync_at=datetime.now(timezone.utc).replace(tzinfo=None),
    )
    ran: list[str] = []
    _stub_run_record(monkeypatch, ran)
    await DdnsScheduler().tick()
    assert ran == [], "a record synced 1s ago with a 1h interval must be skipped"


@pytest.mark.asyncio
async def test_scheduler_runs_due_and_disabled(db, monkeypatch):
    from user_platform.ddns_scheduler import DdnsScheduler

    pid = await _make_provider()
    due = await _make_record(pid, name="due", interval_seconds=60)
    await _make_record(pid, name="off", interval_seconds=60, enabled=False)
    ran: list[str] = []
    _stub_run_record(monkeypatch, ran)
    await DdnsScheduler().tick()
    assert ran == [due], "only the enabled, due record runs"


@pytest.mark.asyncio
async def test_scheduler_skips_disabled_provider(db, monkeypatch):
    """A record under a disabled profile is skipped, never run (no failure spam)."""
    from user_platform.ddns_scheduler import DdnsScheduler
    from user_platform.models_ddns import DdnsProvider

    pid = await _make_provider()
    await _make_record(pid, interval_seconds=60)
    await DdnsProvider.filter(id=pid).update(enabled=False)
    ran: list[str] = []
    _stub_run_record(monkeypatch, ran)
    await DdnsScheduler().tick()
    assert ran == [], "records under a disabled provider must not run"


@pytest.mark.asyncio
async def test_record_denormalizes_provider_kind(db):
    """create_record copies the profile's kind onto the record (display) and
    refuses an unknown / disabled provider."""
    pid = await _make_provider(provider="aliyun")
    row = await svc.create_record(
        UID, provider_id=pid, name="r", ip_source="server",
        config={"domain": "example.com", "names": ["@"]},
    )
    assert row["provider"] == "aliyun"
    # aliyun records never keep cloudflare write options.
    assert "proxied" not in row["config"] and "api_token" not in row["config"]

    with pytest.raises(svc.DdnsServiceError):
        await svc.create_record(
            UID, provider_id="33333333-3333-3333-3333-333333333333", name="x",
            ip_source="server", config={"domain": "e.com", "names": ["@"]},
        )


@pytest.mark.asyncio
async def test_effective_config_merges_credentials_and_targets(db):
    """The sync blob = profile credentials + record targets, spliced."""
    pid = await _make_provider(provider="aliyun")
    rid = await _make_record(pid)
    from user_platform.models_ddns import DdnsRecord

    row = await DdnsRecord.get(id=rid)
    merged = await svc.effective_config(row)
    assert merged["access_key_id"] == "id" and merged["access_key_secret"] == "sec"
    assert merged["region_id"] == "cn-hangzhou"
    assert merged["domain"] == "example.com" and merged["names"] == ["@"]


@pytest.mark.asyncio
async def test_delete_provider_blocked_by_records(db):
    pid = await _make_provider()
    await _make_record(pid)
    with pytest.raises(svc.DdnsServiceError) as exc:
        await svc.delete_provider(UID, pid)
    assert exc.value.code == "in_use"
    # After the record is gone, the profile deletes.
    rows = await svc.list_records(UID, provider_id=pid)
    await svc.delete_record(UID, rows[0]["id"])
    assert (await svc.delete_provider(UID, pid))["deleted"] is True


@pytest.mark.asyncio
async def test_update_provider_roundtrips_plain_secret(db):
    """Credentials are returned and stored as given (no masking)."""
    pid = await _make_provider(provider="cloudflare")
    shown = (await svc.get_provider(UID, pid))["config"]["api_token"]
    assert shown == "tok"
    updated = await svc.update_provider(UID, pid, config={"api_token": "tok2"})
    assert updated["config"]["api_token"] == "tok2"

    from user_platform.models_ddns import DdnsProvider

    stored = await DdnsProvider.get(id=pid)
    assert stored.config["api_token"] == "tok2"


# ── pre-release schema reshape migration ──────────────────────────────────


class _MigrateConn:
    """Fake Tortoise connection scripting the information_schema answers."""

    def __init__(self, columns: list[dict], count: int = 0):
        self._columns = columns
        self._count = count
        self.scripts: list[str] = []

    async def execute_query_dict(self, sql, values=None):
        if "information_schema" in sql:
            return self._columns
        if "COUNT(*)" in sql:
            return [{"n": self._count}]
        return []

    async def execute_script(self, sql):
        self.scripts.append(sql)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "columns,expect_drop",
    [
        ([], False),  # fresh database: nothing to do
        ([{"column_name": "provider_id"}, {"column_name": "config"}], False),  # new shape
        ([{"column_name": "provider"}, {"column_name": "config"}], True),  # old shape
    ],
)
async def test_ddns_reshape_migration(monkeypatch, columns, expect_drop):
    from tortoise import Tortoise

    from user_platform.database import _migrate_ddns_two_level

    conn = _MigrateConn(columns, count=2 if expect_drop else 0)
    monkeypatch.setattr(Tortoise, "get_connection", lambda _name: conn)
    await _migrate_ddns_two_level()
    drops = [s for s in conn.scripts if "DROP TABLE" in s]
    assert bool(drops) is expect_drop
    if expect_drop:
        assert "mc_ddns_records" in drops[0]


# ── 通知归属：DDNS 是运维资源，只走平台桶（系统通知）─────────────────────────


@pytest.mark.asyncio
async def test_ddns_notification_emits_platform_bucket_only(monkeypatch):
    """ddns.changed / ddns.failed 只发 owner_type='platform' 一条。

    个人收件箱不再接收 DDNS 事件（配置面归设置页运维分组的「系统通知」）。
    """
    from user_platform import notify_core

    calls: list[dict] = []

    async def fake_emit(event_type, **kwargs):
        calls.append({"event_type": event_type, **kwargs})

    monkeypatch.setattr(notify_core, "emit_notification", fake_emit)

    class _Record:
        id = "r1"
        user_id = UID

    await sync._emit(
        "ddns.failed", _Record(),
        severity="error", title="DDNS 同步失败", message="x",
        params={"record_id": "r1"}, dedupe="ddns-failed:r1",
    )

    assert [c["event_type"] for c in calls] == ["ddns.failed"]
    assert calls[0]["owner_type"] == "platform"
    assert calls[0].get("owner_id") in (None, ""), "平台桶不应携带 user owner_id"
