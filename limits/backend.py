"""Storage backends for runtime limit counters."""

from __future__ import annotations

import json
import random
import time
from datetime import datetime, timedelta, timezone

from loguru import logger


class RedisLimitBackend:
    """Small Redis helper for sliding counters and expiring concurrency leases."""

    @staticmethod
    def redis():
        try:
            from rd import JdbcClient
            return JdbcClient.redis
        except Exception:
            return None

    @classmethod
    def _key(cls, key: str) -> str:
        """拼接 Redis 客户端的 key 前缀。

        coredis 原生方法（scan_iter/pipeline/ttl/keys 等）不会经过
        RedisJdbc.get_key 加前缀，只有被显式覆写的方法（get/set/...）才加。
        因此所有直接走原生方法的 key 都必须在这里显式补前缀，否则读写不对称。
        """
        redis = cls.redis()
        prefix = getattr(redis, "prefix_key", None)
        if prefix:
            return f"{prefix}:{key}"
        return key

    @classmethod
    def _bare_key(cls, key: str) -> str:
        """把 scan 返回的带前缀 key 还原成裸 key（供覆写方法 get/set/delete 使用）。"""
        redis = cls.redis()
        prefix = getattr(redis, "prefix_key", None)
        if prefix and key.startswith(f"{prefix}:"):
            return key[len(prefix) + 1:]
        return key

    # ==================== 冻结索引（渠道级 / 账号级 / 模型级） ====================
    # 目的：查询"哪些渠道/账号/模型被冻结"时，只读该渠道范围的索引集合 + 精确 key 校验，
    # 彻底避免全库 SCAN（SCAN MATCH 无论命中几个 key 都要遍历整库）。
    # 索引集合（成员就是冻结主体，key 存在性由精确 cooldown key 的 TTL 最终裁定）：
    #   limit:cooldown_index:providers            成员 = {provider}          有任一冻结的渠道
    #   limit:cooldown_index:{provider}:accounts  成员 = {username}          账号级冻结
    #   limit:cooldown_index:{provider}:models    成员 = {username}\x1f{m}   账号-模型级冻结
    # 冷却 key 会随 TTL 自然过期，索引成员因此可能残留；读取时按精确 key TTL 惰性 SREM 清理，
    # 保证展示自愈。是否冻结的权威判定始终以精确 cooldown key 的 TTL 为准，索引仅用于缩小扫描范围。
    # 注意：sadd/srem/smembers/scard 是 coredis 原生方法，不经 RedisJdbc.get_key 加前缀，
    # 因此这里所有索引 key 都必须显式走 cls._key() 补前缀（与 _key 文档一致）。

    _INDEX_PROVIDERS = "limit:cooldown_index:providers"
    _MODEL_SEP = "\x1f"

    @classmethod
    def _index_accounts_key(cls, provider: str) -> str:
        return f"limit:cooldown_index:{provider}:accounts"

    @classmethod
    def _index_models_key(cls, provider: str) -> str:
        return f"limit:cooldown_index:{provider}:models"

    @classmethod
    async def _index_mark(cls, provider: str, username: str, model: str | None) -> None:
        """写入冻结索引：账号级传 model=None，账号-模型级传具体 model。"""
        redis = cls.redis()
        if redis is None or not provider or not username:
            return
        try:
            if model is None:
                await redis.sadd(cls._key(cls._index_accounts_key(provider)), [username])
            elif model:
                await redis.sadd(
                    cls._key(cls._index_models_key(provider)),
                    [f"{username}{cls._MODEL_SEP}{model}"],
                )
            await redis.sadd(cls._key(cls._INDEX_PROVIDERS), [provider])
        except Exception:
            pass

    @classmethod
    async def _index_unmark_account(cls, provider: str, username: str) -> None:
        """清除账号级 + 该账号所有模型级索引成员；若渠道再无冻结成员则从渠道索引摘除。"""
        redis = cls.redis()
        if redis is None or not provider or not username:
            return
        acc_key = cls._key(cls._index_accounts_key(provider))
        mdl_key = cls._key(cls._index_models_key(provider))
        try:
            await redis.srem(acc_key, [username])
            # 移除该账号名下的所有模型级成员（成员形如 {username}\x1f{model}）
            members = await redis.smembers(mdl_key)
            prefix = f"{username}{cls._MODEL_SEP}"
            to_remove = []
            for m in members or []:
                if isinstance(m, bytes):
                    m = m.decode("utf-8", errors="replace")
                if str(m).startswith(prefix):
                    to_remove.append(str(m))
            if to_remove:
                await redis.srem(mdl_key, to_remove)
            await cls._index_prune_provider(provider)
        except Exception:
            pass

    @classmethod
    async def _index_unmark_model(cls, provider: str, username: str, model: str) -> None:
        redis = cls.redis()
        if redis is None or not provider or not username or not model:
            return
        try:
            await redis.srem(
                cls._key(cls._index_models_key(provider)),
                [f"{username}{cls._MODEL_SEP}{model}"],
            )
            await cls._index_prune_provider(provider)
        except Exception:
            pass

    @classmethod
    async def _index_clear_provider(cls, provider: str) -> None:
        """整渠道解冻：删除该渠道的账号 / 模型索引集合，并从渠道索引摘除。"""
        redis = cls.redis()
        if redis is None or not provider:
            return
        try:
            await redis.delete(cls._index_accounts_key(provider))
            await redis.delete(cls._index_models_key(provider))
            await redis.srem(cls._key(cls._INDEX_PROVIDERS), [provider])
        except Exception:
            pass

    @classmethod
    async def _index_prune_provider(cls, provider: str) -> None:
        """若渠道的账号索引与模型索引都空了，则把渠道从 providers 索引里摘除。"""
        redis = cls.redis()
        if redis is None or not provider:
            return
        try:
            acc = await redis.scard(cls._key(cls._index_accounts_key(provider)))
            mdl = await redis.scard(cls._key(cls._index_models_key(provider)))
            if not int(acc or 0) and not int(mdl or 0):
                await redis.srem(cls._key(cls._INDEX_PROVIDERS), [provider])
        except Exception:
            pass

    @classmethod
    async def count_events(cls, key: str, window_seconds: int) -> int | None:
        redis = cls.redis()
        if redis is None:
            return None
        redis_key = f"limit:events:{key}"
        now = time.time()
        try:
            await redis.zremrangebyscore(redis_key, 0, now - window_seconds)
            return int(await redis.zcard(redis_key) or 0)
        except Exception:
            return None

    @classmethod
    async def record_event(cls, key: str, window_seconds: int, amount: int = 1) -> None:
        redis = cls.redis()
        if redis is None:
            return
        redis_key = f"limit:events:{key}"
        now = time.time()
        try:
            await redis.zremrangebyscore(redis_key, 0, now - window_seconds)
            await redis.zadd(redis_key, {f"{now}:{amount}:{random.random()}": now})
            await redis.expire(redis_key, window_seconds + 60)
        except Exception:
            pass

    @classmethod
    async def try_record_event(cls, key: str, window_seconds: int, limit: int, amount: int = 1) -> bool | None:
        if limit <= 0:
            await cls.record_event(key, window_seconds, amount)
            return True
        redis = cls.redis()
        if redis is None:
            return None
        redis_key = f"limit:events:{key}"
        now = time.time()
        member = f"{now}:{amount}:{random.random()}"
        script = """
        redis.call('ZREMRANGEBYSCORE', KEYS[1], 0, ARGV[1] - ARGV[2])
        local count = redis.call('ZCARD', KEYS[1])
        if count >= tonumber(ARGV[3]) then
            return 0
        end
        redis.call('ZADD', KEYS[1], ARGV[1], ARGV[4])
        redis.call('EXPIRE', KEYS[1], ARGV[2] + 60)
        return 1
        """
        try:
            result = await redis.eval(script, keys=[redis_key], args=[now, window_seconds, limit, member])
            return bool(int(result))
        except Exception:
            return None

    # ==================== 固定窗口计数（触线即冻结用）====================
    # 语义：INCR/INCRBY 累加，首次写时 EXPIRE 设窗口长；TTL 即剩余窗口秒数（也就是触线后应冻结的时长）。
    # 与滑动窗口（events/*）分离：这套只服务"只要请求了就计数、越线冻结"的账号/API Key 限流。
    # 用 eval 保证 INCR+EXPIRE 原子，且显式走 cls._key() 补前缀（eval 不经 RedisJdbc.get_key）。

    @classmethod
    async def incr_window(cls, key: str, ttl_seconds: int, amount: int = 1) -> tuple[int, int] | None:
        """固定窗口累加。返回 (累加后的值, 当前 TTL 秒)；无 Redis 返回 None。

        首次创建 key 时设 EXPIRE=ttl_seconds；后续 INCR 不重置 TTL（窗口从首个请求算起）。
        """
        redis = cls.redis()
        if redis is None:
            return None
        redis_key = cls._key(f"limit:window:{key}")
        script = """
        local v = redis.call('INCRBY', KEYS[1], ARGV[1])
        if v == tonumber(ARGV[1]) then
            redis.call('EXPIRE', KEYS[1], ARGV[2])
        end
        local ttl = redis.call('TTL', KEYS[1])
        return {v, ttl}
        """
        try:
            result = await redis.eval(script, keys=[redis_key], args=[amount, ttl_seconds])
            count = int(result[0])
            ttl = int(result[1])
            # ttl 可能是 -1（无过期，异常）/-2（不存在）；兜底成窗口长，避免冻结时长算成负数
            if ttl < 0:
                ttl = ttl_seconds
            return count, ttl
        except Exception:
            return None

    @classmethod
    async def incrby_window(cls, key: str, amount: int, ttl_seconds: int) -> tuple[int, int] | None:
        """固定窗口按量累加（token 用）。语义同 incr_window。"""
        if amount <= 0:
            return None
        return await cls.incr_window(key, ttl_seconds, amount)

    @classmethod
    async def check_and_add_ip(
        cls,
        key: str,
        ip: str,
        limit: int,
        ttl_seconds: int,
    ) -> tuple[bool, int] | None:
        """原子判定并记录客户端 IP，返回 ``(是否放行, 当前去重 IP 数)``。

        IP 已存在时直接放行；新 IP 未达上限时加入集合，首个 IP 启动固定窗口；
        已达上限时拒绝且不修改集合。Redis 不可用或执行失败时返回 ``None``，
        由调用方按现有限流策略 fail-open。
        """
        redis = cls.redis()
        if redis is None or not ip or limit <= 0:
            return None
        redis_key = cls._key(f"limit:ipset:{key}")
        script = """
        if redis.call('SISMEMBER', KEYS[1], ARGV[1]) == 1 then
          return {1, redis.call('SCARD', KEYS[1])}
        end
        local count = redis.call('SCARD', KEYS[1])
        if count >= tonumber(ARGV[2]) then
          return {0, count}
        end
        redis.call('SADD', KEYS[1], ARGV[1])
        if count == 0 then redis.call('EXPIRE', KEYS[1], ARGV[3]) end
        return {1, redis.call('SCARD', KEYS[1])}
        """
        try:
            result = await redis.eval(
                script,
                keys=[redis_key],
                args=[ip, limit, max(1, ttl_seconds)],
            )
            return bool(int(result[0])), int(result[1])
        except Exception:
            return None

    @classmethod
    async def set_cardinality(cls, key: str) -> int | None:
        """读取固定窗口 IP 集合当前去重数（展示用）。"""
        redis = cls.redis()
        if redis is None:
            return None
        try:
            return int(await redis.scard(cls._key(f"limit:ipset:{key}")))
        except Exception:
            return None

    @classmethod
    async def record_tpm_and_freeze(
        cls,
        *,
        account_key: str,
        model_id: str,
        tokens: int,
        ttl_seconds: int,
        account_limit: int,
        model_limit: int,
        account_freeze_key: str,
        model_freeze_key: str,
    ) -> dict | None:
        """原子累加账号/模型 TPM，并在触线时同时写冻结 Key。"""
        if tokens <= 0:
            return None
        redis = cls.redis()
        if redis is None:
            return None
        account_window = cls._key(f"limit:window:{account_key}:tpm")
        model_window = cls._key(f"limit:window:model:{model_id}:tpm")
        account_freeze = cls._key(account_freeze_key)
        model_freeze = cls._key(model_freeze_key)
        script = """
        local amount = tonumber(ARGV[1])
        local ttl_seconds = tonumber(ARGV[2])
        local account_limit = tonumber(ARGV[3])
        local model_limit = tonumber(ARGV[4])
        local account_used = 0
        local model_used = 0
        local account_ttl = 0
        local model_ttl = 0

        if account_limit > 0 then
            account_used = redis.call('INCRBY', KEYS[1], amount)
            if account_used == amount then redis.call('EXPIRE', KEYS[1], ttl_seconds) end
            account_ttl = redis.call('TTL', KEYS[1])
            if account_used >= account_limit and account_ttl > 0 then
                redis.call('SET', KEYS[3], 'tpm', 'EX', account_ttl)
            end
        end
        if model_limit > 0 then
            model_used = redis.call('INCRBY', KEYS[2], amount)
            if model_used == amount then redis.call('EXPIRE', KEYS[2], ttl_seconds) end
            model_ttl = redis.call('TTL', KEYS[2])
            if model_used >= model_limit and model_ttl > 0 then
                redis.call('SET', KEYS[4], 'tpm', 'EX', model_ttl)
            end
        end
        return {account_used, account_ttl, model_used, model_ttl}
        """
        try:
            result = await redis.eval(
                script,
                keys=[account_window, model_window, account_freeze, model_freeze],
                args=[tokens, ttl_seconds, account_limit, model_limit],
            )
            return {
                "account_used": int(result[0] or 0),
                "account_ttl": max(0, int(result[1] or 0)),
                "model_used": int(result[2] or 0),
                "model_ttl": max(0, int(result[3] or 0)),
            }
        except Exception:
            return None

    @classmethod
    async def record_model_tpm_window(
        cls,
        model_id: str,
        tokens: int,
        ttl_seconds: int = 60,
    ) -> tuple[int, int] | None:
        """响应后原子累加模型固定窗口 token；TTL 从本窗口首次 token 回写开始计算。"""
        return await cls.incrby_window(f"model:{model_id}:tpm", tokens, ttl_seconds)

    @classmethod
    async def get_api_key_block_until(cls, subject: str, field: str) -> float | None:
        """从 Redis 固定窗口 TTL 推算 API Key block 到期时间戳。

        RateLimiter.acquire 对窗口做 incr 后，越线时在内存记 blocked_until=now+ttl 并广播。
        权威剩余时间就是窗口 key 的 TTL；窗口消失或无 TTL 时返回 None。
        """
        used, ttl = await cls.get_window(f"api-key:{subject}:{field}")
        if used <= 0 or ttl <= 0:
            return None
        return time.time() + float(ttl)

    @classmethod
    async def get_model_tpm_cooldown_until(cls, model_id: str) -> float | None:
        """从 Redis 模型 TPM 窗口的 TTL 推算冷却到期时间戳。"""
        if not model_id:
            return None
        used, ttl = await cls.get_window(f"model:{model_id}:tpm")
        if used <= 0 or ttl <= 0:
            return None
        return time.time() + float(ttl)

    @classmethod
    async def list_model_tpm_windows(cls) -> list[tuple[str, int, int]]:
        """启动恢复用：返回仍存活的模型 TPM 窗口 (model_id, used, ttl)。不进请求热路径。"""
        redis = cls.redis()
        if redis is None:
            return []
        prefix = cls._key("limit:window:model:")
        suffix = ":tpm"
        result: list[tuple[str, int, int]] = []
        try:
            async for raw_key in redis.scan_iter(match=f"{prefix}*{suffix}", count=200):
                if isinstance(raw_key, bytes):
                    raw_key = raw_key.decode("utf-8", errors="replace")
                full_key = str(raw_key)
                if not full_key.startswith(prefix) or not full_key.endswith(suffix):
                    continue
                model_id = full_key[len(prefix):-len(suffix)]
                if not model_id:
                    continue
                bare_key = cls._bare_key(full_key)
                raw_value = await redis.get(bare_key)
                ttl = await redis.ttl(full_key)
                used = int(raw_value or 0)
                remaining = int(ttl or 0)
                if used > 0 and remaining > 0:
                    result.append((model_id, used, remaining))
        except Exception:
            return []
        return result

    @classmethod
    async def get_window(cls, key: str) -> tuple[int, int]:
        """读固定窗口当前 (值, 剩余TTL秒)；不存在返回 (0, 0)。仅用于展示，不建议放热路径。"""
        redis = cls.redis()
        if redis is None:
            return 0, 0
        redis_key = cls._key(f"limit:window:{key}")
        try:
            raw = await redis.get(f"limit:window:{key}")
            value = int(raw) if raw is not None else 0
            ttl = await redis.ttl(redis_key)
            ttl = int(ttl) if isinstance(ttl, (int, float)) and ttl > 0 else 0
            return value, ttl
        except Exception:
            return 0, 0

    @classmethod
    async def get_account_rpd_used(cls, account_key: str) -> tuple[int, int]:
        """读账号 RPD 固定窗口当前 (已用值, 剩余TTL秒)；不存在返回 (0, 0)。仅用于展示。

        对应 reserve_account_limits 中的 ``limit:account-reserve:{account_key}:rpd``
        （INCR 累加，TTL=86400）。account_key 由 LimitSubject.account_key 生成。
        """
        redis = cls.redis()
        if redis is None:
            return 0, 0
        bare_key = f"limit:account-reserve:{account_key}:rpd"
        redis_key = cls._key(bare_key)
        try:
            raw = await redis.get(bare_key)
            value = int(raw) if raw is not None else 0
            ttl = await redis.ttl(redis_key)
            ttl = int(ttl) if isinstance(ttl, (int, float)) and ttl > 0 else 0
            return value, ttl
        except Exception:
            return 0, 0

    @classmethod
    async def batch_get_account_rpd(cls, account_keys: list[str]) -> dict[str, int]:
        """批量读多个账号的 RPD 已用值（给渠道详情页用）。

        单次 pipeline（GET），替代逐账号 Redis 调用。返回 {account_key: used}；
        不存在或 Redis 不可用的账号不进结果（调用方按缺省 0 处理）。
        """
        redis = cls.redis()
        if redis is None or not account_keys:
            return {}
        try:
            bare_keys = [f"limit:account-reserve:{k}:rpd" for k in account_keys]
            full_keys = [cls._key(k) for k in bare_keys]

            async with redis.pipeline(transaction=False) as pipe:
                for key in full_keys:
                    pipe.get(key)

            result: dict[str, int] = {}
            raw_results = pipe._results or ()
            for i, account_key in enumerate(account_keys):
                raw = raw_results[i] if i < len(raw_results) else None
                if raw is None:
                    continue
                if isinstance(raw, bytes):
                    raw = raw.decode("utf-8")
                try:
                    used = int(raw)
                except (TypeError, ValueError):
                    continue
                if used > 0:
                    result[account_key] = used
            return result
        except Exception:
            return {}

    @classmethod
    async def reserve_account_limits(
        cls,
        account_key: str,
        lease_id: str,
        *,
        freeze_key: str,
        model_freeze_key: str,
        account_model_freeze_key: str,
        concurrent_limit: int = 0,
        concurrency_ttl: int = 900,
        rpm_limit: int = 0,
        rpm_ttl: int = 60,
        rpd_limit: int = 0,
        rpd_ttl: int = 86400,
    ) -> dict | None:
        """原子预占账号并发与请求窗口；触线请求放行并在 Lua 内冻结后续请求。"""
        redis = cls.redis()
        if redis is None:
            return None
        base = f"limit:account-reserve:{account_key}"
        concurrency_key = cls._key(f"{base}:concurrency")
        rpm_key = cls._key(f"{base}:rpm")
        rpd_key = cls._key(f"{base}:rpd")
        freeze_redis_key = cls._key(freeze_key)
        model_freeze_redis_key = cls._key(model_freeze_key)
        account_model_freeze_redis_key = cls._key(account_model_freeze_key)
        now = time.time()
        script = """
        local freeze_ttl = redis.call('TTL', KEYS[4])
        if freeze_ttl > 0 then
            return {0, 'frozen', freeze_ttl, 0, 0}
        end
        local model_freeze_ttl = redis.call('TTL', KEYS[5])
        if model_freeze_ttl > 0 then
            return {0, 'model_frozen', model_freeze_ttl, 0, 0}
        end
        local account_model_freeze_ttl = redis.call('TTL', KEYS[6])
        if account_model_freeze_ttl > 0 then
            return {0, 'account_model_frozen', account_model_freeze_ttl, 0, 0}
        end

        local concurrent_limit = tonumber(ARGV[2])
        if concurrent_limit > 0 then
            redis.call('ZREMRANGEBYSCORE', KEYS[1], 0, ARGV[1])
            local concurrent_used = redis.call('ZCARD', KEYS[1])
            if concurrent_used >= concurrent_limit then
                local earliest = redis.call('ZRANGE', KEYS[1], 0, 0, 'WITHSCORES')
                local retry_after = 1
                if earliest[2] then
                    retry_after = math.max(1, math.ceil(tonumber(earliest[2]) - tonumber(ARGV[1])))
                end
                return {0, 'concurrent', retry_after, 0, 0, concurrent_used, 0}
            end
        end

        local rpm = 0
        local rpd = 0
        local freeze_reason = ''
        local freeze_for = 0
        local rpm_limit = tonumber(ARGV[5])
        local rpd_limit = tonumber(ARGV[7])

        if rpm_limit > 0 then
            rpm = redis.call('INCR', KEYS[2])
            if rpm == 1 then redis.call('EXPIRE', KEYS[2], ARGV[6]) end
            if rpm >= rpm_limit then
                freeze_reason = 'rpm'
                freeze_for = redis.call('TTL', KEYS[2])
            end
        end
        if rpd_limit > 0 then
            rpd = redis.call('INCR', KEYS[3])
            if rpd == 1 then redis.call('EXPIRE', KEYS[3], ARGV[8]) end
            if rpd >= rpd_limit then
                local ttl = redis.call('TTL', KEYS[3])
                if freeze_for == 0 or ttl > freeze_for then
                    freeze_reason = 'rpd'
                    freeze_for = ttl
                end
            end
        end

        if freeze_for > 0 then
            redis.call('SET', KEYS[4], freeze_reason, 'EX', freeze_for)
        end
        local lease_expires_at = 0
        if concurrent_limit > 0 then
            lease_expires_at = tonumber(ARGV[1]) + tonumber(ARGV[3])
            redis.call('ZADD', KEYS[1], lease_expires_at, ARGV[4])
            redis.call('EXPIRE', KEYS[1], tonumber(ARGV[3]) + 60)
        end
        return {1, freeze_reason, freeze_for, rpm, rpd, 0, lease_expires_at}
        """
        try:
            result = await redis.eval(
                script,
                keys=[
                    concurrency_key,
                    rpm_key,
                    rpd_key,
                    freeze_redis_key,
                    model_freeze_redis_key,
                    account_model_freeze_redis_key,
                ],
                args=[
                    now,
                    concurrent_limit,
                    concurrency_ttl,
                    lease_id,
                    rpm_limit,
                    rpm_ttl,
                    rpd_limit,
                    rpd_ttl,
                ],
            )
            reason = str(result[1] or "")
            raw_ttl = max(0, int(result[2] or 0))
            return {
                "allowed": bool(int(result[0])),
                "reason": reason,
                "ttl": 0 if reason == "concurrent" else raw_ttl,
                "retry_after": raw_ttl if reason == "concurrent" else 0,
                "rpm": int(result[3] or 0),
                "rpd": int(result[4] or 0),
                "concurrent_used": int(result[5] or 0) if len(result) > 5 else 0,
                "lease_expires_at": float(result[6] or 0) if len(result) > 6 else 0,
            }
        except Exception:
            return None

    @classmethod
    async def renew_account_reservation(
        cls,
        account_key: str,
        lease_id: str,
        ttl_seconds: int,
    ) -> float | None:
        redis = cls.redis()
        if redis is None or not lease_id or ttl_seconds <= 0:
            return None
        key = cls._key(f"limit:account-reserve:{account_key}:concurrency")
        now = time.time()
        script = """
        if redis.call('ZSCORE', KEYS[1], ARGV[1]) == false then
            return 0
        end
        local expires_at = tonumber(ARGV[2]) + tonumber(ARGV[3])
        redis.call('ZADD', KEYS[1], expires_at, ARGV[1])
        redis.call('EXPIRE', KEYS[1], tonumber(ARGV[3]) + 60)
        return expires_at
        """
        try:
            result = await redis.eval(script, keys=[key], args=[lease_id, now, ttl_seconds])
            expires_at = float(result or 0)
            return expires_at if expires_at > 0 else None
        except Exception:
            return None

    @classmethod
    async def release_account_reservation(cls, account_key: str, lease_id: str) -> bool | None:
        redis = cls.redis()
        if redis is None or not lease_id:
            return None
        key = cls._key(f"limit:account-reserve:{account_key}:concurrency")
        try:
            return bool(await redis.zrem(key, lease_id))
        except Exception:
            return None

    @classmethod
    async def acquire_concurrency(cls, key: str, limit: int, lease_id: str, ttl_seconds: int = 3600) -> bool | None:
        if limit <= 0:
            return True
        redis = cls.redis()
        if redis is None:
            return None
        redis_key = f"limit:concurrency:{key}"
        now = time.time()
        script = """
        redis.call('ZREMRANGEBYSCORE', KEYS[1], 0, ARGV[1])
        local count = redis.call('ZCARD', KEYS[1])
        if count >= tonumber(ARGV[2]) then
            return 0
        end
        redis.call('ZADD', KEYS[1], ARGV[3], ARGV[4])
        redis.call('EXPIRE', KEYS[1], ARGV[5])
        return 1
        """
        try:
            result = await redis.eval(
                script,
                keys=[redis_key],
                args=[now, limit, now + ttl_seconds, lease_id, ttl_seconds + 60],
            )
            return bool(int(result))
        except Exception:
            return None

    @classmethod
    async def release_concurrency(cls, key: str, lease_id: str) -> None:
        redis = cls.redis()
        if redis is None:
            return
        try:
            await redis.zrem(f"limit:concurrency:{key}", lease_id)
        except Exception:
            pass

    @classmethod
    async def concurrency_used(cls, key: str) -> int | None:
        redis = cls.redis()
        if redis is None:
            return None
        redis_key = f"limit:concurrency:{key}"
        now = time.time()
        try:
            await redis.zremrangebyscore(redis_key, 0, now)
            return int(await redis.zcard(redis_key) or 0)
        except Exception:
            return None

    @classmethod
    async def set_account_cooldown(cls, provider: str, username: str, seconds: int, reason: str = "") -> None:
        """记账号限频冷却到 Redis；TTL 即剩余冷却时间，value 仅保存冷却原因。"""
        redis = cls.redis()
        if redis is None or seconds <= 0:
            return
        try:
            await redis.set(
                f"limit:cooldown:{provider}:{username}",
                reason or "",
                ex=seconds,
            )
            await cls._index_mark(provider, username, None)
        except Exception:
            pass

    @classmethod
    async def get_account_cooldown_info(cls, provider: str, username: str) -> dict | None:
        """读取账号冷却信息；TTL 是权威剩余时间，value 为原因；兼容旧版时间戳/JSON 值。"""
        redis = cls.redis()
        if redis is None:
            return None
        key = f"limit:cooldown:{provider}:{username}"
        try:
            raw = await redis.get(key)
            ttl = await redis.ttl(cls._key(key))
            remaining = int(ttl) if isinstance(ttl, (int, float)) and ttl > 0 else 0
            if remaining <= 0:
                return None
            if isinstance(raw, bytes):
                raw = raw.decode("utf-8")
            value = str(raw or "")
            reason = value
            # 兼容旧格式：value 是 JSON({until, reason}) 或纯 until 时间戳。
            if value.strip().startswith("{"):
                try:
                    data = json.loads(value)
                    reason = str(data.get("reason") or "")
                except Exception:
                    reason = ""
            else:
                try:
                    float(value)
                    reason = ""
                except (TypeError, ValueError):
                    pass
            return {"until": time.time() + remaining, "remaining": remaining, "reason": reason}
        except Exception:
            return None

    @classmethod
    async def get_account_cooldown_until(cls, provider: str, username: str) -> float | None:
        """读取账号冷却到期时间戳；不在冷却中返回 None。"""
        info = await cls.get_account_cooldown_info(provider, username)
        return float(info["until"]) if info else None

    @classmethod
    async def clear_account_cooldown(cls, provider: str, username: str) -> None:
        """清除账号冷却状态（解冻）——账号级 + 该账号所有模型级冷却键一并清除。"""
        redis = cls.redis()
        if redis is None:
            return
        try:
            await redis.delete(f"limit:cooldown:{provider}:{username}")
        except Exception:
            pass
        # 一并清除该账号的模型级冷却键 limit:cooldown:{provider}:{username}:model:*
        pattern = cls._key(f"limit:cooldown:{provider}:{username}:model:*")
        try:
            bare_keys: list[str] = []
            async for key in redis.scan_iter(match=pattern, count=200):
                if isinstance(key, bytes):
                    key = key.decode("utf-8", errors="replace")
                bare_keys.append(cls._bare_key(str(key)))
            if bare_keys:
                try:
                    await redis.delete(*bare_keys)
                except Exception:
                    for k in bare_keys:
                        try:
                            await redis.delete(k)
                        except Exception:
                            pass
        except Exception as exc:
            logger.warning(f"[RedisLimitBackend] 清除 {provider}:{username} 模型级冷却失败: {exc}")
        # 同步摘除该账号的冻结索引（账号级 + 名下所有模型级）
        await cls._index_unmark_account(provider, username)

    @classmethod
    async def clear_all_provider_cooldowns(cls, provider: str) -> int:
        """批量清除某个渠道的所有冷却键（账号级 + 模型级）。

        Redis key 命名：
        - 账号级：limit:cooldown:{provider}:{username}
        - 模型级：limit:cooldown:{provider}:{username}:model:{model}

        使用 SCAN + DEL 避免阻塞 Redis。
        """
        redis = cls.redis()
        if redis is None:
            return 0
        deleted = 0
        pattern = cls._key(f"limit:cooldown:{provider}:*")
        try:
            keys: list[str] = []
            async for key in redis.scan_iter(match=pattern, count=200):
                if isinstance(key, bytes):
                    key = key.decode("utf-8", errors="replace")
                keys.append(str(key))
            if keys:
                bare_keys = [cls._bare_key(k) for k in keys]
                try:
                    await redis.delete(*bare_keys)
                    deleted = len(bare_keys)
                except Exception:
                    # DELETE 可能因 key 已被 TTL 清除而部分失败，逐个再补一次
                    for k in bare_keys:
                        try:
                            await redis.delete(k)
                            deleted += 1
                        except Exception:
                            pass
        except Exception as exc:
            logger.warning(f"[RedisLimitBackend] 批量清除 {provider} 冷却失败: {exc}")
        # 整渠道解冻：清空该渠道的冻结索引集合
        await cls._index_clear_provider(provider)
        return deleted

    @classmethod
    async def get_account_cooldown_remaining(cls, provider: str, username: str) -> int:
        """直接以 Redis TTL 作为剩余冷却秒数；非冷却或无 Redis 返回 0。"""
        info = await cls.get_account_cooldown_info(provider, username)
        return int(info["remaining"]) if info else 0

    @classmethod
    async def set_account_model_cooldown(cls, provider: str, username: str, model: str, seconds: int, reason: str = "") -> None:
        """记账号+模型限频冷却到 Redis；TTL 即剩余冷却时间，value 仅保存冷却原因。"""
        redis = cls.redis()
        if redis is None or seconds <= 0:
            return
        try:
            await redis.set(
                f"limit:cooldown:{provider}:{username}:model:{model}",
                reason or "",
                ex=seconds,
            )
            await cls._index_mark(provider, username, model)
        except Exception:
            pass

    @classmethod
    async def get_account_model_cooldown_info(cls, provider: str, username: str, model: str) -> dict | None:
        """读取账号+模型冷却信息；TTL 是权威剩余时间，value 为原因。"""
        redis = cls.redis()
        if redis is None:
            return None
        key = f"limit:cooldown:{provider}:{username}:model:{model}"
        try:
            raw = await redis.get(key)
            ttl = await redis.ttl(cls._key(key))
            remaining = int(ttl) if isinstance(ttl, (int, float)) and ttl > 0 else 0
            if remaining <= 0:
                return None
            if isinstance(raw, bytes):
                raw = raw.decode("utf-8")
            reason = str(raw or "")
            return {"until": time.time() + remaining, "remaining": remaining, "reason": reason}
        except Exception:
            return None

    @classmethod
    async def clear_account_model_cooldown(cls, provider: str, username: str, model: str) -> None:
        """清除账号+模型冷却状态（解冻）。"""
        redis = cls.redis()
        if redis is None:
            return
        try:
            await redis.delete(f"limit:cooldown:{provider}:{username}:model:{model}")
        except Exception:
            pass
        await cls._index_unmark_model(provider, username, model)

    @classmethod
    async def get_account_model_cooldown_remaining(cls, provider: str, username: str, model: str) -> int:
        """直接以 Redis TTL 作为账号+模型剩余冷却秒数；非冷却或无 Redis 返回 0。"""
        info = await cls.get_account_model_cooldown_info(provider, username, model)
        return int(info["remaining"]) if info else 0

    @classmethod
    async def batch_get_provider_model_cooldowns(cls, provider: str) -> dict[str, list[dict]]:
        """获取单个渠道下所有账号的模型级冷却状态（给渠道详情页用）。

        从渠道冻结索引读取，不再全局 SCAN。
        返回 {username: [{model, remaining, until, reason}, ...]}
        """
        redis = cls.redis()
        if redis is None or not provider:
            return {}
        try:
            # 1. 从渠道模型冻结索引取成员
            members = await redis.smembers(cls._key(cls._index_models_key(provider)))
            if not members:
                return {}

            # 2. 构造精确 cooldown key → pipeline TTL + GET
            member_tuples: list[tuple[str, str, str]] = []  # (member_str, username, model)
            full_keys: list[str] = []
            for m in members:
                if isinstance(m, bytes):
                    m = m.decode("utf-8", errors="replace")
                m_str = str(m)
                sep = cls._MODEL_SEP
                sep_pos = m_str.find(sep)
                if sep_pos < 0:
                    continue
                username = m_str[:sep_pos]
                model_id = m_str[sep_pos + len(sep):]
                if not username or not model_id:
                    continue
                bare_key = f"limit:cooldown:{provider}:{username}:model:{model_id}"
                full_keys.append(cls._key(bare_key))
                member_tuples.append((m_str, username, model_id))

            if not full_keys:
                return {}

            async with redis.pipeline(transaction=False) as pipe:
                for k in full_keys:
                    pipe.ttl(k)
                    pipe.get(k)

            # 3. 解析结果 + 惰性清理过期成员
            now = time.time()
            result: dict[str, list[dict]] = {}
            stale_members: list[str] = []
            raw_results = pipe._results or ()
            for i, (m_str, username, model_id) in enumerate(member_tuples):
                ttl_val = raw_results[i * 2] if i * 2 < len(raw_results) else None
                raw = raw_results[i * 2 + 1] if i * 2 + 1 < len(raw_results) else None
                remaining = int(ttl_val) if isinstance(ttl_val, (int, float)) and ttl_val > 0 else 0
                if remaining <= 0:
                    stale_members.append(m_str)
                    continue
                if isinstance(raw, bytes):
                    raw = raw.decode("utf-8", errors="replace")
                reason = str(raw or "")
                result.setdefault(username, []).append({
                    "model": model_id,
                    "remaining": remaining,
                    "until": int(now + remaining),
                    "reason": reason,
                })

            # 惰性清除已过期的索引成员；清完后若渠道再无冻结则从渠道索引摘除
            if stale_members:
                try:
                    await redis.srem(cls._key(cls._index_models_key(provider)), stale_members)
                    await cls._index_prune_provider(provider)
                except Exception:
                    pass

            return result
        except Exception:
            return {}

    @classmethod
    async def batch_get_account_cooldowns(cls, provider: str, usernames: list[str]) -> dict[str, dict]:
        """批量获取多个账号的账号级冷却信息（给渠道详情页用）。

        单次 pipeline（GET + TTL），替代逐账号 2 次 Redis 调用。
        返回 {username: {until, remaining, reason}}
        """
        redis = cls.redis()
        if redis is None or not usernames:
            return {}
        try:
            bare_keys = [f"limit:cooldown:{provider}:{u}" for u in usernames]
            full_keys = [cls._key(k) for k in bare_keys]

            async with redis.pipeline(transaction=False) as pipe:
                for key in full_keys:
                    pipe.ttl(key)
                    pipe.get(key)

            now = time.time()
            result = {}
            raw_results = pipe._results or ()
            for i, key in enumerate(bare_keys):
                ttl_val = raw_results[i * 2] if i * 2 < len(raw_results) else None
                raw = raw_results[i * 2 + 1] if i * 2 + 1 < len(raw_results) else None
                remaining = int(ttl_val) if isinstance(ttl_val, (int, float)) and ttl_val > 0 else 0
                if remaining <= 0:
                    continue
                if isinstance(raw, bytes):
                    raw = raw.decode("utf-8")
                value = str(raw or "")
                reason = value
                if value.strip().startswith("{"):
                    try:
                        data = json.loads(value)
                        reason = str(data.get("reason") or "")
                    except Exception:
                        reason = ""
                else:
                    try:
                        float(value)
                        reason = ""
                    except (TypeError, ValueError):
                        pass
                username = key.split(f"limit:cooldown:{provider}:", 1)[1]
                result[username] = {"until": now + remaining, "remaining": remaining, "reason": reason}
            return result
        except Exception:
            return {}

    @classmethod
    async def scan_all_cooldowns(cls) -> dict[str, dict[str, dict]]:
        """获取所有账号级和账号-模型级冻结状态（给渠道总览用）。

        改为读冻结索引（providers → 各渠道 accounts/models 集合）+ 单次 pipeline 校验精确
        key 的 TTL，彻底避免全库 SCAN。是否冻结以精确 cooldown key 的 TTL 为准；索引里
        已失效的成员在读取后惰性 SREM 清理，保证自愈。
        返回结构：
        {
          "accounts": {provider: {username: {remaining, until, reason}}},
          "models": {provider: {username: [{model, remaining, until, reason}]}}
        }
        """
        redis = cls.redis()
        if redis is None:
            return {"accounts": {}, "models": {}}
        try:
            providers_raw = await redis.smembers(cls._key(cls._INDEX_PROVIDERS))
            providers = []
            for p in providers_raw or []:
                if isinstance(p, bytes):
                    p = p.decode("utf-8", errors="replace")
                p = str(p)
                if p:
                    providers.append(p)
            if not providers:
                return {"accounts": {}, "models": {}}

            # 收集每个渠道的账号级 / 模型级索引成员，拼出精确 cooldown key 列表
            # entries: [(kind, provider, username, model_or_None, exact_bare_key)]
            entries: list[tuple] = []
            for provider in providers:
                acc_members = await redis.smembers(cls._key(cls._index_accounts_key(provider)))
                for u in acc_members or []:
                    if isinstance(u, bytes):
                        u = u.decode("utf-8", errors="replace")
                    u = str(u)
                    if not u:
                        continue
                    entries.append((
                        "account", provider, u, None,
                        f"limit:cooldown:{provider}:{u}",
                    ))
                mdl_members = await redis.smembers(cls._key(cls._index_models_key(provider)))
                for m in mdl_members or []:
                    if isinstance(m, bytes):
                        m = m.decode("utf-8", errors="replace")
                    m = str(m)
                    if cls._MODEL_SEP not in m:
                        continue
                    username, model_id = m.split(cls._MODEL_SEP, 1)
                    if not username or not model_id:
                        continue
                    entries.append((
                        "model", provider, username, model_id,
                        f"limit:cooldown:{provider}:{username}:model:{model_id}",
                    ))
            if not entries:
                return {"accounts": {}, "models": {}}

            async with redis.pipeline(transaction=False) as pipe:
                for entry in entries:
                    pipe.ttl(cls._key(entry[4]))
                    pipe.get(cls._key(entry[4]))

            now = time.time()
            accounts: dict[str, dict[str, dict]] = {}
            models: dict[str, dict[str, list[dict]]] = {}
            # 惰性清理：按渠道归集失效成员，读后一次性 SREM
            stale_accounts: dict[str, list[str]] = {}
            stale_models: dict[str, list[str]] = {}
            raw_results = pipe._results or ()
            for i, entry in enumerate(entries):
                kind, provider, username, model_id, _bare = entry
                ttl_val = raw_results[i * 2] if i * 2 < len(raw_results) else None
                raw = raw_results[i * 2 + 1] if i * 2 + 1 < len(raw_results) else None
                remaining = int(ttl_val) if isinstance(ttl_val, (int, float)) and ttl_val > 0 else 0
                if remaining <= 0:
                    # 精确 key 已过期 → 索引成员失效，标记清理
                    if kind == "account":
                        stale_accounts.setdefault(provider, []).append(username)
                    else:
                        stale_models.setdefault(provider, []).append(
                            f"{username}{cls._MODEL_SEP}{model_id}")
                    continue
                if isinstance(raw, bytes):
                    raw = raw.decode("utf-8", errors="replace")
                value = str(raw or "")
                reason = value
                # 账号级兼容旧格式（JSON / 纯时间戳）
                if kind == "account":
                    if value.strip().startswith("{"):
                        try:
                            reason = str(json.loads(value).get("reason") or "")
                        except Exception:
                            reason = ""
                    else:
                        try:
                            float(value)
                            reason = ""
                        except (TypeError, ValueError):
                            pass
                status = {
                    "remaining": remaining,
                    "until": int(now + remaining),
                    "reason": reason,
                }
                if kind == "account":
                    accounts.setdefault(provider, {})[username] = status
                else:
                    models.setdefault(provider, {}).setdefault(username, []).append({
                        "model": model_id,
                        **status,
                    })

            # 惰性清理失效索引成员，并对空渠道摘除 providers 索引
            for provider, usernames in stale_accounts.items():
                try:
                    await redis.srem(cls._key(cls._index_accounts_key(provider)), usernames)
                except Exception:
                    pass
            for provider, members in stale_models.items():
                try:
                    await redis.srem(cls._key(cls._index_models_key(provider)), members)
                except Exception:
                    pass
            for provider in set(list(stale_accounts.keys()) + list(stale_models.keys())):
                await cls._index_prune_provider(provider)

            return {"accounts": accounts, "models": models}
        except Exception:
            return {"accounts": {}, "models": {}}

    @staticmethod
    def calendar_window_id(calendar: str, now: datetime | None = None) -> tuple[str, int]:
        now = now or datetime.now(timezone.utc)
        if calendar == "week":
            year, week, _ = now.isocalendar()
            start = datetime.fromisocalendar(year, week, 1).replace(tzinfo=timezone.utc)
            end = start + timedelta(days=7)
            return f"{year}-W{week:02d}", int((end - now).total_seconds()) + 3600
        if calendar == "month":
            start_next = datetime(now.year + (1 if now.month == 12 else 0), 1 if now.month == 12 else now.month + 1, 1, tzinfo=timezone.utc)
            return f"{now.year}-{now.month:02d}", int((start_next - now).total_seconds()) + 3600
        end = datetime(now.year, now.month, now.day, tzinfo=timezone.utc) + timedelta(days=1)
        return now.strftime("%Y-%m-%d"), int((end - now).total_seconds()) + 3600

    @classmethod
    async def get_calendar_count(cls, key: str, calendar: str) -> int | None:
        redis = cls.redis()
        if redis is None:
            return None
        window_id, _ = cls.calendar_window_id(calendar)
        try:
            value = await redis.get(f"limit:counter:{key}:{calendar}:{window_id}")
            return int(value or 0)
        except Exception:
            return None

    @classmethod
    async def batch_get_calendar_counts(cls, keys: list[str], calendar: str) -> dict[str, int]:
        """批量读多个日历计数 key 的当前值。

        单次非事务 pipeline（GET），替代逐 key 的 :meth:`get_calendar_count`。
        用于选路热路径的候选可靠性批量读取，避免 ``2 × 候选数`` 次 Redis 往返。
        返回 ``{key: 当前值}``；不存在 / 非数值 / Redis 不可用的 key 记为 0。

        注意：``pipe.get`` 是 coredis 原生方法，不经 :class:`RedisJdbc.get_key`
        自动加前缀，故必须用 :meth:`_key` 显式补前缀，与 :meth:`get_calendar_count`
        经覆写 ``redis.get`` 加前缀的读路径保持对称。
        """
        redis = cls.redis()
        if redis is None or not keys:
            return {}
        window_id, _ = cls.calendar_window_id(calendar)
        try:
            bare_keys = [f"limit:counter:{k}:{calendar}:{window_id}" for k in keys]
            full_keys = [cls._key(bk) for bk in bare_keys]

            async with redis.pipeline(transaction=False) as pipe:
                for key in full_keys:
                    pipe.get(key)

            result: dict[str, int] = {}
            raw_results = pipe._results or ()
            for i, orig_key in enumerate(keys):
                raw = raw_results[i] if i < len(raw_results) else None
                if raw is None:
                    result[orig_key] = 0
                    continue
                if isinstance(raw, bytes):
                    raw = raw.decode("utf-8")
                try:
                    result[orig_key] = int(raw)
                except (TypeError, ValueError):
                    result[orig_key] = 0
            return result
        except Exception:
            return {}

    @classmethod
    async def incr_calendar_count(cls, key: str, calendar: str, amount: int = 1) -> None:
        redis = cls.redis()
        if redis is None or amount <= 0:
            return
        window_id, ttl = cls.calendar_window_id(calendar)
        redis_key = f"limit:counter:{key}:{calendar}:{window_id}"
        try:
            await redis.incrby(redis_key, amount)
            await redis.expire(redis_key, ttl)
        except Exception:
            pass

    @classmethod
    async def batch_incr_calendar_counts(cls, increments: dict[str, int], calendar: str) -> None:
        """批量累加多个日历计数 key（合并可靠性写入）。

        单次非事务 pipeline，把 ``{key: amount}`` 里每个 key 的 ``INCRBY`` + ``EXPIRE``
        合并到一次往返，替代逐事件的 :meth:`incr_calendar_count`（两条命令 × 事件数）。

        注意：pipeline 上的 ``incrby`` / ``expire`` 是 coredis 原生方法，不经
        :class:`RedisJdbc.get_key` 自动加前缀（覆写只在客户端实例上生效），故必须用
        :meth:`_key` 显式补前缀，与 :meth:`incr_calendar_count` 走覆写方法的写路径对称。
        """
        redis = cls.redis()
        if redis is None or not increments:
            return
        window_id, ttl = cls.calendar_window_id(calendar)
        items = [(k, int(v)) for k, v in increments.items() if int(v) > 0]
        if not items:
            return
        try:
            async with redis.pipeline(transaction=False) as pipe:
                for key, amount in items:
                    redis_key = f"limit:counter:{key}:{calendar}:{window_id}"
                    pipe.incrby(cls._key(redis_key), amount)
                    pipe.expire(cls._key(redis_key), ttl)
        except Exception:
            pass

    @classmethod
    async def set_snapshot(cls, key: str, payload: dict, ttl_seconds: int = 86400) -> None:
        redis = cls.redis()
        if redis is None:
            return
        try:
            await redis.set(f"limit:snapshot:{key}", json.dumps(payload, ensure_ascii=False), ex=ttl_seconds)
        except Exception:
            pass

    @classmethod
    async def get_snapshot(cls, key: str) -> dict | None:
        redis = cls.redis()
        if redis is None:
            return None
        try:
            raw = await redis.get(f"limit:snapshot:{key}")
            if not raw:
                return None
            if isinstance(raw, bytes):
                raw = raw.decode("utf-8")
            return json.loads(raw)
        except Exception:
            return None
