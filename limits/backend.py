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
            result = await redis.eval(script, 1, redis_key, now, window_seconds, limit, member)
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
            result = await redis.eval(script, 1, redis_key, amount, ttl_seconds)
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
    async def sum_events(cls, key: str, window_seconds: int) -> int | None:
        redis = cls.redis()
        if redis is None:
            return None
        redis_key = f"limit:events:{key}"
        now = time.time()
        try:
            await redis.zremrangebyscore(redis_key, 0, now - window_seconds)
            members = await redis.zrange(redis_key, 0, -1)
            total = 0
            for member in members or []:
                if isinstance(member, bytes):
                    member = member.decode("utf-8")
                parts = str(member).split(":")
                if len(parts) >= 2:
                    try:
                        total += int(parts[1])
                    except ValueError:
                        pass
            return total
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
                1,
                redis_key,
                now,
                limit,
                now + ttl_seconds,
                lease_id,
                ttl_seconds + 60,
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

    @classmethod
    async def get_account_model_cooldown_remaining(cls, provider: str, username: str, model: str) -> int:
        """直接以 Redis TTL 作为账号+模型剩余冷却秒数；非冷却或无 Redis 返回 0。"""
        info = await cls.get_account_model_cooldown_info(provider, username, model)
        return int(info["remaining"]) if info else 0

    @classmethod
    async def batch_get_provider_model_cooldowns(cls, provider: str) -> dict[str, list[dict]]:
        """获取单个渠道下所有账号的模型级冷却状态（给渠道详情页用）。

        单次 SCAN + pipeline，只扫描该渠道的 key。
        返回 {username: [{model, remaining, until, reason}, ...]}
        """
        redis = cls.redis()
        if redis is None:
            return {}
        pattern = cls._key(f"limit:cooldown:{provider}:*:model:*")
        try:
            keys = []
            async for key in redis.scan_iter(match=pattern):
                if isinstance(key, bytes):
                    key = key.decode("utf-8", errors="replace")
                keys.append(str(key))
            if not keys:
                return {}

            async with redis.pipeline(transaction=False) as pipe:
                for key in keys:
                    pipe.ttl(key)
                    pipe.get(key)

            now = time.time()
            result: dict[str, list[dict]] = {}
            raw_results = pipe._results or ()
            for i, key in enumerate(keys):
                ttl_val = raw_results[i * 2] if i * 2 < len(raw_results) else None
                raw = raw_results[i * 2 + 1] if i * 2 + 1 < len(raw_results) else None
                remaining = int(ttl_val) if isinstance(ttl_val, (int, float)) and ttl_val > 0 else 0
                if remaining <= 0:
                    continue
                if isinstance(raw, bytes):
                    raw = raw.decode("utf-8", errors="replace")
                reason = str(raw or "")
                bare_key = cls._bare_key(key)
                prefix = f"limit:cooldown:{provider}:"
                suffix_start = bare_key.find(":model:")
                if suffix_start < 0:
                    continue
                username = bare_key[len(prefix):suffix_start]
                model_id = bare_key[suffix_start + 7:]
                if not username or not model_id:
                    continue
                result.setdefault(username, []).append({
                    "model": model_id,
                    "remaining": remaining,
                    "until": int(now + remaining),
                    "reason": reason,
                })
            return result
        except Exception:
            return {}

    @classmethod
    async def batch_get_all_model_cooldowns(cls) -> dict[str, dict[str, list[dict]]]:
        """一次 SCAN + 一次 pipeline，获取所有渠道的模型级冷却状态。

        返回 {provider: {username: [{model, remaining, until, reason}, ...]}}
        """
        redis = cls.redis()
        if redis is None:
            return {}
        try:
            keys = []
            async for key in redis.scan_iter(match=cls._key("limit:cooldown:*:model:*")):
                if isinstance(key, bytes):
                    key = key.decode("utf-8", errors="replace")
                keys.append(str(key))
            if not keys:
                return {}

            async with redis.pipeline(transaction=False) as pipe:
                for key in keys:
                    pipe.ttl(key)
                    pipe.get(key)

            now = time.time()
            result: dict[str, dict[str, list[dict]]] = {}
            raw_results = pipe._results or ()
            for i, key in enumerate(keys):
                ttl_val = raw_results[i * 2] if i * 2 < len(raw_results) else None
                raw = raw_results[i * 2 + 1] if i * 2 + 1 < len(raw_results) else None
                remaining = int(ttl_val) if isinstance(ttl_val, (int, float)) and ttl_val > 0 else 0
                if remaining <= 0:
                    continue
                if isinstance(raw, bytes):
                    raw = raw.decode("utf-8", errors="replace")
                reason = str(raw or "")
                # key: limit:cooldown:{provider}:{username}:model:{model_id}
                bare_key = cls._bare_key(key)
                suffix_start = bare_key.find(":model:")
                if suffix_start < 0:
                    continue
                rest = bare_key[len("limit:cooldown:"):suffix_start]
                colon = rest.find(":")
                if colon < 0:
                    continue
                provider = rest[:colon]
                username = rest[colon + 1:]
                model_id = bare_key[suffix_start + 7:]
                if not provider or not username or not model_id:
                    continue
                result.setdefault(provider, {}).setdefault(username, []).append({
                    "model": model_id,
                    "remaining": remaining,
                    "until": int(now + remaining),
                    "reason": reason,
                })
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
    async def batch_get_all_account_cooldowns(cls) -> dict[str, dict[str, dict]]:
        """一次 SCAN + 一次 pipeline，获取所有渠道的账号级冷却状态。

        返回 {provider: {username: {until, remaining, reason}}}
        """
        redis = cls.redis()
        if redis is None:
            return {}
        try:
            # 只取不含 :model: 的冷却 key
            keys = []
            async for key in redis.scan_iter(match=cls._key("limit:cooldown:*")):
                if isinstance(key, bytes):
                    key = key.decode("utf-8", errors="replace")
                key_str = str(key)
                if ":model:" in key_str:
                    continue
                keys.append(key_str)
            if not keys:
                return {}

            async with redis.pipeline(transaction=False) as pipe:
                for key in keys:
                    pipe.ttl(key)
                    pipe.get(key)

            now = time.time()
            result: dict[str, dict[str, dict]] = {}
            raw_results = pipe._results or ()
            for i, key in enumerate(keys):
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
                # key: limit:cooldown:{provider}:{username}
                rest = cls._bare_key(key)[len("limit:cooldown:"):]
                colon = rest.find(":")
                if colon < 0:
                    continue
                provider = rest[:colon]
                username = rest[colon + 1:]
                if not provider or not username:
                    continue
                result.setdefault(provider, {})[username] = {
                    "until": now + remaining,
                    "remaining": remaining,
                    "reason": reason,
                }
            return result
        except Exception:
            return {}

    @classmethod
    async def scan_all_cooldowns(cls) -> dict[str, dict[str, dict]]:
        """一次 SCAN 获取所有账号级和账号-模型级冻结状态。

        冻结布尔以 SCAN 时 key 是否存在为准；TTL 仅作为展示字段，
        不参与是否冻结判断，避免扫描到的 key 被 TTL 竞态过滤掉。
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
            keys = []
            async for key in redis.scan_iter(match=cls._key("limit:cooldown:*")):
                if isinstance(key, bytes):
                    key = key.decode("utf-8", errors="replace")
                key_str = str(key)
                bare = cls._bare_key(key_str)
                if not bare.startswith("limit:cooldown:") or not bare[len("limit:cooldown:"):]:
                    continue
                keys.append(key_str)
            if not keys:
                return {"accounts": {}, "models": {}}

            async with redis.pipeline(transaction=False) as pipe:
                for key in keys:
                    pipe.ttl(key)
                    pipe.get(key)

            now = time.time()
            accounts: dict[str, dict[str, dict]] = {}
            models: dict[str, dict[str, list[dict]]] = {}
            raw_results = pipe._results or ()
            for i, key in enumerate(keys):
                ttl_val = raw_results[i * 2] if i * 2 < len(raw_results) else None
                raw = raw_results[i * 2 + 1] if i * 2 + 1 < len(raw_results) else None
                remaining = int(ttl_val) if isinstance(ttl_val, (int, float)) and ttl_val > 0 else 0
                if isinstance(raw, bytes):
                    raw = raw.decode("utf-8", errors="replace")
                reason = str(raw or "")
                status = {
                    "remaining": remaining,
                    "until": int(now + remaining) if remaining > 0 else 0,
                    "reason": reason,
                }

                rest = cls._bare_key(key)[len("limit:cooldown:"):]
                model_marker = ":model:"
                if model_marker in rest:
                    subject, model_id = rest.split(model_marker, 1)
                    colon = subject.find(":")
                    if colon < 0:
                        continue
                    provider = subject[:colon]
                    username = subject[colon + 1:]
                    if not provider or not username or not model_id:
                        continue
                    models.setdefault(provider, {}).setdefault(username, []).append({
                        "model": model_id,
                        **status,
                    })
                    continue

                colon = rest.find(":")
                if colon < 0:
                    continue
                provider = rest[:colon]
                username = rest[colon + 1:]
                if not provider or not username:
                    continue
                accounts.setdefault(provider, {})[username] = status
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
