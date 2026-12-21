"""执行器内置的 import.js（cookie 导入）实跑回归。

2026-12-08 线上事故：sqlite3 命令行被当成数据库 API 用——SQL 里写 ? 占位符、把值当额外
argv 传过去，CLI 把多出来的参数当又一条 SQL 解析，直接 `Parse error in 4th command line
argument: near "accesstoken"` + exit 7，用户登录好了却一直导入失败。

这里用临时 HOME 造一个真的 sqlite Cookies 库 + beacon 日志，真跑 node 跑一遍 import.js：
修好之前 exit 7，修好之后输出完整 JSON。
"""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
IMPORT_JS = ROOT / "marvis-exec" / "assets" / "import.js"

pytestmark = pytest.mark.skipif(
    shutil.which("node") is None or shutil.which("sqlite3") is None,
    reason="需要 node 与 sqlite3 CLI（这两个是执行器运行时的真实依赖）",
)


@pytest.fixture()
def fake_home(tmp_path):
    """按执行器真实读取的路径造客户端数据。"""
    data = tmp_path / "Library/Application Support/com.tencent.mac.marvis"
    logs = tmp_path / "Library/Logs/com.tencent.mac.marvis"
    data.mkdir(parents=True)
    logs.mkdir(parents=True)

    db = data / "Cookies"
    conn = sqlite3.connect(db)
    try:
        conn.execute("create table cookies(name text, value text, encrypted_value blob)")
        conn.executemany("insert into cookies values(?,?,'')", [
            ("accesstoken", "mv_token_abc"),
            ("openid", "o_openid_123"),
            ("refreshtoken", "rt_1"),
            ("logintype", "WX"),
            ("unrelated", "should_not_leak"),
        ])
        conn.commit()
    finally:
        conn.close()

    q36 = "a" * 36
    (logs / "beacon.log").write_text(f"qimei36={q36}\n", encoding="utf-8")
    return tmp_path, q36


def _run_import(home: Path) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env["HOME"] = str(home)
    return subprocess.run(["node", str(IMPORT_JS)], capture_output=True,
                          text=True, env=env, timeout=120)


def test_import_js_reads_cookies_without_sql_error(fake_home):
    home, q36 = fake_home
    proc = _run_import(home)
    assert proc.returncode == 0, proc.stderr
    # 不能有 sqlite 的解析错误（这正是线上那条文案）
    assert "Parse error" not in proc.stderr
    out = json.loads(proc.stdout)
    assert out["openid"] == "o_openid_123"
    assert out["access_token"] == "mv_token_abc"
    assert out["refresh_token"] == "rt_1"
    assert out["login_type"] == "WX"
    assert out["qimei36"] == q36 and out["device_guid"] == q36
    # 只取白名单里的 cookie，别把整张表抖出来
    assert "should_not_leak" not in proc.stdout


def test_import_js_reports_missing_login_clearly(fake_home):
    """没登录时给一句能看懂的话 + 非零退出（执行器据此回 IMPORT_FAILED）。"""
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
    assert "openid" in proc.stderr and "accesstoken" in proc.stderr
