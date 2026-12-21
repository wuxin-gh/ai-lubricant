"""验证 import.js 修复 + 执行器缓存逻辑。

2026-12-09 事故：用户被 macOS 钥匙串授权框弹了几十次。根因有三层：
  1. sqlite3 CLI 被当数据库 API 用（? 占位符），import 直接失败；
  2. 执行器 statusPayload() 每次都调 importCreds() —— 问一次状态读一次钥匙串；
  3. spec 轮询每 5 秒发一次 import —— 每次都弹框。
本文件覆盖第 1 层（真跑 node）与第 2 层的契约（Go 源码断言）。
第 3 层在 specs/test_marvis_code_channel_spec.py。
"""
from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
IMPORT_JS = ROOT / "marvis-exec" / "assets" / "import.js"
RUNNER_GO = ROOT / "marvis-exec" / "runner.go"

needs_node = pytest.mark.skipif(
    shutil.which("node") is None or shutil.which("sqlite3") is None,
    reason="需要 node 与 sqlite3 CLI（执行器运行时的真实依赖）",
)


@pytest.fixture()
def fake_home(tmp_path):
    data = tmp_path / "Library/Application Support/com.tencent.mac.marvis"
    logs = tmp_path / "Library/Logs/com.tencent.mac.marvis"
    data.mkdir(parents=True)
    logs.mkdir(parents=True)
    db = data / "Cookies"
    conn = sqlite3.connect(db)
    try:
        conn.execute("create table cookies(name text, value text, encrypted_value blob)")
        conn.executemany(
            "insert into cookies values(?,?,'')",
            [
                ("accesstoken", "mv_token_abc"),
                ("openid", "o_openid_123"),
                ("refreshtoken", "rt_1"),
                ("logintype", "WX"),
                ("unrelated", "should_not_leak"),
            ],
        )
        conn.commit()
    finally:
        conn.close()
    q36 = "a" * 36
    (logs / "beacon.log").write_text("qimei36=%s\n" % q36, encoding="utf-8")
    return tmp_path, q36


def _run_import(home):
    env = dict(os.environ)
    env["HOME"] = str(home)
    return subprocess.run(
        ["node", str(IMPORT_JS)], capture_output=True, text=True, env=env, timeout=120
    )


@needs_node
def test_import_js_reads_cookies_without_sql_error(fake_home):
    home, q36 = fake_home
    proc = _run_import(home)
    assert proc.returncode == 0, proc.stderr
    assert "Parse error" not in proc.stderr
    out = json.loads(proc.stdout)
    assert out["openid"] == "o_openid_123"
    assert out["access_token"] == "mv_token_abc"
    assert out["login_type"] == "WX"
    assert out["qimei36"] == q36
    assert "should_not_leak" not in proc.stdout


@needs_node
def test_import_js_reports_missing_login(fake_home):
    home, _ = fake_home
    db = home / "Library/Application Support/com.tencent.mac.marvis/Cookies"
    conn = sqlite3.connect(db)
    try:
        conn.execute("delete from cookies where name in ('accesstoken','openid')")
        conn.commit()
    finally:
        conn.close()
    proc = _run_import(home)
    assert proc.returncode != 0
    assert "openid" in proc.stderr


def test_status_payload_does_not_read_keychain():
    """statusPayload 里不许出现 importCreds —— 那是读钥匙串的入口。

    平台每 5 秒问一次 status；若它读钥匙串，用户就被每 5 秒弹一次框。
    """
    src = RUNNER_GO.read_text(encoding="utf-8")
    m = re.search(r"func statusPayload\(\)[^{]*\{(.*?)\n\}", src, re.S)
    assert m, "找不到 statusPayload"
    body = m.group(1)
    assert "importCreds" not in body, "statusPayload 又在读钥匙串了（会每 5 秒弹框）"
    assert "runNodeScript" not in body, "statusPayload 不该跑 node 脚本"
    assert "cookieFileHint" in body or "os.Stat" in body


def test_import_creds_is_cached_by_cookie_fingerprint():
    """importCreds 必须按 Cookies 的 mtime+size 缓存，命中就不碰钥匙串。"""
    src = RUNNER_GO.read_text(encoding="utf-8")
    m = re.search(r"func importCreds\(\)[^{]*\{(.*?)\n\}", src, re.S)
    assert m, "找不到 importCreds"
    body = m.group(1)
    assert "loadImportCache" in body, "importCreds 没有查缓存 —— 每次都会读钥匙串"
    assert "cookiesFingerprint" in body, "没有按 Cookie 文件指纹判断缓存有效性"
    assert body.index("loadImportCache") < body.index("runNodeScript"), (
        "先跑 node 再查缓存等于没缓存"
    )
