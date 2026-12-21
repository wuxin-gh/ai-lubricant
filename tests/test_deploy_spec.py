"""script/deploy_spec.py 的纯函数契约（下发工具）。

重点锁两件容易出事的：**行尾必须原样保留**（CRLF 渠道不能被工具规范化成 LF，
否则一次下发把生产源码整份改写），以及凭据只从 600 文件读、错误信息不回显内容。
"""

import importlib.util
import hashlib
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "script" / "deploy_spec.py"
if not SCRIPT.exists():
    pytest.skip("deploy_spec.py not present", allow_module_level=True)

_spec = importlib.util.spec_from_file_location("deploy_spec_under_test", SCRIPT)
assert _spec and _spec.loader
deploy = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(deploy)


def test_sha16_is_byte_exact():
    assert deploy.sha16("abc") == hashlib.sha256(b"abc").hexdigest()[:16]


def test_read_secret_enforces_600(tmp_path):
    p = tmp_path / "key"
    p.write_text("plt_x", encoding="utf-8")
    p.chmod(0o644)
    with pytest.raises(SystemExit) as exc:
        deploy.read_secret(str(p), what="平台接口密钥")
    assert "权限过宽" in str(exc.value)

    p.chmod(0o600)
    assert deploy.read_secret(str(p), what="平台接口密钥") == "plt_x"


def test_read_secret_never_echoes_content(tmp_path):
    p = tmp_path / "key"
    p.write_text("", encoding="utf-8")
    p.chmod(0o600)
    with pytest.raises(SystemExit) as exc:
        deploy.read_secret(str(p), what="平台接口密钥")
    assert "文件为空" in str(exc.value)


def test_read_spec_preserves_crlf(tmp_path):
    """CRLF 源码必须原样返回：文本模式读会把 \\r\\n 规范成 \\n，哈希就变了。"""
    src = "class X:\r\n    @staticmethod\r\n    def fetch_models(p):\r\n        return []\r\n"
    f = tmp_path / "crlf_spec.py"
    f.write_bytes(src.encode("utf-8"))

    got = deploy.read_spec(str(f))
    assert got == src
    assert got.count("\r") == 4


def test_read_spec_preserves_lf(tmp_path):
    src = "a = 1\nb = 2\n"
    f = tmp_path / "lf_spec.py"
    f.write_bytes(src.encode("utf-8"))
    got = deploy.read_spec(str(f))
    assert got == src and "\r" not in got


def test_read_spec_preserves_missing_trailing_newline(tmp_path):
    f = tmp_path / "noeol.py"
    f.write_bytes(b"x = 1")
    assert deploy.read_spec(str(f)) == "x = 1"


def test_guess_spec_prefers_code_channel_suffix(tmp_path, monkeypatch):
    (tmp_path / "demo_code_channel.py").write_text("x = 1", encoding="utf-8")
    monkeypatch.setattr(deploy, "SPEC_DIR", str(tmp_path))
    assert deploy.guess_spec("demo").endswith("demo_code_channel.py")


def test_guess_spec_maps_dashes(tmp_path, monkeypatch):
    (tmp_path / "agy_cli_code_channel.py").write_text("x = 1", encoding="utf-8")
    monkeypatch.setattr(deploy, "SPEC_DIR", str(tmp_path))
    assert deploy.guess_spec("agy-cli").endswith("agy_cli_code_channel.py")


def test_guess_spec_errors_without_match(tmp_path, monkeypatch):
    monkeypatch.setattr(deploy, "SPEC_DIR", str(tmp_path))
    with pytest.raises(SystemExit):
        deploy.guess_spec("nope")


def test_spec_version_reads_alignment_line():
    src = '"""渠道 spec\n对齐到 0.2.40（2026-12-08）\n"""\n'
    assert deploy.spec_version(src) == "0.2.40"


def test_spec_version_empty_when_absent():
    assert deploy.spec_version('"""nothing here"""') == ""
