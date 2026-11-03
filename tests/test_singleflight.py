"""providers/singleflight.py 的行为契约。

用户定版模式（2026-11-02）：同 key 并发调用只跑一次，其余等 Future，醒来共享
**同一份结果**；leader 失败则全员拿同一个异常。用于单次有效 refresh_token 渠道
防并发烧号——上游只能被消耗一次。
"""
from __future__ import annotations

import asyncio

import pytest

from providers.singleflight import run_singleflight, inflight_keys


def _run(coro):
    return asyncio.run(coro)


def test_concurrent_calls_execute_once_and_share_result():
    """N 个协程并发同 key → work 只跑一次，全员拿到同一份结果（同一对象）。"""
    calls = {"n": 0}

    async def work():
        calls["n"] += 1
        n = calls["n"]
        # 真挂起点：否则协程一路跑完、根本没有并发窗口。
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        return {"token": f"new-{n}"}

    async def main():
        return await asyncio.gather(*[
            run_singleflight("ch", "acct", work) for _ in range(8)
        ])

    results = _run(main())
    assert calls["n"] == 1, f"并发 {len(results)} 路竟执行了 {calls['n']} 次 work"
    assert all(r is results[0] for r in results), "等待方必须共享 leader 的同一份结果对象"


def test_follower_shares_leader_exception():
    """leader 抛异常 → 等待方拿到**同一个**异常对象，不重跑 work。"""
    calls = {"n": 0}
    boom = RuntimeError("has been used")

    async def work():
        calls["n"] += 1
        await asyncio.sleep(0)
        raise boom

    async def main():
        results = await asyncio.gather(
            *[run_singleflight("ch", "acct", work) for _ in range(4)],
            return_exceptions=True,
        )
        return results

    results = _run(main())
    assert calls["n"] == 1
    errs = [r for r in results if isinstance(r, RuntimeError)]
    assert len(errs) == 4
    assert all(e is boom for e in errs), "全员共享同一个异常对象"


def test_sequential_calls_reexecute():
    """上一飞结束后再调用 → 正常重跑（不缓存结果，语义是并发去重不是 memoize）。"""
    calls = {"n": 0}

    async def work():
        calls["n"] += 1
        return calls["n"]

    async def main():
        first = await run_singleflight("ch", "acct", work)
        second = await run_singleflight("ch", "acct", work)
        return first, second

    a, b = _run(main())
    assert (a, b) == (1, 2)
    assert calls["n"] == 2


def test_different_keys_run_independently():
    """不同 key 互不干扰：各自执行，不共享。"""
    async def work(tag):
        await asyncio.sleep(0)
        return tag

    async def main():
        return await asyncio.gather(
            run_singleflight("ch", "a", lambda: work("A")),
            run_singleflight("ch", "b", lambda: work("B")),
        )

    assert _run(main()) == ["A", "B"]


def test_leader_cancel_propagates_and_table_cleared():
    """leader 被 cancel → 等待方一并失败，in-flight 表清空（下次调用正常起飞）。"""
    started = asyncio.Event()

    async def work():
        started.set()
        await asyncio.sleep(10)

    async def leader():
        return await run_singleflight("ch", "acct", work)

    async def follower():
        return await run_singleflight("ch", "acct", work)

    async def main():
        leader_task = asyncio.create_task(leader())
        await started.wait()
        follower_task = asyncio.create_task(follower())
        await asyncio.sleep(0)
        leader_task.cancel()
        fl = await follower_task
        return fl

    with pytest.raises(asyncio.CancelledError):
        _run(main())
    assert inflight_keys() == [], "取消后 in-flight 表必须清空"


def test_follower_cancel_does_not_disturb_leader():
    """等待方被 cancel：leader 照常跑完，其结果不受影响（shield 语义）。"""
    started = asyncio.Event()
    release = asyncio.Event()

    async def work():
        started.set()
        await release.wait()
        return "done"

    async def main():
        leader_task = asyncio.create_task(run_singleflight("ch", "acct", work))
        await started.wait()
        follower_task = asyncio.create_task(run_singleflight("ch", "acct", work))
        await asyncio.sleep(0)
        follower_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await follower_task
        release.set()
        return await leader_task

    assert _run(main()) == "done"
    assert inflight_keys() == []
