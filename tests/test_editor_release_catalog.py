"""编辑器最新版本目录（editor_release_catalog）的回归。

只测纯逻辑与合并语义，不落网络：
1. dist-tags 端点构造（scoped 包路径编码——裸斜杠会 404）；
2. dist-tags 解析（目标 tag / 回退 latest / 坏形状）；
3. semver 比较（prerelease、build 元数据、两段版本、不可比不虚报）；
4. 节点详情消费侧（current 来自 editor_version_* 标签，latest 来自快照）；
5. refresh 合并语义（单包失败保留上次值、整体置 stale，成功清 stale）。
"""
from __future__ import annotations

import asyncio

import pytest

from user_platform import editor_release_catalog as erc


# ── 1) dist-tags 端点 ────────────────────────────────────────────────────────

def test_dist_tags_url_encodes_scoped_package_slash():
    url = erc.dist_tags_url("https://registry.npmmirror.com", "@anthropic-ai/claude-code")
    # scoped 包的 / 必须编码成 %2F；@ 保留。
    assert url == "https://registry.npmmirror.com/-/package/@anthropic-ai%2Fclaude-code/dist-tags"


def test_dist_tags_url_keeps_unscoped_package_and_trims_base():
    assert (
        erc.dist_tags_url("https://registry.npmjs.org/", "opencode-ai")
        == "https://registry.npmjs.org/-/package/opencode-ai/dist-tags"
    )


# ── 2) dist-tags 解析 ────────────────────────────────────────────────────────

def test_parse_dist_tags_picks_named_tag():
    assert erc._parse_dist_tags({"latest": "2.1.0", "next": "3.0.0-beta.1"}, "next") == "3.0.0-beta.1"


def test_parse_dist_tags_falls_back_to_latest_and_strips_v():
    assert erc._parse_dist_tags({"latest": "v2.1.0"}, "next") == "2.1.0"


@pytest.mark.parametrize(
    "payload",
    [None, [], {}, {"latest": ""}, {"next": 0}],
)
def test_parse_dist_tags_rejects_empty_or_bad_shape(payload):
    with pytest.raises(RuntimeError):
        erc._parse_dist_tags(payload, "next")


# ── 3) semver 比较 ───────────────────────────────────────────────────────────

@pytest.mark.parametrize(
    ("current", "latest", "expected"),
    [
        ("1.0.44", "1.0.45", True),
        ("1.0.45", "1.0.45", False),
        ("1.10.0", "1.9.9", False),          # 数值比较，不是字典序
        ("v2.0.0", "2.0.1", True),           # 前导 v 归一
        ("1.2", "1.2.0", False),             # 缺省段补 0
        ("1.2", "1.2.1", True),
        ("1.0.0-beta.2", "1.0.0", True),     # prerelease < 正式版
        ("1.0.0-beta.2", "1.0.0-beta.10", True),  # prerelease 数字段按数值排
        ("1.0.0+build.7", "1.0.0", False),   # build 元数据不参与比较
        ("", "1.0.0", False),                # 没装 ≠ 可升级（安装走 install）
        ("1.0.0", "", False),                # 无 latest 不虚报
        ("dev-build", "1.0.0", False),       # 不可比不虚报
    ],
)
def test_editor_needs_upgrade(current, latest, expected):
    assert erc.editor_needs_upgrade(current, latest) is expected


# ── 4) 消费侧：节点详情 ──────────────────────────────────────────────────────

def test_editor_upgrade_status_for_uses_caps_labels_and_snapshot():
    caps = {
        "editor_version_claude": "v1.0.44",
        "editor_version_codex": "0.50.0",
        "editor_version_cursor": "2026.11.05-b8e10f4",
        # dsh 未上报 → current 空串
    }
    snapshot = {
        "stale": False,
        "editors": {
            "claude": {"version": "1.0.45"},
            "codex": {"version": "0.50.0"},
            "dsh": {"version": "0.3.0"},
            "cursor": {"version": "2026.11.11-b912975"},
        },
    }
    status = erc.editor_upgrade_status_for(caps, snapshot)
    by_editor = {row["editor"]: row for row in status["editors"]}
    assert status["stale"] is False
    assert by_editor["claude"] == {
        "editor": "claude", "current": "1.0.44", "latest": "1.0.45", "needs_upgrade": True,
    }
    assert by_editor["codex"]["needs_upgrade"] is False
    assert by_editor["dsh"]["needs_upgrade"] is False
    # cursor 的版本线来自安装脚本解析（日期制版本按数字段比较）。
    assert by_editor["cursor"]["needs_upgrade"] is True
    # lubricant（内置，无外部版本线）不出现。
    assert set(by_editor) == set(erc.VERSION_TRACKED_EDITORS)
    assert "lubricant" not in by_editor


def test_editor_upgrade_status_for_stale_and_missing_snapshot():
    status = erc.editor_upgrade_status_for({}, {"stale": True, "editors": {}})
    assert status["stale"] is True
    assert all(row["latest"] == "" and row["needs_upgrade"] is False for row in status["editors"])


# ── 5) cursor 安装脚本解析 ───────────────────────────────────────────────────

def test_parse_cursor_version_extracts_dollar_version():
    script = "$downloadUrl = 'https://downloads.cursor.com/lab/2026.11.11-b912975/'\n$version = '2026.11.11-b912975'\n"
    assert erc._parse_cursor_version(script) == "2026.11.11-b912975"


def test_parse_cursor_version_rejects_script_without_version():
    with pytest.raises(RuntimeError):
        erc._parse_cursor_version("#!/usr/bin/env bash\nno version here\n")


# ── 6) refresh 合并语义 ──────────────────────────────────────────────────────

def test_refresh_keeps_last_good_on_partial_failure_and_flags_stale(monkeypatch):
    async def fake_fetch(_session, url, _tag):
        if "claude-code" in url:
            raise RuntimeError("boom")
        return "9.9.9"

    async def fake_cursor(_session):
        return "2026.11.11-b912975"

    async def fake_codearts(_session):
        return "26.11.1"

    monkeypatch.setattr(erc, "_fetch_dist_tags", fake_fetch)
    monkeypatch.setattr(erc, "_fetch_cursor_version", fake_cursor)
    monkeypatch.setattr(erc, "_fetch_codearts_version", fake_codearts)
    monkeypatch.setattr(erc, "_snapshot", {
        "editors": {"claude": {"version": "1.0.0", "fetched_at": "t0"}},
        "updated_at": "t0",
        "stale": False,
    })

    result = asyncio.run(erc.refresh())

    assert result["ok"] is False
    assert result["stale"] is True
    # 失败包保留上次成功值；成功包更新到本轮值（含 cursor 安装脚本源）。
    assert result["editors"]["claude"]["version"] == "1.0.0"
    assert result["editors"]["codex"]["version"] == "9.9.9"
    assert result["editors"]["cursor"]["version"] == "2026.11.11-b912975"
    assert erc._snapshot["stale"] is True


def test_refresh_success_clears_stale(monkeypatch):
    async def fake_fetch(_session, _url, _tag):
        return "1.2.3"

    async def fake_cursor(_session):
        return "2026.11.11-b912975"

    async def fake_codearts(_session):
        return "26.11.1"

    monkeypatch.setattr(erc, "_fetch_dist_tags", fake_fetch)
    monkeypatch.setattr(erc, "_fetch_cursor_version", fake_cursor)
    monkeypatch.setattr(erc, "_fetch_codearts_version", fake_codearts)
    monkeypatch.setattr(erc, "_snapshot", {"editors": {}, "updated_at": "", "stale": True})

    result = asyncio.run(erc.refresh())

    assert result["ok"] is True
    assert result["stale"] is False
    assert {row["version"] for row in result["editors"].values()} == {"1.2.3", "2026.11.11-b912975", "26.11.1"}
    assert set(result["editors"]) == set(erc.VERSION_TRACKED_EDITORS)


def test_refresh_cursor_failure_alone_flags_stale(monkeypatch):
    async def fake_fetch(_session, _url, _tag):
        return "1.2.3"

    async def fake_cursor(_session):
        raise RuntimeError("script gone")

    async def fake_codearts(_session):
        return "26.11.1"

    monkeypatch.setattr(erc, "_fetch_dist_tags", fake_fetch)
    monkeypatch.setattr(erc, "_fetch_cursor_version", fake_cursor)
    monkeypatch.setattr(erc, "_fetch_codearts_version", fake_codearts)
    monkeypatch.setattr(erc, "_snapshot", {"editors": {}, "updated_at": "", "stale": False})

    result = asyncio.run(erc.refresh())

    assert result["ok"] is False
    assert result["stale"] is True
    # cursor 失败只丢 cursor 本轮更新；npm 源照常入库。
    assert "cursor" not in result["editors"]
    assert result["editors"]["claude"]["version"] == "1.2.3"


def test_refresh_codearts_failure_alone_flags_stale(monkeypatch):
    async def fake_fetch(_session, _url, _tag):
        return "1.2.3"

    async def fake_cursor(_session):
        return "2026.11.11-b912975"

    async def fake_codearts(_session):
        raise RuntimeError("manifest gone")

    monkeypatch.setattr(erc, "_fetch_dist_tags", fake_fetch)
    monkeypatch.setattr(erc, "_fetch_cursor_version", fake_cursor)
    monkeypatch.setattr(erc, "_fetch_codearts_version", fake_codearts)
    monkeypatch.setattr(erc, "_snapshot", {"editors": {}, "updated_at": "", "stale": False})

    result = asyncio.run(erc.refresh())

    assert result["ok"] is False
    assert result["stale"] is True
    # codearts 失败只丢 codearts 本轮更新；npm 源照常入库。
    assert "codearts" not in result["editors"]
    assert result["editors"]["claude"]["version"] == "1.2.3"


# ── 7) codearts 版本清单解析 ──────────────────────────────────────────────────

def test_parse_codearts_version_extracts_from_url():
    manifest = [
        {"os": "win32", "arch": "x64",
         "url": "https://codearts-agent-obs-cdn.huaweicloud.com/codearts/cli_tui/latest/codearts-install-26.11.1-win32-x64.zip"},
    ]
    assert erc._parse_codearts_version(manifest) == "26.11.1"


@pytest.mark.parametrize(
    "payload",
    [None, [], {}, [{"os": "win32", "url": "https://example.com/no-version-here"}]],
)
def test_parse_codearts_version_rejects_bad_shape(payload):
    with pytest.raises(RuntimeError):
        erc._parse_codearts_version(payload)
