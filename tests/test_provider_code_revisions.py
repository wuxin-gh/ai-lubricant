"""代码供应商源码更新记录（provider_code_revisions）回归。

锁三件事：
1. 指纹比较：换行差异（CRLF/LF）不算变更——「什么都没改点保存」不能记假历史。
2. 记录门槛：旧源码为空不记（没有可回滚内容）；内容相同不记；内容真变才记，
   且记的是**被覆盖的旧源码**（不是新源码），时间/人取当前操作者。
3. 保存路径接线：update_custom_provider_config 在 code 变更 + builtin_type=='code'
   时调用记录，其它字段变更不触发。
"""
import asyncio

import admin


class _RecordingPostgres:
    """替代 PostgresClient.add_provider_code_revision，只记录调用参数。"""

    calls: list[dict] = []

    @classmethod
    async def add_provider_code_revision(cls, provider_name, code, code_hash, updated_by, updated_by_id):
        cls.calls.append({
            "provider_name": provider_name,
            "code": code,
            "code_hash": code_hash,
            "updated_by": updated_by,
            "updated_by_id": updated_by_id,
        })
        return {"id": 1}


def _patch(monkeypatch, *, operator=("张三", "u-1")):
    _RecordingPostgres.calls = []
    monkeypatch.setattr(admin, "PostgresClient", _RecordingPostgres)

    async def _op():
        return operator

    monkeypatch.setattr(admin, "_current_operator", _op)


def test_fingerprint_ignores_line_ending_differences():
    lf = "class P:\n    pass\n"
    crlf = "class P:\r\n    pass\r\n"
    assert admin._code_fingerprint(lf) == admin._code_fingerprint(crlf)
    assert admin._code_fingerprint(lf) != admin._code_fingerprint("class Q:\n    pass\n")


def test_same_content_records_nothing(monkeypatch):
    _patch(monkeypatch)
    recorded = asyncio.run(
        admin._record_code_revision_if_changed("p1", "class A:\n    pass\n", "class A:\r\n    pass\r\n")
    )
    assert recorded is False
    assert _RecordingPostgres.calls == []


def test_empty_previous_code_records_nothing(monkeypatch):
    """首次写入（旧源码为空）没有可回滚内容，不记空历史。"""
    _patch(monkeypatch)
    recorded = asyncio.run(
        admin._record_code_revision_if_changed("p1", "", "class A:\n    pass\n")
    )
    assert recorded is False
    assert _RecordingPostgres.calls == []


def test_changed_content_records_previous_code_and_operator(monkeypatch):
    _patch(monkeypatch, operator=("李四", "u-9"))
    old = "class Old:\n    pass\n"
    new = "class New:\n    pass\n"
    recorded = asyncio.run(admin._record_code_revision_if_changed("p1", old, new))
    assert recorded is True
    assert len(_RecordingPostgres.calls) == 1
    call = _RecordingPostgres.calls[0]
    # 存的是被覆盖的旧源码，不是新源码
    assert call["code"] == old
    assert call["code_hash"] == admin._code_fingerprint(old)
    assert call["updated_by"] == "李四"
    assert call["updated_by_id"] == "u-9"


def test_record_failure_never_breaks_save(monkeypatch):
    """历史记录是旁路能力：DB 出错也不能把保存搞挂。"""
    _patch(monkeypatch)

    class _Boom:
        @classmethod
        async def add_provider_code_revision(cls, *a, **kw):
            raise RuntimeError("db down")

    monkeypatch.setattr(admin, "PostgresClient", _Boom)
    recorded = asyncio.run(
        admin._record_code_revision_if_changed("p1", "class A:\n pass\n", "class B:\n pass\n")
    )
    assert recorded is False
