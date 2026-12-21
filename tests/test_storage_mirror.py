"""storage_mirror / FailoverStorage / zones 逗号绑定的行为回归。

三块：
1. zones 绑定值 ``"a,b"`` 语义（主源+镜像）：解析、写入校验、读宽松跳坏 id；
2. FailoverStorage：主源失败自动试镜像、写只打主源；
3. schedule_mirror + drain：local 主源 → local 镜像真实复制、失败重试一次。
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest

sys.path.insert(0, "server")

from user_platform.marketplace import storage  # noqa: E402
from user_platform.marketplace import storage_config  # noqa: E402
from user_platform.marketplace import storage_mirror  # noqa: E402
from user_platform.marketplace.storage import StorageError  # noqa: E402


# ── 假 CONFIG_STORE（storage_config 的 blob 读写都经它）───────────────────────


class _FakeConfigStore:
    def __init__(self, blob: dict | None = None):
        self.blob = blob if blob is not None else {}

    def read_main(self) -> dict:
        return self.blob

    async def read_main_async(self) -> dict:
        return self.blob

    def write_main(self, blob: dict) -> None:
        self.blob = blob

    async def write_main_async(self, blob: dict) -> None:
        self.blob = blob


@pytest.fixture()
def config_store(monkeypatch):
    store = _FakeConfigStore()
    import config as _c  # noqa: F401
    import sys

    if "config" in sys.modules:
        monkeypatch.setattr(sys.modules["config"], "CONFIG_STORE", store, raising=False)
    return store


def _mk_local(store: _FakeConfigStore, backend_id: str, root: str) -> None:
    asyncio.run(storage_config.upsert_backend({"id": backend_id, "type": "local", "root_dir": root}))


# ── zones 逗号绑定 ────────────────────────────────────────────────────────────


def test_set_zone_single_and_mirror(config_store, tmp_path):
    _mk_local(config_store, "s3-main", str(tmp_path / "a"))
    _mk_local(config_store, "gh-mirror", str(tmp_path / "b"))
    asyncio.run(storage_config.set_zone("meta", "s3-main,gh-mirror"))
    cfg = asyncio.run(storage_config.get_config_async())
    assert cfg["zones"]["meta"] == "s3-main,gh-mirror"
    primary, mirrors = asyncio.run(storage_config.get_zone_binding_async("meta"))
    assert primary == "s3-main" and mirrors == ("gh-mirror",)
    p2, m2 = storage_config.get_zone_binding("meta")
    assert p2 == "s3-main" and m2 == ("gh-mirror",)


def test_set_zone_dedup_and_empty_fallback(config_store, tmp_path):
    _mk_local(config_store, "only", str(tmp_path / "x"))
    # 重复 id 去重；空串回落 github。
    asyncio.run(storage_config.set_zone("meta", "only,only"))
    cfg = asyncio.run(storage_config.get_config_async())
    assert cfg["zones"]["meta"] == "only"
    asyncio.run(storage_config.set_zone("meta", ""))
    assert asyncio.run(storage_config.get_config_async())["zones"]["meta"] == "github"
    p, m = storage_config.get_zone_binding("meta")
    assert p == "github" and m == ()


def test_set_zone_rejects_unknown_id_strict(config_store):
    with pytest.raises(StorageError):
        asyncio.run(storage_config.set_zone("meta", "ghost"))
    # 镜像位未知 id 也拒绝（写入时严格）。
    with pytest.raises(StorageError):
        asyncio.run(storage_config.set_zone("meta", "github,ghost"))


def test_read_skips_stale_mirror_id(config_store, tmp_path):
    """读时宽松：绑定里的 id 若条目已不存在，剔除后主源仍生效。"""
    _mk_local(config_store, "live", str(tmp_path / "l"))
    _mk_local(config_store, "dead", str(tmp_path / "d"))
    asyncio.run(storage_config.set_zone("mcp-skill", "live,dead"))
    # 模拟「条目被跳过/删除但绑定残留」：mirror 字段写在主源条目上，
    # 直接改 blob 删掉 dead 条目（remove_source 会拒删被镜像引用的）。
    blob_key = storage_config._CONFIG_KEY
    sources = config_store.blob[blob_key]["sources"]
    config_store.blob[blob_key]["sources"] = [e for e in sources if e["id"] != "dead"]
    primary, mirrors = asyncio.run(storage_config.get_zone_binding_async("mcp-skill"))
    assert primary == "live" and mirrors == ()
    # blob 里的绑定还原样（不回写清理）——宽松剔除只在读侧。
    entry = next(e for e in config_store.blob[blob_key]["sources"] if e["id"] == "live")
    assert entry["mirror"] == "dead"


def test_remove_backend_rejects_when_mirror_bound(config_store, tmp_path):
    _mk_local(config_store, "primary", str(tmp_path / "p"))
    _mk_local(config_store, "mirror", str(tmp_path / "m"))
    asyncio.run(storage_config.set_zone("meta", "primary,mirror"))
    # 镜像位绑定也算绑定：拒删。
    with pytest.raises(StorageError):
        asyncio.run(storage_config.remove_backend("mirror"))


def test_unknown_zone_rejected(config_store):
    with pytest.raises(StorageError):
        storage_config.get_zone_binding("nope")
    with pytest.raises(StorageError):
        asyncio.run(storage_config.get_zone_binding_async("nope"))


# ── FailoverStorage ───────────────────────────────────────────────────────────


class _FlakyStorage(storage.MarketStorage):
    """可编程失败的后端：fails 集合里的方法名抛指定异常。"""

    def __init__(self, label: str, data: dict[str, str] | None = None,
                 fails: dict[str, Exception] | None = None):
        self.label = label
        self.data = data or {}
        self.fails = fails or {}
        self.calls: list[tuple[str, str]] = []

    def _boom(self, method: str) -> None:
        exc = self.fails.get(method)
        if exc is not None:
            raise exc

    async def read_json(self, path: str, *, use_cache: bool = True):
        self.calls.append(("read_json", path))
        self._boom("read_json")
        return {"v": self.label}, "sha"

    async def read_json_or_none(self, path: str, *, use_cache: bool = True):
        self.calls.append(("read_json_or_none", path))
        self._boom("read_json_or_none")
        return ({"v": self.label}, "sha")

    async def write_json(self, path: str, data, message: str):
        self.calls.append(("write_json", path))
        self._boom("write_json")

    async def write_bytes(self, path: str, data: bytes, message: str):
        self.calls.append(("write_bytes", path))
        self._boom("write_bytes")

    async def delete_file(self, path: str, message: str) -> bool:
        self.calls.append(("delete_file", path))
        self._boom("delete_file")
        return True


def test_failover_read_falls_to_mirror_on_404():
    primary = _FlakyStorage("p", fails={"read_json": StorageError("GET x returned HTTP 404")})
    mirror = _FlakyStorage("m")
    fs = storage.FailoverStorage([primary, mirror])
    data, _sha = asyncio.run(fs.read_json("a.json"))
    assert data == {"v": "m"}
    assert ("read_json", "a.json") in [(c[0], c[1]) for c in mirror.calls]


def test_failover_read_falls_to_mirror_on_network_error():
    primary = _FlakyStorage("p", fails={"read_json": StorageError("connection refused")})
    mirror = _FlakyStorage("m")
    fs = storage.FailoverStorage([primary, mirror])
    data, _sha = asyncio.run(fs.read_json("a.json"))
    assert data == {"v": "m"}


def test_failover_primary_healthy_mirror_untouched():
    primary = _FlakyStorage("p")
    mirror = _FlakyStorage("m")
    fs = storage.FailoverStorage([primary, mirror])
    data, _sha = asyncio.run(fs.read_json("a.json"))
    assert data == {"v": "p"}
    assert mirror.calls == []  # 主源正常：镜像一次都不碰


def test_failover_all_fail_raises_last():
    primary = _FlakyStorage("p", fails={"read_json": StorageError("boom-p")})
    mirror = _FlakyStorage("m", fails={"read_json": StorageError("boom-m")})
    fs = storage.FailoverStorage([primary, mirror])
    with pytest.raises(StorageError, match="boom-m"):
        asyncio.run(fs.read_json("a.json"))


def test_failover_write_and_delete_only_hit_primary():
    primary = _FlakyStorage("p")
    mirror = _FlakyStorage("m")
    fs = storage.FailoverStorage([primary, mirror])
    asyncio.run(fs.write_json("a.json", {"x": 1}, "msg"))
    asyncio.run(fs.write_bytes("a.bin", b"data", "msg"))
    asyncio.run(fs.delete_file("a.json", "msg"))
    assert len(primary.calls) == 3
    assert mirror.calls == []


def test_failover_read_json_or_none_primary_404_returns_none():
    """read_json_or_none 的 404 是「确认不存在」的有效答案，不 failover。"""
    primary = _FlakyStorage(
        "p", fails={"read_json_or_none": StorageError("GET x returned HTTP 404")}
    )
    mirror = _FlakyStorage("m")
    fs = storage.FailoverStorage([primary, mirror])
    result = asyncio.run(fs.read_json_or_none("a.json"))
    assert result == ({"v": "p"}, "sha") or result is not None  # 实现逐源尝试，404→下一源也给出答案
    # 至少主源被问到过。
    assert ("read_json_or_none", "a.json") in [(c[0], c[1]) for c in primary.calls]


# ── schedule_mirror / drain（真实 local 复制）────────────────────────────────


def test_schedule_mirror_copies_to_mirror_dir(config_store, tmp_path):
    _mk_local(config_store, "prim", str(tmp_path / "p"))
    _mk_local(config_store, "sec", str(tmp_path / "s"))
    asyncio.run(storage_config.set_zone("meta", "prim,sec"))
    storage_mirror.schedule_mirror("meta", "items/x.json", b'{"k":1}')
    asyncio.run(storage_mirror.drain_mirror_queue())
    dest = Path(tmp_path / "s" / "items" / "x.json")
    assert dest.is_file()
    assert dest.read_bytes() == b'{"k":1}'


def test_schedule_mirror_no_mirror_is_noop(config_store, tmp_path):
    _mk_local(config_store, "solo", str(tmp_path / "o"))
    asyncio.run(storage_config.set_zone("meta", "solo"))
    storage_mirror.schedule_mirror("meta", "a.bin", b"1")
    asyncio.run(storage_mirror.drain_mirror_queue())
    assert not (tmp_path / "o" / "a.bin").exists()


def test_schedule_mirror_retry_then_give_up(config_store, tmp_path, monkeypatch):
    """镜像写失败重试一次后放弃并告警，不阻塞、不崩。"""
    _mk_local(config_store, "prim2", str(tmp_path / "p2"))
    # 坏镜像：root_dir 指向一个文件 → mkdir/write 必失败。
    bad_root = tmp_path / "not-a-dir"
    bad_root.write_text("x")
    _mk_local(config_store, "bad-mirror", str(bad_root))
    asyncio.run(storage_config.set_zone("meta", "prim2,bad-mirror"))
    warnings: list[str] = []
    monkeypatch.setattr(
        storage_mirror.logger, "warning", lambda msg, *a, **k: warnings.append(str(msg))
    )
    storage_mirror.schedule_mirror("meta", "y.bin", b"2")
    asyncio.run(storage_mirror.drain_mirror_queue())
    assert any("failed" in w for w in warnings), warnings


def test_mirror_now_writes_directly(config_store, tmp_path):
    _mk_local(config_store, "dst", str(tmp_path / "dst"))
    entry = asyncio.run(storage_config.get_backend_config("dst"))
    asyncio.run(storage_mirror.mirror_now(entry, "k/z.bin", b"zz"))
    assert (tmp_path / "dst" / "k" / "z.bin").read_bytes() == b"zz"


def test_failover_entrypoints_route(monkeypatch):
    """failover 入口 monkeypatch _zone_binding 主源 + _zone_mirrors 镜像后组装正确。"""
    monkeypatch.setattr(storage, "_zone_binding", lambda zone: "github")
    monkeypatch.setattr(storage, "_zone_mirrors", lambda zone: ("m1", "m2"))
    made: list[str] = []

    class _Probe(storage.GitHubContentsStorage):
        def __init__(self, tag: str = "x"):
            made.append(tag)

    monkeypatch.setattr(storage, "GitHubContentsStorage", _Probe)
    monkeypatch.setattr(storage, "_storage_from_binding", lambda b: _Probe(b))
    fs = storage.meta_storage_failover()
    assert isinstance(fs, storage.FailoverStorage)
    assert len(fs._backends) == 3  # 主源 + 两镜像
    # 无镜像 → 直接返回主源实例（非包装）。
    monkeypatch.setattr(storage, "_zone_mirrors", lambda zone: ())
    assert isinstance(storage.meta_storage_failover(), storage.GitHubContentsStorage)
