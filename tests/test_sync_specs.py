"""script/sync_specs.py 的映射与对账逻辑（纯函数层）。

生产渠道名（ch-15 / qoder …）与 spec 文件名不是一一对应，映射错了会把 A 渠道的
源码推进 B 渠道 —— 这是最贵的一类错误，所以映射判定单独上锁。
"""

import importlib.util
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "script" / "sync_specs.py"
if not SCRIPT.exists():
    pytest.skip("sync_specs.py not present", allow_module_level=True)

_spec = importlib.util.spec_from_file_location("sync_specs_under_test", SCRIPT)
assert _spec and _spec.loader
sync = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(sync)


# ---------------------------------------------------------------- 类名提取

def test_class_name_extraction_prefers_last_channel_class():
    src = (
        "class _Helper:\n    pass\n"
        "class DemoChannel:\n    pass\n"
    )
    assert sync._CLS_RE.findall(src)[-1] == "DemoChannel"


def test_official_recognition_covers_underscore_file_names(monkeypatch):
    """registry 的 provider id 用连字符、spec 文件名用下划线时，官方判定不能漏。

    `agy-cli` / `agy-tui` 是 registry 里 `community: true` 的官方包，文件名却是
    `agy_cli_code_channel.py` / `agy_tui_code_channel.py`。旧映射只把
    provider id 原样与 spec 短名比，会错判成三方，导致 `--official-only` 跳过它们。
    """
    registry = {
        "@magpie-community/opencode-agy-cli-auth": {"providers": ["agy-cli"], "community": True},
        "@magpie-community/opencode-agy-tui-auth": {"providers": ["agy-tui"], "community": True},
    }
    monkeypatch.setattr(sync, "local_specs", lambda: {
        "agy_cli_code_channel.py": {}, "agy_tui_code_channel.py": {},
    })

    def fake_fetch(_state=None):
        return registry, "", "test"

    monkeypatch.setattr("magpie_upstream_watch.fetch_registry", fake_fetch, raising=False)
    sync._REGISTRY_COMMUNITY.clear()
    assert sync.registry_community_by_spec()["agy_cli_code_channel.py"] is True
    assert sync.registry_community_by_spec()["agy_tui_code_channel.py"] is True
    assert sync.is_official("agy_cli_code_channel.py") is True


def test_class_regex_ignores_non_channel_classes():
    src = "class FooBar:\n    pass\nclass BazChannel:\n    pass\n"
    assert sync._CLS_RE.findall(src) == ["BazChannel"]


# ---------------------------------------------------------------- 映射发现

@pytest.fixture()
def fake_world(monkeypatch, tmp_path):
    """spec 目录 + 生产渠道都换成假数据，不触网。"""
    specs = tmp_path / "channels"
    specs.mkdir()
    (specs / "alpha_code_channel.py").write_text("class AlphaChannel:\n    pass\n", encoding="utf-8")
    (specs / "beta_code_channel.py").write_text("class BetaChannel:\n    pass\n", encoding="utf-8")
    (specs / "gamma_code_channel.py").write_text("class GammaChannel:\n    pass\n", encoding="utf-8")
    (specs / "dup_one.py").write_text("class DupChannel:\n    pass\n", encoding="utf-8")
    (specs / "dup_two.py").write_text("class DupChannel:\n    pass\n", encoding="utf-8")

    monkeypatch.setattr(sync.ds, "SPEC_DIR", str(specs))
    monkeypatch.setattr(sync, "MAP_PATH", str(tmp_path / ".deploy-map.json"))

    def alpha_src():
        return (specs / "alpha_code_channel.py").read_text(encoding="utf-8")

    def behind_beta():
        return "class BetaChannel:\n    # 生产上是旧版本\n    pass\n"

    def ambiguous():
        return "class DupChannel:\n    pass\n"

    def unknown():
        return "class NobodyChannel:\n    pass\n"

    return {"specs": specs, "alpha": alpha_src, "behind_beta": behind_beta,
            "ambiguous": ambiguous, "unknown": unknown}


def test_discover_matches_by_exact_sha(fake_world, monkeypatch):
    src = fake_world["alpha"]()
    monkeypatch.setattr(sync, "prod_code_channels", lambda url, key: {"prod-a": "Alpha"})
    monkeypatch.setattr(sync, "fetch_all", lambda url, key, names: {
        "prod-a": {"sha": sync.ds.sha16(src), "cls": "AlphaChannel", "bytes": 10, "enabled": True}})
    mapping, ambiguous, _ = sync.discover("u", "k")
    assert mapping["prod-a"]["spec"] == "alpha_code_channel.py"
    assert mapping["prod-a"]["by"] == "sha"
    assert mapping["prod-a"]["label"] == "Alpha"
    assert ambiguous == []


def test_discover_falls_back_to_unique_class_name(fake_world, monkeypatch):
    monkeypatch.setattr(sync, "prod_code_channels", lambda url, key: {"prod-b": "Beta"})
    monkeypatch.setattr(sync, "fetch_all", lambda url, key, names: {
        "prod-b": {"sha": "deadbeefdeadbeef", "cls": "BetaChannel", "bytes": 10, "enabled": True}})
    mapping, ambiguous, _ = sync.discover("u", "k")
    assert mapping["prod-b"]["spec"] == "beta_code_channel.py"
    assert mapping["prod-b"]["by"] == "class"


def test_discover_reports_ambiguous_class(fake_world, monkeypatch):
    monkeypatch.setattr(sync, "prod_code_channels", lambda url, key: {"prod-c": "Dup"})
    monkeypatch.setattr(sync, "fetch_all", lambda url, key, names: {
        "prod-c": {"sha": "0badc0de0badc0de", "cls": "DupChannel", "bytes": 10, "enabled": True}})
    mapping, ambiguous, _ = sync.discover("u", "k")
    assert "prod-c" not in mapping
    assert ambiguous and ambiguous[0]["channel"] == "prod-c"
    assert sorted(ambiguous[0]["candidates"]) == ["dup_one.py", "dup_two.py"]


def test_discover_ignores_channel_without_local_spec(fake_world, monkeypatch):
    monkeypatch.setattr(sync, "prod_code_channels", lambda url, key: {"prod-x": "X"})
    monkeypatch.setattr(sync, "fetch_all", lambda url, key, names: {
        "prod-x": {"sha": "ffffffffffffffff", "cls": "NobodyChannel", "bytes": 10, "enabled": True}})
    mapping, ambiguous, _ = sync.discover("u", "k")
    assert mapping == {} and ambiguous == []


def test_discover_respects_manual_entries(fake_world, monkeypatch):
    sync.save_map({"prod-m": {"spec": "beta_code_channel.py", "by": "manual", "manual": True}})
    monkeypatch.setattr(sync, "prod_code_channels", lambda url, key: {"prod-m": "M"})
    monkeypatch.setattr(sync, "fetch_all", lambda url, key, names: {
        "prod-m": {"sha": sync.ds.sha16(fake_world["alpha"]()), "cls": "AlphaChannel",
                   "bytes": 10, "enabled": True}})
    mapping, _, _ = sync.discover("u", "k")
    # 手工映射优先，不被哈希匹配覆盖
    assert mapping["prod-m"]["spec"] == "beta_code_channel.py"


def test_discover_lists_local_specs_without_channel(fake_world, monkeypatch):
    monkeypatch.setattr(sync, "prod_code_channels", lambda url, key: {"prod-a": "Alpha"})
    monkeypatch.setattr(sync, "fetch_all", lambda url, key, names: {
        "prod-a": {"sha": sync.ds.sha16(fake_world["alpha"]()), "cls": "AlphaChannel",
                   "bytes": 10, "enabled": True}})
    _, _, unmatched = sync.discover("u", "k")
    assert "gamma_code_channel.py" in unmatched
    assert "alpha_code_channel.py" not in unmatched


# ---------------------------------------------------------------- map 文件

def test_map_roundtrip(tmp_path, monkeypatch):
    monkeypatch.setattr(sync, "MAP_PATH", str(tmp_path / "m.json"))
    assert sync.load_map() == {}
    sync.save_map({"ch-1": {"spec": "x.py", "by": "sha"}})
    assert sync.load_map()["ch-1"]["spec"] == "x.py"
    assert json.loads(Path(sync.MAP_PATH).read_text(encoding="utf-8"))["ch-1"]["by"] == "sha"


# ---------------------------------------------------------------- 状态判定

def test_status_marks_behind_and_same(fake_world, monkeypatch):
    monkeypatch.setattr(sync, "prod_code_channels",
                        lambda url, key: {"ch-a": "Alpha 渠道", "ch-b": "Beta 渠道"})
    specs = sync.local_specs()
    alpha, beta = specs["alpha_code_channel.py"], specs["beta_code_channel.py"]
    monkeypatch.setattr(sync, "fetch_all", lambda url, key, names: {
        "ch-a": {"sha": alpha["sha"], "cls": "AlphaChannel", "bytes": 10, "enabled": True},
        "ch-b": {"sha": "0000000000000000", "cls": "BetaChannel", "bytes": 10, "enabled": False},
    })
    rows, _ = sync.status_rows("u", "k", {
        "ch-a": {"spec": "alpha_code_channel.py", "by": "sha"},
        "ch-b": {"spec": "beta_code_channel.py", "by": "class"},
    })
    by = {r["channel"]: r for r in rows}
    assert by["ch-a"]["state"] == "same"
    assert by["ch-b"]["state"] == "behind"
    assert by["ch-b"]["enabled"] is False
    assert by["ch-a"]["name"] == "Alpha 渠道"


def test_status_flags_unreadable_channel(fake_world, monkeypatch):
    monkeypatch.setattr(sync, "prod_code_channels", lambda url, key: {"ch-z": "Zeta"})
    monkeypatch.setattr(sync, "fetch_all", lambda url, key, names: {})
    rows, _ = sync.status_rows("u", "k", {"ch-z": {"spec": "alpha_code_channel.py", "by": "sha"}})
    assert rows[0]["state"] == "unreadable"


# ---------------------------------------------------------------- 下发

def test_apply_skips_channels_already_in_sync(fake_world, monkeypatch):
    calls = []
    monkeypatch.setattr(sync.ds, "api", lambda *a, **k: calls.append(a) or (200, {}))
    rows = [{"channel": "ch-a", "spec": "alpha_code_channel.py", "state": "same"}]
    results, code = sync.apply_rows("u", "k", {}, rows, dry_run=False)
    assert results == [] and code == 0 and calls == []


def test_apply_dry_run_never_calls_api(fake_world, monkeypatch):
    calls = []
    monkeypatch.setattr(sync.ds, "api", lambda *a, **k: calls.append(a) or (200, {}))
    rows = [{"channel": "ch-a", "spec": "alpha_code_channel.py", "state": "behind",
             "local_sha": "aaa", "remote_sha": "bbb"}]
    results, code = sync.apply_rows("u", "k", {}, rows, dry_run=True)
    assert results[0]["dry_run"] is True and code == 0 and calls == []


def test_apply_reports_missing_spec_file(fake_world, monkeypatch):
    rows = [{"channel": "ch-a", "spec": "nope.py", "state": "behind"}]
    results, code = sync.apply_rows("u", "k", {}, rows, dry_run=False)
    assert results[0]["ok"] is False and code == 2


# ---------------------------------------------------------------- 未添加清单

def test_spec_label_from_docstring(tmp_path):
    f = tmp_path / "x_code_channel.py"
    f.write_text('"""agy-cli（Antigravity 本地 CLI）代码渠道 spec。\n更多说明\n"""\n', encoding="utf-8")
    assert sync.spec_label(str(f)) == "agy-cli"


def test_spec_label_strips_trailing_kind_words(tmp_path):
    for raw, want in [
        ('"""Cursor 订阅代码渠道 spec。\n"""', "Cursor"),
        ('"""ZenMux 渠道 —— chat 协议 + 两步流\n"""', "ZenMux"),
        ('"""设备码授权代码渠道样例 —— 演示\n"""', "设备码授权"),
    ]:
        f = tmp_path / "y.py"
        f.write_text(raw, encoding="utf-8")
        assert sync.spec_label(str(f)) == want


def test_spec_label_falls_back_to_filename(tmp_path):
    f = tmp_path / "no_docstring.py"
    f.write_text("x = 1\n", encoding="utf-8")
    assert sync.spec_label(str(f)) == "no_docstring.py"


def test_missing_specs_excludes_mapped(fake_world, monkeypatch):
    monkeypatch.setattr(sync, "MAP_PATH", str(fake_world["specs"] / ".map.json"))
    mapping = {"prod-a": {"spec": "alpha_code_channel.py", "by": "sha"}}
    rows = sync.missing_specs(mapping)
    names = {r["spec"] for r in rows}
    assert "alpha_code_channel.py" not in names
    assert "beta_code_channel.py" in names
    # 按展示名排序
    assert [r["name"] for r in rows] == sorted(r["name"] for r in rows)


def test_apply_blocks_missing_local_dep_by_default(fake_world, monkeypatch):
    """本地缺模块时默认拦下，并提示可以显式放行。"""
    calls = []
    monkeypatch.setattr(sync.ds, "api", lambda *a, **k: calls.append(a) or (200, {}))
    monkeypatch.setattr(sync.ds, "compile_spec",
                        lambda p, n: (_ for _ in ()).throw(SystemExit("No module named 'curl_cffi'")))
    monkeypatch.setattr(sync, "fetch_code",
                        lambda url, key, name: {"code": "import curl_cffi\n"})
    rows = [{"channel": "ch-a", "name": "A", "spec": "alpha_code_channel.py", "state": "behind"}]
    results, code = sync.apply_rows("u", "k", {}, rows, dry_run=False)
    assert results[0]["ok"] is False
    assert "allow-missing-local-deps" in results[0]["error"]
    assert code == 2 and calls == []


def test_apply_allows_missing_dep_when_remote_already_uses_it(fake_world, monkeypatch):
    puts = []
    monkeypatch.setattr(sync.ds, "compile_spec",
                        lambda p, n: (_ for _ in ()).throw(SystemExit("No module named 'curl_cffi'")))
    monkeypatch.setattr(sync, "fetch_code",
                        lambda url, key, name: {"code": "import curl_cffi\n"})

    def fake_api(url, key, method, path, payload=None):
        if method == "PUT":
            puts.append(payload["code"])
            return 200, {"ok": True}
        return 200, {"code": puts[-1] if puts else ""}

    monkeypatch.setattr(sync.ds, "api", fake_api)
    rows = [{"channel": "ch-a", "name": "A", "spec": "alpha_code_channel.py", "state": "behind"}]
    results, code = sync.apply_rows("u", "k", {}, rows, dry_run=False,
                                    allow_missing_local_deps=True)
    assert results[0]["ok"] is True
    assert results[0]["note"].startswith("本地缺依赖")
    assert puts and code == 0


def test_apply_does_not_allow_dep_remote_never_used(fake_world, monkeypatch):
    """生产那版没有 import 这个模块时，即使给了放行开关也不发（可能是坏代码）。"""
    calls = []
    monkeypatch.setattr(sync.ds, "api", lambda *a, **k: calls.append(a) or (200, {}))
    monkeypatch.setattr(sync.ds, "compile_spec",
                        lambda p, n: (_ for _ in ()).throw(SystemExit("No module named 'ghost_mod'")))
    monkeypatch.setattr(sync, "fetch_code", lambda url, key, name: {"code": "import os\n"})
    rows = [{"channel": "ch-a", "name": "A", "spec": "alpha_code_channel.py", "state": "behind"}]
    results, code = sync.apply_rows("u", "k", {}, rows, dry_run=False,
                                    allow_missing_local_deps=True)
    assert results[0]["ok"] is False and code == 2 and calls == []
