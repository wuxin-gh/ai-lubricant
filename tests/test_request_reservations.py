"""request_reservations 幂等性离线测试（fake account client / RateLimiter，无 Redis/PG）。"""

import asyncio

import request_reservations as rr


class FakeAccount:
    def __init__(self):
        self.release_calls = 0

    async def release(self):
        self.release_calls += 1


def test_candidate_reservation_release_is_idempotent():
    acct = FakeAccount()
    res = rr.CandidateReservation(provider_name="p", account_client=acct)
    asyncio.run(res.release())
    asyncio.run(res.release())
    asyncio.run(res.rollback())
    assert acct.release_calls == 1
    assert res.released is True


def test_candidate_reservation_rollback_then_release_single_release():
    acct = FakeAccount()
    res = rr.CandidateReservation(provider_name="p", account_client=acct)
    asyncio.run(res.rollback())
    asyncio.run(res.release())
    assert acct.release_calls == 1
    assert res.rolled_back is True
    assert res.released is True


def test_candidate_reservation_commit_does_not_release():
    acct = FakeAccount()
    res = rr.CandidateReservation(provider_name="p", account_client=acct)
    asyncio.run(res.commit())
    assert res.committed is True
    assert acct.release_calls == 0
    # commit 后仍需显式 release 并发
    asyncio.run(res.release())
    assert acct.release_calls == 1


def test_api_key_reservation_disabled_is_noop():
    res = asyncio.run(rr.ApiKeyReservation.acquire("sk-x", enabled=False))
    assert res.api_key is None
    asyncio.run(res.release())
    asyncio.run(res.release())
    assert res.released is True


def test_api_key_reservation_release_idempotent(monkeypatch):
    released = []

    class FakeRL:
        @staticmethod
        async def acquire(api_key, client_ip=None):
            return {"lease": api_key}

        @staticmethod
        async def release(lease):
            released.append(lease)

    import rate_limiter
    monkeypatch.setattr(rate_limiter, "RateLimiter", FakeRL)

    res = asyncio.run(rr.ApiKeyReservation.acquire("sk-x", enabled=True))
    assert res.lease == {"lease": "sk-x"}
    asyncio.run(res.release())
    asyncio.run(res.release())
    assert released == [{"lease": "sk-x"}]


def test_api_key_reservation_forwards_client_ip(monkeypatch):
    acquired = []

    class FakeRL:
        @staticmethod
        async def acquire(api_key, client_ip=None):
            acquired.append((api_key, client_ip))
            return {"lease": api_key}

        @staticmethod
        async def release(_lease):
            return None

    import rate_limiter
    monkeypatch.setattr(rate_limiter, "RateLimiter", FakeRL)

    asyncio.run(rr.ApiKeyReservation.acquire("sk-x", enabled=True, client_ip="10.0.0.1"))
    assert acquired == [("sk-x", "10.0.0.1")]
