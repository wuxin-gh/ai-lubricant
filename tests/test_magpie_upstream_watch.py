"""Magpie 巡检器：只产出「需要新增的 spec」与「需要更新的 spec」。

判定依据两条：本机 `specs/channels/` 有没有对应 spec；`docs/magpie-alignment.md` §4
登记的「本方对齐」版本与上游 npm 版本谁新。宿主/框架件、packages/ 目录不参与。
"""

import importlib.util
import json
from datetime import datetime, timezone, timedelta
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "script" / "magpie_upstream_watch.py"
if not SCRIPT.exists():
    pytest.skip("watch script not present", allow_module_level=True)

_spec = importlib.util.spec_from_file_location("magpie_upstream_watch_under_test", SCRIPT)
assert _spec and _spec.loader
watch = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(watch)

CST = timezone(timedelta(hours=8))


def _registry(*entries):
    """entries: (package, [provider ids])"""
    return {pkg: {"name": pkg, "kind": "", "providers": list(pids), "zh": ""}
            for pkg, pids in entries}


def _specs(*names):
    return {name: name + "_code_channel.py" for name in names}


# ------------------------------------------------------------------ 归一与解析

def test_spec_base_normalizes_file_and_doc_names():
    assert watch._spec_base("loomy_code_channel.py") == "loomy"
    assert watch._spec_base("joycode.py") == "joycode"
    assert watch._spec_base("qoderwork（qoder）") == "qoderwork"
    assert watch._spec_base("agy_cli_code_channel") == "agy-cli"
    assert watch._spec_base("cloudflare_workers_ai") == "cloudflare-workers-ai"


def test_load_aligned_takes_max_and_skips_undeclared(tmp_path):
    doc = tmp_path / "doc.md"
    doc.write_text(
        "| 渠道 spec | 本方对齐 | 上游最新 | 说明 |\n"
        "|---|---|---|---|\n"
        "| cursor_code_channel | 0.2.49 | 0.2.61 | 落后 |\n"
        "| zcode.py | 0.1.76 | 0.1.76 | 持平 |\n"
        "| zed_code_channel | 未声明 | 0.1.20 | 待核对 |\n"
        "| agy_cli_code_channel | 0.1.157 | 0.1.185 | 落后 |\n"
        "| agy_cli_code_channel | 0.1.157 → **0.1.204** | 0.1.204 | 已对齐 |\n",
        encoding="utf-8")
    got = watch.load_aligned(str(doc))
    assert got["cursor"] == (0, 2, 49)
    assert got["zcode"] == (0, 1, 76)
    assert "zed" not in got                     # 未声明 = 没有可比的基线
    assert got["agy-cli"] == (0, 1, 204)        # 多处登记取最大


def test_load_specs_from_dir(tmp_path):
    (tmp_path / "loomy_code_channel.py").write_text("", encoding="utf-8")
    (tmp_path / "joycode.py").write_text("", encoding="utf-8")
    (tmp_path / "__init__.py").write_text("", encoding="utf-8")
    specs = watch.load_specs(str(tmp_path))
    assert specs == {"loomy": "loomy_code_channel.py", "joycode": "joycode.py"}


def test_resolve_spec_alias_then_name_then_package():
    specs = _specs("qoderwork", "codebuddy", "loomy", "bailu", "kimiwork")
    assert watch.resolve_spec("qoder-cn", "@magpie-community/opencode-qoder-auth", specs) == "qoderwork"
    assert watch.resolve_spec("workbuddy", "@magpie-community/opencode-workbuddy-auth", specs) == "codebuddy"
    assert watch.resolve_spec("bailucode", "@magpie-community/opencode-bailucode-auth", specs) == "bailu"
    assert watch.resolve_spec("kimi-work", "@magpie-community/opencode-kimi-work-auth", specs) == "kimiwork"
    # 名字对不上时按包名后缀兜底
    assert watch.resolve_spec("loomy-alias", "@magpie-community/opencode-loomy-auth", specs) == "loomy"
    assert watch.resolve_spec("elevenlabs", "@magpie-community/opencode-elevenlabs-auth", specs) is None
    # meoo 的 spec 叫 meoo2api（移植自 meoo2api 项目），别当新渠道反复报
    assert watch.resolve_spec("meoo", "@magpie-community/opencode-meoo-auth",
                              _specs("meoo2api")) == "meoo2api"


# ------------------------------------------------------------------ 两份清单


def _no_pkg_dirs(monkeypatch):
    """build_items 的第三源 package_dirs_items 会拉 GitHub packages/ 目录。

    单测只验证前两源（registry providers + npm-only）的判定，联网会让结果随上游
    目录漂移（2026-12-16 实测：不打桩时真实目录让 4 条用例变红）。这里统一打空。
    """
    monkeypatch.setattr(watch, "package_dirs_items", lambda *a, **k: [])


def test_build_items_update_and_add(monkeypatch):
    registry = _registry(
        ("@magpie-community/opencode-loomy-auth", ["loomy"]),
        ("@magpie-community/opencode-joycode-auth", ["joycode"]),
        ("@magpie-community/opencode-cursor-auth", ["cursor"]),
        ("magpie-joyclaw-auth", ["joyclaw"]),
        ("magpie-providers-hub", ["hub-qiniu"]),
    )
    npm = {"@magpie-community/opencode-loomy-auth": "0.1.39",
           "@magpie-community/opencode-joycode-auth": "0.2.7",
           "@magpie-community/opencode-cursor-auth": "0.2.69",
           "magpie-joyclaw-auth": "0.1.2"}
    specs = _specs("loomy", "joycode", "cursor")
    aligned = {"loomy": (0, 1, 12), "joycode": (0, 2, 11), "cursor": None}

    _no_pkg_dirs(monkeypatch)
    need_add, need_update = watch.build_items(registry, npm, specs, aligned)

    # loomy 落后 → 需要更新；joycode 已与上游持平 → 不报
    assert [i["spec"] for i in need_update] == ["loomy"]
    assert need_update[0]["from"] == "0.1.12" and need_update[0]["to"] == "0.1.39"
    # cursor 在 aligns 里是 None（未登记）→ 不报；hub- 聚合渠道直接忽略
    assert "hub-qiniu" not in [i["provider"] for i in need_add]
    # joyclaw 本机没有 spec → 需要新增
    assert [i["provider"] for i in need_add] == ["joyclaw"]


def test_build_items_uses_package_alias(monkeypatch):
    """上游包改名（npm 旧名 404）时按新包名取版本，否则该渠道永远被跳过。"""
    registry = _registry(("@magpie-community/opencode-loomy-auth", ["loomy"]))
    npm = {"magpie-plugin-loomy-auth": "0.1.40"}
    _no_pkg_dirs(monkeypatch)
    need_add, need_update = watch.build_items(
        registry, npm, _specs("loomy"), {"loomy": (0, 1, 12)})
    assert need_add == []
    assert need_update and need_update[0]["to"] == "0.1.40"


def test_build_items_skips_unknown_baseline(monkeypatch):
    registry = _registry(("@magpie-community/opencode-zed-auth", ["zed"]))
    _no_pkg_dirs(monkeypatch)
    need_add, need_update = watch.build_items(
        registry, {"@magpie-community/opencode-zed-auth": "0.1.30"},
        _specs("zed"), {})  # zed 有 spec，但文档没登记基线
    assert need_add == [] and need_update == []


# ------------------------------------------------------------------ 渲染

def test_github_pkg_dir_derivation():
    assert watch._github_pkg_dir("@magpie-community/opencode-mistral-vibe-auth") == "packages/mistral-vibe"
    assert watch._github_pkg_dir("@magpie-community/opencode-qwen-token-plan-cookie-auth") == \
        "packages/qwen-token-plan-cookie"
    assert watch._github_pkg_dir("magpie-joyclaw-auth") is None


def test_fill_github_only_backfills_npm_less_packages(monkeypatch):
    """只在 GitHub 发布的包（elevenlabs / mistral-vibe / subq …）不能因为 npm 404 被静默跳过。"""
    registry = _registry(
        ("@magpie-community/opencode-elevenlabs-auth", ["elevenlabs"]),
        ("@magpie-community/opencode-loomy-auth", ["loomy"]),
        ("@magpie-community/agent-kilo", []),  # 宿主 agent 包：没有 providers，不该问
    )
    npm = {"@magpie-community/opencode-loomy-auth": "0.1.40"}
    seen = []

    def fake_version(package, timeout=15):
        seen.append(package)
        return {"@magpie-community/opencode-elevenlabs-auth": "0.1.2"}.get(package)

    monkeypatch.setattr(watch, "fetch_github_version", fake_version)
    got = watch.fill_github_only(registry, dict(npm))
    assert got["@magpie-community/opencode-elevenlabs-auth"] == "0.1.2"
    # npm 上已有版本的包不再多问一次（省 GitHub API 配额）
    assert "@magpie-community/opencode-loomy-auth" not in seen
    assert seen == ["@magpie-community/opencode-elevenlabs-auth"]


def test_build_items_dedupes_one_spec_shared_by_many_providers(monkeypatch):
    """qoder-auth 一家发布 5 个 provider，全映射到 qoderwork：只报一条，不报 5 条。"""
    registry = _registry((
        "@magpie-community/opencode-qoder-auth",
        ["qoder", "qoder-cn", "qoder-team", "qwenwork", "qwenwork-enterprise"],
    ))
    npm = {"@magpie-community/opencode-qoder-auth": "0.2.90"}
    _no_pkg_dirs(monkeypatch)
    need_add, need_update = watch.build_items(
        registry, npm, _specs("qoderwork"), {"qoderwork": (0, 2, 89)})
    assert [i["spec"] for i in need_update] == ["qoderwork"]
    assert need_update[0]["to"] == "0.2.90"


def test_render_report_lists_both_sections():
    report = watch.render_report(
        [{"provider": "joyclaw", "package": "magpie-joyclaw-auth", "version": "0.1.2"}],
        [{"spec": "loomy", "provider": "loomy",
          "package": "@magpie-community/opencode-loomy-auth",
          "from": "0.1.12", "to": "0.1.39"}],
        datetime(2026, 12, 4, 11, 17, tzinfo=CST))
    # 报告 2026-12-04 起按「官方 / 三方」分段（此前是一段「需要更新的 spec」）
    assert "【三方 需要更新（需确认）】1" in report
    assert "loomy 0.1.12 → 0.1.39" in report
    assert "【三方 需要新增（需确认）】1" in report
    assert "magpie-joyclaw-auth" in report
    assert "宿主" not in report and "packages/" not in report


def test_render_report_empty_case():
    report = watch.render_report([], [], datetime(2026, 12, 4, 11, 17, tzinfo=CST))
    assert "无需新增/更新" in report


def test_fetch_registry_prefers_github_over_stale_cdn(monkeypatch):
    """GitHub API 是权威源；CDN 会滞后十几个小时（实测 167 vs 168、缺 meoo）。"""
    stale = {"version": 1, "plugins": [{"package": "a", "providers": ["a"]}]}
    fresh = {"version": 2, "plugins": [
        {"package": "a", "providers": ["a"]},
        {"package": "subq-auth", "providers": ["subq"]},
    ]}
    import base64 as _b64
    import json as _json

    def fake_get(url, timeout=None):
        if "jsdelivr" in url:
            return _json.dumps(stale)
        payload = {"content": _b64.b64encode(_json.dumps(fresh).encode()).decode()}
        return _json.dumps(payload)

    monkeypatch.setattr(watch, "_get", fake_get)
    registry, version, source = watch.fetch_registry()
    assert "subq-auth" in registry and version == "2"
    assert source == "github"


def test_fetch_registry_falls_back_to_cache_when_github_fails(monkeypatch):
    """GitHub API 被限流时不能退回 CDN 旧副本：先用上次的权威缓存，并标明来源。

    2026-12-04 事故：18:30 的定时任务推到 need_add=0，而 GitHub 上的 meoo 早已在
    registry 里——当时 GitHub API 被前面几轮调用打到限流，脚本静默用了 CDN 的旧副本。
    """
    import json as _json

    stale_cdn = {"version": 1, "plugins": [{"package": "a", "providers": ["a"]}]}
    cached = {"a": {"providers": ["a"]}, "meoo": {"providers": ["meoo"]}}

    def fake_get(url, timeout=None):
        if "api.github.com" in url:
            raise RuntimeError("403 rate limited")
        return _json.dumps(stale_cdn)

    monkeypatch.setattr(watch, "_get", fake_get)
    registry, _version, source = watch.fetch_registry(
        {"registry": cached, "registry_version": "2"})
    assert source == "cache"
    assert "meoo" in registry          # 缓存里的新渠道没被 CDN 旧副本盖掉


def test_fetch_registry_falls_back_to_cdn_without_cache(monkeypatch):
    import json as _json

    cdn = {"version": 1, "plugins": [{"package": "a", "providers": ["a"]}]}

    def fake_get(url, timeout=None):
        if "api.github.com" in url:
            raise RuntimeError("timeout")
        return _json.dumps(cdn)

    monkeypatch.setattr(watch, "_get", fake_get)
    registry, _version, source = watch.fetch_registry(None)
    assert source == "jsdelivr" and "a" in registry


def test_fill_github_only_falls_back_to_cached_versions(monkeypatch):
    """GitHub 版本接口失败时用上次读到的版本，别让这批包里整批消失。"""
    registry = _registry(("@magpie-community/opencode-elevenlabs-auth", ["elevenlabs"]))
    monkeypatch.setattr(watch, "fetch_github_version", lambda package, timeout=15: None)
    cache = {"@magpie-community/opencode-elevenlabs-auth": "0.1.2"}
    npm = watch.fill_github_only(registry, {}, cache)
    assert npm["@magpie-community/opencode-elevenlabs-auth"] == "0.1.2"


def test_fetch_registry_keeps_old_two_tuple_api_out_of_main(monkeypatch):
    """主流程必须消费三元组（registry, version, source）——source 非 github 时报告要标注。"""
    import inspect

    src = inspect.getsource(watch.main)
    assert "registry_source" in src and "fetch_registry(state)" in src


# ---------------------------------------------------------------- 第三方社区插件（npm-only）

def test_npm_only_maps_by_explicit_table():
    specs = {"marvis": "marvis_code_channel.py", "foo": "foo.py"}
    assert watch.npm_only_spec_of("@jixing475/magpie-marvis", specs, {}) == "marvis"


def test_npm_only_maps_by_source_citation(tmp_path):
    specs = {"free_pi": "free_pi_code_channel.py", "other": "other.py"}
    sources = {"free_pi": "移植自 magpie-free-pi 0.1.5，见 README", "other": ""}
    assert watch.npm_only_spec_of("magpie-free-pi", specs, sources) == "free_pi"


def test_npm_only_refuses_guess_from_name():
    """名字变形不算数：认不出就返回 None，绝不把 A 包的版本套到 B 上。"""
    specs = {"loomy": "loomy_code_channel.py"}
    assert watch.npm_only_spec_of("magpie-loomy-auth", specs, {"loomy": ""}) is None


def test_npm_only_items_skips_other_authors_package():
    """magpie-loomy-auth 是另一位作者的实现，必须跳过（我们的基线是 0.1.40）。"""
    npm = {"magpie-loomy-auth": "0.3.3", "magpie-plugin-loomy-auth": "0.1.40"}
    aligned = {"loomy": (0, 1, 40)}
    specs = {"loomy": "loomy_code_channel.py"}
    assert watch.npm_only_items(npm, {}, specs, aligned, set()) == []


def test_npm_only_items_reports_when_newer():
    npm = {"magpie-free-pi": "0.1.6"}
    sources = {"free_pi": "移植自 magpie-free-pi 0.1.5"}
    specs = {"free_pi": "free_pi_code_channel.py"}
    items = watch.npm_only_items(npm, {}, specs, {}, set())
    assert len(items) == 1
    it = items[0]
    assert it["spec"] == "free_pi" and it["from"] == "0.1.5" and it["to"] == "0.1.6"
    assert it["source"] == "npm-only"


def test_npm_only_items_respects_seen_update_dedup():
    npm = {"magpie-free-pi": "0.1.6"}
    specs = {"free_pi": "free_pi_code_channel.py"}
    seen = {"free_pi"}
    assert watch.npm_only_items(npm, {}, specs, {"free_pi": (0, 1, 5)}, seen) == []


def test_source_baseline_reads_scoped_and_bare_names():
    sources = {"m": "对齐上游 magpie-marvis 0.3.2；另见 @jixing475/magpie-marvis@0.3.1"}
    assert watch._source_baseline("m", "@jixing475/magpie-marvis", sources) == (0, 3, 1)
    assert watch._source_baseline("m", "magpie-marvis", sources) == (0, 3, 2)
    assert watch._source_baseline("m", "not-there", sources) is None


def test_codex_aeon_resolves_to_chatgpt_dot():
    """chatgpt-dot-bridge 的 provider id 是 codex-aeon、包名也不带 opencode- 前缀，
    两条自动规则都认不出，只能靠显式别名（2026-12-10 新增渠道时踩到）。"""
    specs = {"chatgpt-dot": "chatgpt_dot_code_channel.py"}
    assert watch.resolve_spec("codex-aeon", "chatgpt-dot-bridge", specs) == "chatgpt-dot"


def test_npm_page_covers_full_result_set():
    """npm 搜索翻页上限必须覆盖真实结果集。

    2026-12-10 实测 `magpie` 这个查询有 735 条结果，原来写死 250（只取第一页）把后面
    186 个包全丢了——其中就有我们真正对齐的 `@jixing475/magpie-marvis`，于是 marvis
    的社区版本永远不进报告。
    """
    assert watch.NPM_PAGE >= 750


def test_fetch_npm_reads_every_page_up_to_the_cap(monkeypatch):
    """翻页要覆盖完整结果集（原来 NPM_PAGE=250 只取第一页，漏 186 个包）。"""
    pages = {}

    def fake_page(query, offset):
        pages[(query, offset)] = True
        return {"total": 600, "objects": [
            {"package": {"name": "magpie-%s-%d" % (query.replace(" ", "-"), offset),
                         "version": "1.0.0"}}]}

    monkeypatch.setattr(watch, "_npm_page", fake_page)
    monkeypatch.setattr(watch, "NPM_QUERIES", ["magpie"])
    found = watch.fetch_npm()
    assert ("magpie", 0) in pages
    assert ("magpie", 250) in pages
    assert ("magpie", 500) in pages          # total=600 → 取到第三页
    assert ("magpie", 750) not in pages      # 不越过 total
    assert len(found) == 3


def test_fetch_npm_survives_a_failing_page(monkeypatch):
    """单页失败不影响其它页（巡检不能因为一页抽风就整体报不出东西）。"""
    def fake_page(query, offset):
        if offset == 250:
            raise RuntimeError("boom")
        return {"total": 600, "objects": [
            {"package": {"name": "magpie-%d" % offset, "version": "1.0.0"}}]}

    monkeypatch.setattr(watch, "_npm_page", fake_page)
    monkeypatch.setattr(watch, "NPM_QUERIES", ["magpie"])
    found = watch.fetch_npm()
    assert "magpie-0" in found and "magpie-500" in found
    assert "magpie-250" not in found


# ---------------------------------------------------------------- 第三方社区插件（npm-only）

def test_npm_only_maps_by_explicit_table():
    specs = {"marvis": "marvis_code_channel.py", "foo": "foo.py"}
    assert watch.npm_only_spec_of("@jixing475/magpie-marvis", specs, {}) == "marvis"


def test_npm_only_maps_by_source_citation(tmp_path):
    specs = {"free_pi": "free_pi_code_channel.py", "other": "other.py"}
    sources = {"free_pi": "移植自 magpie-free-pi 0.1.5，见 README", "other": ""}
    assert watch.npm_only_spec_of("magpie-free-pi", specs, sources) == "free_pi"


def test_npm_only_refuses_guess_from_name():
    """名字变形不算数：认不出就返回 None，绝不把 A 包的版本套到 B 上。"""
    specs = {"loomy": "loomy_code_channel.py"}
    assert watch.npm_only_spec_of("magpie-loomy-auth", specs, {"loomy": ""}) is None


def test_npm_only_items_skips_other_authors_package():
    """magpie-loomy-auth 是另一位作者的实现，必须跳过（我们的基线是 0.1.40）。"""
    npm = {"magpie-loomy-auth": "0.3.3", "magpie-plugin-loomy-auth": "0.1.40"}
    aligned = {"loomy": (0, 1, 40)}
    specs = {"loomy": "loomy_code_channel.py"}
    assert watch.npm_only_items(npm, {}, specs, aligned, set()) == []


def test_npm_only_items_reports_when_newer():
    npm = {"magpie-free-pi": "0.1.6"}
    sources = {"free_pi": "移植自 magpie-free-pi 0.1.5"}
    specs = {"free_pi": "free_pi_code_channel.py"}
    items = watch.npm_only_items(npm, {}, specs, {}, set())
    assert len(items) == 1
    it = items[0]
    assert it["spec"] == "free_pi" and it["from"] == "0.1.5" and it["to"] == "0.1.6"
    assert it["source"] == "npm-only"


def test_npm_only_items_respects_seen_update_dedup():
    npm = {"magpie-free-pi": "0.1.6"}
    specs = {"free_pi": "free_pi_code_channel.py"}
    seen = {"free_pi"}
    assert watch.npm_only_items(npm, {}, specs, {"free_pi": (0, 1, 5)}, seen) == []


def test_source_baseline_reads_scoped_and_bare_names():
    sources = {"m": "对齐上游 magpie-marvis 0.3.2；另见 @jixing475/magpie-marvis@0.3.1"}
    assert watch._source_baseline("m", "@jixing475/magpie-marvis", sources) == (0, 3, 1)
    assert watch._source_baseline("m", "magpie-marvis", sources) == (0, 3, 2)
    assert watch._source_baseline("m", "not-there", sources) is None


def test_codex_aeon_resolves_to_chatgpt_dot():
    """chatgpt-dot-bridge 的 provider id 是 codex-aeon、包名也不带 opencode- 前缀，
    两条自动规则都认不出，只能靠显式别名（2026-12-10 新增渠道时踩到）。"""
    specs = {"chatgpt-dot": "chatgpt_dot_code_channel.py"}
    assert watch.resolve_spec("codex-aeon", "chatgpt-dot-bridge", specs) == "chatgpt-dot"


def test_npm_page_covers_full_result_set():
    """npm 搜索翻页上限必须覆盖真实结果集。

    2026-12-10 实测 `magpie` 这个查询有 735 条结果，原来写死 250（只取第一页）把后面
    186 个包全丢了——其中就有我们真正对齐的 `@jixing475/magpie-marvis`，于是 marvis
    的社区版本永远不进报告。
    """
    assert watch.NPM_PAGE >= 750


def test_fetch_github_tags_ignores_non_semver_tags(monkeypatch):
    """只认整条是 semver 的 tag。cloudbase-bridge 混着日期 tag `2026.11.27`，
    宽松取数会把它当成最新版本号（实测踩到）。"""
    monkeypatch.setattr(watch, "_get", lambda url: json.dumps([
        {"name": "v0.2.10"}, {"name": "v0.2.15"},
        {"name": "2026.11.27"}, {"name": "v0.2.15"},
        {"name": "weaken-tool-error-shots"},
    ]))
    assert watch.fetch_github_tags("any/repo") == "0.2.15"


def test_fetch_github_tags_returns_empty_on_failure(monkeypatch):
    """两条路都失败返回空串（调用方据此记「本轮未判定」，不静默当成没上游）。"""
    def boom(url):
        raise RuntimeError("api down")

    class FakeRun:
        returncode = 128
        stdout = ""
        stderr = "not found"

    monkeypatch.setattr(watch, "_get", boom)
    monkeypatch.setattr("subprocess.run", lambda *a, **k: FakeRun())
    assert watch.fetch_github_tags("any/repo") == ""


def test_fetch_github_tags_falls_back_to_ls_remote(monkeypatch):
    """API 被限流时回退 git ls-remote（git 协议不占 API 配额）。"""
    def boom(url):
        raise RuntimeError("rate limited")

    class FakeRun:
        returncode = 0
        stdout = "aaa\trefs/tags/v1.2.3\nbbb\trefs/tags/v1.10.0\n"
        stderr = ""

    monkeypatch.setattr(watch, "_get", boom)
    monkeypatch.setattr("subprocess.run", lambda *a, **k: FakeRun())
    assert watch.fetch_github_tags("any/repo") == "1.10.0"


def test_github_only_items_reports_behind(monkeypatch):
    specs = {"croli": "croli_code_channel.py"}
    sources = {"croli": "移植自 magpie-croli 0.1.8"}
    monkeypatch.setattr(watch, "GITHUB_ONLY_SPECS", {"qaz139688/magpie-croli": "croli"})
    monkeypatch.setattr(watch, "fetch_github_tags", lambda repo: "0.1.12")
    monkeypatch.setattr(watch, "_spec_sources", lambda *a, **k: sources)
    items = watch.github_only_items(specs, {}, set())
    assert len(items) == 1
    assert items[0]["spec"] == "croli"
    assert items[0]["from"] == "0.1.8" and items[0]["to"] == "0.1.12"
    assert items[0]["source"] == "github-only"


def test_github_only_items_silent_without_baseline(monkeypatch):
    """源码与 docs 都没写基线 → 不报（宁可漏报，也不拿别的版本号当基线）。"""
    specs = {"croli": "croli_code_channel.py"}
    monkeypatch.setattr(watch, "GITHUB_ONLY_SPECS", {"qaz139688/magpie-croli": "croli"})
    monkeypatch.setattr(watch, "fetch_github_tags", lambda repo: "0.1.12")
    monkeypatch.setattr(watch, "_spec_sources", lambda *a, **k: {"croli": "no version here"})
    assert watch.github_only_items(specs, {}, set()) == []


def test_github_only_items_skips_missing_spec(monkeypatch):
    monkeypatch.setattr(watch, "GITHUB_ONLY_SPECS", {"a/b": "not-installed"})
    monkeypatch.setattr(watch, "fetch_github_tags", lambda repo: "9.9.9")
    assert watch.github_only_items({"other": "other.py"}, {}, set()) == []
