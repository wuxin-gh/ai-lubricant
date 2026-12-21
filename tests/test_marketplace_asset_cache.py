"""Release 资产本地缓存（user_platform/marketplace/asset_cache.py）的测试。

不触网：只验证路径安全、size/digest 校验、原子写入。
"""
from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _isolated_cache(tmp_path, monkeypatch):
    """把缓存根指到临时目录，隔离单测。"""
    import user_platform.marketplace.asset_cache as ac

    monkeypatch.setattr(ac, "_CACHE_ROOT", tmp_path)
    return ac


def test_store_and_find_roundtrip(_isolated_cache):
    ac = _isolated_cache
    data = b"fake-apk-bytes" * 1000
    ac.store("device-control-v0.1.11-android", "device-control-0.1.11-android.apk", data)
    found = ac.find("device-control-v0.1.11-android", "device-control-0.1.11-android.apk", expected_size=len(data))
    assert found is not None and found.read_bytes() == data


def test_find_rejects_size_mismatch(_isolated_cache):
    ac = _isolated_cache
    data = b"x" * 100
    ac.store("k", "f.apk", data)
    # manifest 声称 200B，缓存 100B → 视为脏，回落上游
    assert ac.find("k", "f.apk", expected_size=200) is None
    # 不查 size 时仍可命中
    assert ac.find("k", "f.apk") is not None


def test_store_validates_digest(_isolated_cache):
    ac = _isolated_cache
    data = b"hello"
    import hashlib
    good = "sha256:" + hashlib.sha256(data).hexdigest()
    ac.store("k", "f.apk", data, expected_digest=good)  # 匹配 → 不抛
    with pytest.raises(ValueError):
        ac.store("k", "g.apk", data, expected_digest="sha256:" + "0" * 64)  # 不匹配 → 拒存


def test_path_cleaning_prevents_traversal(_isolated_cache):
    ac = _isolated_cache
    ac.store("../evil/../../k", "../../f.apk", b"x")
    # 清洗后路径必须留在缓存根内
    root = ac._CACHE_ROOT.resolve()
    found = ac.find("../evil/../../k", "../../f.apk")
    assert found is not None
    assert root in found.resolve().parents


def test_store_file_from_disk(_isolated_cache, tmp_path):
    ac = _isolated_cache
    src = tmp_path / "src.apk"
    src.write_bytes(b"content-bytes")
    path = ac.store_file("k", "out.apk", src, expected_size=len(b"content-bytes"))
    assert path.read_bytes() == b"content-bytes"
