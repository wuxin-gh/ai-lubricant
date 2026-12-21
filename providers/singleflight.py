"""并发单飞（singleflight）：同 key 并发调用只跑一次，其余等结果共享。

模式（用户定版 2026-11-02）：
- 第一个到达的协程**真执行** work；
- 并发到达的其余协程**等同一个 Future**，完成后**全部拿到同一份结果**——
  不重跑、不二次判断、不需要「最近刷新结果」之类的跨实例表；
- work 抛异常时等待方同样拿到该异常（共享失败语义，等待方无需自己重试）。

用途：单次有效 refresh_token 的渠道（华为 STS 系等）防并发烧号——体检循环 /
聊天 401 强刷 / 定时动作 / 手动刷新授权四路并发时，上游只能被消耗一次。

进程内实现，key = (group, ident)。**注意**：拆分部署（main + llm-gateway 多 worker +
llm-scheduler）下各进程的单飞互相看不见，账号换票的跨进程互斥要用
``providers/dist_lock.py``（Redis 锁）。
"""
from __future__ import annotations

import asyncio
from typing import Any, Callable, Coroutine

# key -> 在飞 Future。
# 「set 结果」与「摘表」之间**不能有 await**：否则新调用者会看到「表里没有、
# 结果还没 set」的空窗而另起一飞——对单次有效 token 就是二次消耗。实现上把
# work 包进 _leader_flow：它返回/抛出时 Future 已定，leader 只再同步 pop 表。
_INFLIGHT: dict[tuple[str, str], asyncio.Future] = {}


async def _leader_flow(fut: asyncio.Future,
                       work: Callable[[], Coroutine[Any, Any, Any]]) -> Any:
    """执行 work 并把结果/异常广播进 fut；返回值原样给 leader。"""
    try:
        result = await work()
    except BaseException as exc:  # noqa: BLE001 - 异常语义原样广播给等待方
        if not fut.done():
            fut.set_exception(exc)
        raise
    if not fut.done():
        fut.set_result(result)
    return result


async def run_singleflight(group: str, ident: str,
                           work: Callable[[], Coroutine[Any, Any, Any]]) -> Any:
    """同 (group, ident) 并发只执行一次 work，其余协程等待并共享同一结果/异常。

    - 首个到达：建 Future 入表，await work()；成功/失败都广播给等待方。
    - 后续到达：await 同一个 Future，拿到**同一份**结果（同一对象）或**同一个**异常。
      用 shield 包裹：等待方自己被 cancel 时不牵连持飞方（持飞方正在消耗上游，
      取消它反而制造「轮换结果丢失」）。
    - 持飞方被 cancel：Future 以 CancelledError 收场，等待方一并失败——语义是
      「这把刷新没做成」，由外层请求重试兜底。
    """
    key = (str(group or ""), str(ident or ""))
    fut = _INFLIGHT.get(key)
    if fut is not None:
        return await asyncio.shield(fut)
    fut = asyncio.get_running_loop().create_future()
    _INFLIGHT[key] = fut
    try:
        return await _leader_flow(fut, work)
    finally:
        # _leader_flow 返回/抛出时 fut 已定，这里同步摘表——无 await 空窗。
        _INFLIGHT.pop(key, None)


def inflight_keys() -> list[tuple[str, str]]:
    """观测用：当前在飞的 key 列表（测试/诊断）。"""
    return list(_INFLIGHT.keys())
