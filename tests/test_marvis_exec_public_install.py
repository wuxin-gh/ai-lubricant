"""执行器一键安装的公开入口（/api/v1/public/marvis-exec/*）。

零状态机器没有管理员会话，所以 install.sh / install.ps1 / bundle 必须免会话鉴权；
bundle 用 exec_id + secret 请求头鉴权（与 WS 连接同一套判据）。

实现细节：Tortoise 的初始化状态放在 contextvar 里、跟着 Task 走，所以
「init 一个 loop、后面多个 asyncio.run」会把上下文弄丢（No TortoiseContext）。
每个用例用一个协程包住 init→操作→close，是这份仓库里已有的写法。
直接调路由函数而不是 TestClient 同理：TestClient 在自己的线程/loop 里跑。
"""
from __future__ import annotations

import asyncio

import pytest
from fastapi import HTTPException

from user_platform import routes_marvis_exec_public as pub
from user_platform.models_marvis_exec import MarvisExec, hash_secret, new_exec_id, new_secret


async def _with_db(fn):
    """在同一个协程里 init → 跑用例 → 关连接。"""
    from tortoise import Tortoise

    await Tortoise.init(db_url="sqlite://:memory:",
                        modules={"models": ["user_platform.models_marvis_exec"]})
    try:
        await Tortoise.generate_schemas()
        return await fn()
    finally:
        await Tortoise.close_connections()


def _run(fn) -> object:
    return asyncio.run(_with_db(fn))


async def _make_exec(revoked: bool = False) -> tuple[str, str]:
    secret = new_secret()
    exec_id = new_exec_id()
    await MarvisExec.create(id=exec_id, secret_hash=hash_secret(secret), name="",
                            platform="", created_at=0, updated_at=0,
                            status="revoked" if revoked else "offline")
    return exec_id, secret


def test_install_sh_is_public_and_parameterised():
    body = asyncio.run(pub.install_sh()).body.decode()
    # 不写死任何 exec：参数从命令行来，所以所有人共用同一个脚本
    assert "--server" in body and "--id" in body and "--secret" in body
    # 凭据走请求头，不进 URL
    assert "X-Exec-Id" in body and "X-Exec-Secret" in body
    # 平台地址由 --server 换 scheme 得到，脚本里不该有硬编码域名
    assert "llm.example" not in body and "127.0.0.1" not in body
    assert "config --server" in body and " install" in body


def test_install_ps1_is_public():
    body = asyncio.run(pub.install_ps1()).body.decode()
    assert "windows-amd64" in body
    assert "install --boot" in body
    assert "Expand-Archive" in body


def test_bundle_requires_credentials():
    async def scenario():
        with pytest.raises(HTTPException) as ei:
            await pub.download_bundle_for_install(platform="darwin-arm64")
        assert ei.value.status_code == 401
        with pytest.raises(HTTPException) as ei2:
            await pub.download_bundle_for_install(platform="darwin-arm64", x_exec_id="x")
        assert ei2.value.status_code == 401

    _run(scenario)


def test_bundle_rejects_unknown_exec_and_wrong_secret():
    async def scenario():
        exec_id, secret = await _make_exec()
        with pytest.raises(HTTPException) as ei:
            await pub.download_bundle_for_install(platform="darwin-arm64",
                                                  x_exec_id="nope", x_exec_secret=secret)
        assert ei.value.status_code == 404
        with pytest.raises(HTTPException) as ei2:
            await pub.download_bundle_for_install(platform="darwin-arm64",
                                                  x_exec_id=exec_id, x_exec_secret="wrong")
        assert ei2.value.status_code == 403

    _run(scenario)


def test_bundle_rejects_revoked():
    async def scenario():
        exec_id, secret = await _make_exec(revoked=True)
        with pytest.raises(HTTPException) as ei:
            await pub.download_bundle_for_install(platform="darwin-arm64",
                                                  x_exec_id=exec_id, x_exec_secret=secret)
        assert ei.value.status_code == 403

    _run(scenario)


def test_bundle_serves_zip_for_valid_credentials(tmp_path, monkeypatch):
    bundle = tmp_path / "bundle.zip"
    bundle.write_bytes(b"PK-fake-zip-bytes")
    seen: list[str] = []

    def fake_build(platform: str = ""):
        seen.append(platform)
        return bundle

    monkeypatch.setattr(pub, "build_bundle_zip", fake_build)

    async def scenario():
        exec_id, secret = await _make_exec()
        resp = await pub.download_bundle_for_install(platform="darwin-arm64",
                                                     x_exec_id=exec_id, x_exec_secret=secret)
        assert resp.path == bundle

    _run(scenario)
    # platform 透传到打包函数（决定 zip 里放哪个二进制、文件名怎么统一）
    assert seen == ["darwin-arm64"]

# ---------------------------------------------------------------- 脚本本体实跑
# 光断言字符串挡不住 shell 层的坑（CJK 紧邻 $var 会被当成变量名、路径拼错等），
# 所以这里真跑一遍：PATH 里塞 uname/curl 桩，zip 里放一个只记录参数的假二进制。
import os
import stat
import subprocess
import zipfile


def _write_stub(path, body):
    path.write_text("#!/bin/sh\n" + body + "\n")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


def test_install_sh_actually_runs(tmp_path):
    from user_platform.routes_marvis_exec_public import _POSIX_INSTALLER

    stub_bin = tmp_path / "stubbin"
    stub_bin.mkdir()
    _write_stub(stub_bin / "uname", 'case "$1" in -s) echo Darwin ;; -m) echo arm64 ;; esac')

    fake_zip = tmp_path / "bundle.zip"
    script = tmp_path / "recorder.sh"
    script.write_text('#!/bin/sh\necho "$@" >> "' + str(tmp_path / "calls.log") + '"\n')
    with zipfile.ZipFile(fake_zip, "w") as zf:
        zf.write(script, "marvis-exec")

    # curl 桩：把准备好的 zip 写到 -o 指定的位置，并记录请求头（验证凭据走 header）
    _write_stub(stub_bin / "curl", '\n'.join([
        'out=""',
        'hdr=""',
        'while [ $# -gt 0 ]; do',
        '  case "$1" in',
        '    -o) out="$2"; shift 2 ;;',
        '    -H) hdr="$hdr $2"; shift 2 ;;',
        '    *) shift ;;',
        '  esac',
        'done',
        'printf "%s" "$hdr" > "' + str(tmp_path / "headers.log") + '"',
        'cp "' + str(fake_zip) + '" "$out"',
    ]))
    # unzip 桩：解出 marvis-exec（不依赖真的 unzip 行为）
    _write_stub(stub_bin / "unzip", '\n'.join([
        'dest=""',
        'while [ $# -gt 0 ]; do',
        '  case "$1" in -d) dest="$2"; shift 2 ;; *) shift ;; esac',
        'done',
        'cp "' + str(script) + '" "$dest/marvis-exec"',
        'chmod +x "$dest/marvis-exec"',
    ]))
    # security 桩：安装脚本现在会跑 keychain-trust（macOS 授权那步）。
    # find-generic-password 返回条目存在且 -w 时给一个非空值，避免弹框/挂住。
    _write_stub(stub_bin / "security", '\n'.join([
        'for a in "$@"; do case "$a" in',
        '  -w) echo "trusted-value" ;;',
        'esac; done',
        'exit 0',
    ]))

    home = tmp_path / "home"
    home.mkdir()
    installer = tmp_path / "install.sh"
    installer.write_text(_POSIX_INSTALLER)

    bin_dir = tmp_path / "sysbin"
    env = dict(os.environ)
    env["HOME"] = str(home)
    env["MARVIS_EXEC_BIN_DIR"] = str(bin_dir)   # 不往真的 /usr/local/bin 里写
    env["PATH"] = str(stub_bin) + os.pathsep + env.get("PATH", "")
    env.pop("SUDO_USER", None)
    proc = subprocess.run(
        ["sh", str(installer), "--server", "ws://127.0.0.1:1",
         "--id", "abc123", "--secret", "mxs_secret"],
        capture_output=True, text=True, env=env, timeout=60)

    assert proc.returncode == 0, proc.stderr
    calls = (tmp_path / "calls.log").read_text().splitlines()
    # config 与 install 都按真实用户身份、带正确参数跑过
    assert any(c.startswith("config --server ws://127.0.0.1:1 --id abc123 --secret mxs_secret")
               for c in calls), calls
    assert "install" in calls, calls
    # macOS 上必须顺带做钥匙串免授权；不做的话用户会被授权框弹到崩溃（2026-12-09 实报）
    assert "keychain-trust" in calls, calls
    # 凭据只进请求头
    headers = (tmp_path / "headers.log").read_text()
    assert "X-Exec-Id: abc123" in headers and "X-Exec-Secret: mxs_secret" in headers
    # 二进制装成系统命令（BIN_DIR/marvis-exec），配置留在用户家目录
    assert (bin_dir / "marvis-exec").exists()
    assert (bin_dir / "marvis-exec").stat().st_mode & stat.S_IEXEC
    assert (home / ".marvis-exec").is_dir()
    # 提示里给的是裸命令，不是一长串家目录路径
    assert "marvis-exec status" in proc.stdout
    assert str(bin_dir) not in proc.stdout.split("安装完成")[1]


def test_install_sh_fails_loudly_on_wrong_secret(tmp_path):
    """凭据错：curl 非零 → 脚本立刻退出，不要装一半。"""
    from user_platform.routes_marvis_exec_public import _POSIX_INSTALLER

    stub_bin = tmp_path / "stubbin"
    stub_bin.mkdir()
    _write_stub(stub_bin / "uname", 'case "$1" in -s) echo Darwin ;; -m) echo arm64 ;; esac')
    _write_stub(stub_bin / "curl", "echo 'curl: (22) The requested URL returned error: 403' >&2; exit 22")
    _write_stub(stub_bin / "unzip", "exit 0")

    home = tmp_path / "home"
    home.mkdir()
    installer = tmp_path / "install.sh"
    installer.write_text(_POSIX_INSTALLER)

    env = dict(os.environ)
    env["HOME"] = str(home)
    env["PATH"] = str(stub_bin) + os.pathsep + env.get("PATH", "")
    env.pop("SUDO_USER", None)
    proc = subprocess.run(["sh", str(installer), "--server", "ws://x", "--id", "a", "--secret", "b"],
                          capture_output=True, text=True, env=env, timeout=60)
    assert proc.returncode != 0
    assert "403" in proc.stderr

def test_install_sh_under_sudo_targets_real_user_not_root(tmp_path):
    """用 sudo 跑时必须装回真实用户家目录，绝不写成 root 的服务。

    服务文件本来就在「当前用户」家目录下（macOS ~/Library/LaunchAgents、
    Linux ~/.config/systemd/user），而执行器要读本机客户端的登录态。整个脚本
    以 root 跑时 os.UserHomeDir() 会变成 /root —— 那样装出来的服务读不到
    用户数据，等于白装。这里用桩模拟 sudo 环境，锁住「文件落真实用户家」。
    """
    from user_platform.routes_marvis_exec_public import _POSIX_INSTALLER

    real_home = tmp_path / "realhome"
    real_home.mkdir()
    wrong_home = tmp_path / "roothome"
    wrong_home.mkdir()

    stub_bin = tmp_path / "stubbin"
    stub_bin.mkdir()
    _write_stub(stub_bin / "uname", 'case "$1" in -s) echo Darwin ;; -m) echo arm64 ;; esac')
    # id：不带参数时谎称 root（模拟 sudo），带用户名时给真实 uid
    _write_stub(stub_bin / "id", 'if [ "$1" = "-u" ] && [ -n "$2" ]; then echo 501; else echo 0; fi')
    _write_stub(stub_bin / "getent", 'echo "$2:x:501:20::$REAL_TEST_HOME:/bin/sh"')
    # sudo 桩：跳 -u/-H，env 的 VAR=VAL 导出到本进程，再执行命令
    _write_stub(stub_bin / "sudo", '\n'.join([
        'while [ $# -gt 0 ]; do',
        '  case "$1" in',
        '    -u) shift 2 ;; -H) shift ;;',
        '    env) shift; while [ $# -gt 0 ]; do case "$1" in *=*) eval "export $1"; shift ;; *) break ;; esac; done ;;',
        '    *) break ;;',
        '  esac',
        'done',
        'exec "$@"',
    ]))

    fake_zip = tmp_path / "bundle.zip"
    recorder = tmp_path / "recorder.sh"
    # 记录参数与「执行时看到的 HOME」——后者才是「以真实用户身份跑」的实证
    recorder.write_text(
        '#!/bin/sh\n'
        'echo "$@" >> "' + str(tmp_path / "calls.log") + '"\n'
        'echo "$HOME" >> "' + str(tmp_path / "homes.log") + '"\n')
    with zipfile.ZipFile(fake_zip, "w") as zf:
        zf.write(recorder, "marvis-exec")
    _write_stub(stub_bin / "curl", '\n'.join([
        'out=""',
        'while [ $# -gt 0 ]; do case "$1" in -o) out="$2"; shift 2 ;; *) shift ;; esac; done',
        'cp "' + str(fake_zip) + '" "$out"',
    ]))
    _write_stub(stub_bin / "unzip", '\n'.join([
        'dest=""',
        'while [ $# -gt 0 ]; do case "$1" in -d) dest="$2"; shift 2 ;; *) shift ;; esac; done',
        'cp "' + str(recorder) + '" "$dest/marvis-exec"; chmod +x "$dest/marvis-exec"',
    ]))

    installer = tmp_path / "install.sh"
    installer.write_text(_POSIX_INSTALLER)

    env = dict(os.environ)
    env["HOME"] = str(wrong_home)          # sudo 下 HOME 是 root 的家
    env["SUDO_USER"] = "realuser"          # 真实用户
    env["REAL_TEST_HOME"] = str(real_home)  # getent 桩返回的家目录
    env["MARVIS_EXEC_BIN_DIR"] = str(tmp_path / "sysbin")  # 别写真的 /usr/local/bin
    env["PATH"] = str(stub_bin) + os.pathsep + env.get("PATH", "")
    proc = subprocess.run(
        ["sh", str(installer), "--server", "ws://127.0.0.1:1",
         "--id", "abc123", "--secret", "mxs_secret"],
        capture_output=True, text=True, env=env, timeout=60)

    assert proc.returncode == 0, proc.stderr
    assert "检测到 sudo" in proc.stdout
    # 二进制进系统命令目录
    assert (tmp_path / "sysbin" / "marvis-exec").exists()
    # 状态目录建在真实用户家，root 那个假家目录一点没动
    assert (real_home / ".marvis-exec").is_dir()
    assert not (wrong_home / ".marvis-exec").exists()
    # config / install 都是以真实用户身份跑的（HOME 被显式改写，不是 /root）
    homes = (tmp_path / "homes.log").read_text().split()
    assert homes and all(h == str(real_home) for h in homes), homes
    calls = (tmp_path / "calls.log").read_text().splitlines()
    assert any(c.startswith("config --server") for c in calls), calls
    assert "install" in calls, calls
