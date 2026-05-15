"""配置存储抽象。"""
import asyncio
import json
from pathlib import Path
from typing import Protocol

from db import PostgresClient


class ConfigStore(Protocol):
    def read_main(self) -> dict:
        ...

    def write_main(self, data: dict) -> None:
        ...

    def read_provider(self, name: str) -> dict:
        ...

    def write_provider(self, name: str, data: dict) -> None:
        ...

    def list_providers(self) -> dict[str, dict]:
        ...


class FileConfigStore:
    def __init__(self, config_file: Path, config_dir: Path):
        self.config_file = config_file
        self.config_dir = config_dir

    def read_main(self) -> dict:
        return self._read_json(self.config_file)

    def write_main(self, data: dict) -> None:
        self._write_json(self.config_file, data)

    def read_provider(self, name: str) -> dict:
        return self._read_json(self.config_dir / f"{name}.json")

    def write_provider(self, name: str, data: dict) -> None:
        self._write_json(self.config_dir / f"{name}.json", data)

    def list_providers(self) -> dict[str, dict]:
        providers = {}
        if not self.config_dir.exists():
            return providers
        for config_file in sorted(self.config_dir.glob("*.json")):
            try:
                providers[config_file.stem] = self._read_json(config_file)
            except Exception:
                pass
        return providers

    @staticmethod
    def _read_json(path: Path) -> dict:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)

    @staticmethod
    def _write_json(path: Path, data: dict) -> None:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)


class PostgresConfigStore:
    def __init__(self, fallback: FileConfigStore):
        self.fallback = fallback
        self._main_cache: dict | None = None
        self._providers_cache: dict[str, dict] | None = None

    async def init(self):
        await PostgresClient.init()
        await self._migrate_from_files_if_empty()
        await self.refresh_cache()

    async def refresh_cache(self):
        self._main_cache = await PostgresClient.get_config("main") or self.fallback.read_main()
        providers = await PostgresClient.list_provider_configs()
        self._providers_cache = providers or self.fallback.list_providers()

    @staticmethod
    def _bootstrap_main(data: dict) -> dict:
        return {k: v for k, v in data.items() if k in ("postgres", "redis", "server")}

    async def _migrate_from_files_if_empty(self):
        if await PostgresClient.get_config("main") is None:
            await PostgresClient.set_config("main", self.fallback.read_main())
        existing = await PostgresClient.list_provider_configs() or {}
        file_providers = self.fallback.list_providers()
        # 增量迁移：将文件系统中存在但 Postgres 中没有的 provider 同步过去
        for name, cfg in file_providers.items():
            if name not in existing:
                await PostgresClient.set_config(f"provider:{name}", cfg)

    def _run(self, coro):
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return asyncio.run(coro)
        raise RuntimeError("PostgresConfigStore 的同步方法不能在事件循环内调用，请使用 async 方法")

    def read_main(self) -> dict:
        if self._main_cache is not None:
            return self._main_cache
        if PostgresClient.pool is None:
            self._main_cache = self.fallback.read_main()
            return self._main_cache
        data = self._run(PostgresClient.get_config("main"))
        self._main_cache = data or self.fallback.read_main()
        return self._main_cache

    def write_main(self, data: dict) -> None:
        self._main_cache = data
        self.fallback.write_main(self._bootstrap_main(data))
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            self._run(self._write_main_storage(data))
        else:
            asyncio.create_task(self._write_main_storage(data))

    def read_provider(self, name: str) -> dict:
        if self._providers_cache is not None and name in self._providers_cache:
            return self._providers_cache[name]
        if PostgresClient.pool is None:
            return self.fallback.read_provider(name)
        data = self._run(PostgresClient.get_config(f"provider:{name}"))
        if data is not None:
            if self._providers_cache is not None:
                self._providers_cache[name] = data
            return data
        return self.fallback.read_provider(name)

    def write_provider(self, name: str, data: dict) -> None:
        if self._providers_cache is not None:
            self._providers_cache[name] = data
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            self._run(PostgresClient.set_config(f"provider:{name}", data))
        else:
            asyncio.create_task(PostgresClient.set_config(f"provider:{name}", data))

    def list_providers(self) -> dict[str, dict]:
        if self._providers_cache is not None:
            return self._providers_cache
        if PostgresClient.pool is None:
            self._providers_cache = self.fallback.list_providers()
            return self._providers_cache
        data = self._run(PostgresClient.list_provider_configs()) or {}
        # 合并文件系统中的 provider（增量添加）
        file_providers = self.fallback.list_providers()
        for name, cfg in file_providers.items():
            if name not in data:
                data[name] = cfg
        self._providers_cache = data
        return self._providers_cache

    async def read_main_async(self) -> dict:
        self._main_cache = await PostgresClient.get_config("main") or self.fallback.read_main()
        return self._main_cache

    async def write_main_async(self, data: dict) -> None:
        await self._write_main_storage(data)
        self.fallback.write_main(self._bootstrap_main(data))
        self._main_cache = data

    async def _write_main_storage(self, data: dict) -> None:
        await PostgresClient.set_config("main", data)
        await RedisConfigCache.set_main_cache(data)

    async def read_provider_async(self, name: str) -> dict:
        data = await PostgresClient.get_config(f"provider:{name}")
        if data is not None:
            if self._providers_cache is not None:
                self._providers_cache[name] = data
            return data
        return self.fallback.read_provider(name)

    async def write_provider_async(self, name: str, data: dict) -> None:
        await PostgresClient.set_config(f"provider:{name}", data)
        if self._providers_cache is not None:
            self._providers_cache[name] = data

    async def list_providers_async(self) -> dict[str, dict]:
        data = await PostgresClient.list_provider_configs()
        self._providers_cache = data or self.fallback.list_providers()
        return self._providers_cache


class RedisConfigCache:
    MAIN_KEY = "model-api:config:main"
    PROVIDER_KEY_PREFIX = "model-api:config:provider:"
    TTL_SECONDS = 300

    def __init__(self, store: PostgresConfigStore):
        self.store = store

    @staticmethod
    def _redis():
        try:
            from rd import JdbcClient
            return JdbcClient.redis
        except Exception:
            return None

    @classmethod
    async def get(cls, key: str) -> dict | None:
        redis = cls._redis()
        if redis is None:
            return None
        try:
            value = await redis.get(key)
        except Exception:
            return None
        if value is None:
            return None
        try:
            if isinstance(value, bytes):
                value = value.decode("utf-8")
            return json.loads(value)
        except Exception:
            return None

    @classmethod
    async def set(cls, key: str, data: dict) -> None:
        redis = cls._redis()
        if redis is None:
            return
        try:
            await redis.set(key, json.dumps(data, ensure_ascii=False), ex=cls.TTL_SECONDS)
        except TypeError:
            await redis.set(key, json.dumps(data, ensure_ascii=False))
            try:
                await redis.expire(key, cls.TTL_SECONDS)
            except Exception:
                pass
        except Exception:
            pass

    @classmethod
    async def delete(cls, key: str) -> None:
        redis = cls._redis()
        if redis is None:
            return
        try:
            await redis.delete(key)
        except Exception:
            pass

    @classmethod
    async def get_main_cache(cls) -> dict | None:
        return await cls.get(cls.MAIN_KEY)

    @classmethod
    async def set_main_cache(cls, data: dict) -> None:
        await cls.set(cls.MAIN_KEY, data)

    @classmethod
    async def get_provider_cache(cls, name: str) -> dict | None:
        return await cls.get(f"{cls.PROVIDER_KEY_PREFIX}{name}")

    @classmethod
    async def set_provider_cache(cls, name: str, data: dict) -> None:
        await cls.set(f"{cls.PROVIDER_KEY_PREFIX}{name}", data)

    def _run(self, coro):
        return self.store._run(coro)

    async def init(self):
        await self.store.init()

    async def refresh_cache(self):
        await self.store.refresh_cache()
        if self.store._main_cache is not None:
            await self.set_main_cache(self.store._main_cache)
        if self.store._providers_cache is not None:
            for name, data in self.store._providers_cache.items():
                await self.set_provider_cache(name, data)

    def read_main(self) -> dict:
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            cached = self._run(self.get_main_cache())
            if cached is not None:
                self.store._main_cache = cached
                return cached
            data = self.store.read_main()
            self._run(self.set_main_cache(data))
            return data
        return self.store.read_main()

    async def read_main_async(self) -> dict:
        cached = await self.get_main_cache()
        if cached is not None:
            self.store._main_cache = cached
            return cached
        data = await self.store.read_main_async()
        await self.set_main_cache(data)
        return data

    def write_main(self, data: dict) -> None:
        self.store.write_main(data)
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            self._run(self.set_main_cache(data))
        else:
            asyncio.create_task(self.set_main_cache(data))

    async def write_main_async(self, data: dict) -> None:
        await self.store.write_main_async(data)
        await self.set_main_cache(data)

    def read_provider(self, name: str) -> dict:
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            cached = self._run(self.get_provider_cache(name))
            if cached is not None:
                if self.store._providers_cache is not None:
                    self.store._providers_cache[name] = cached
                return cached
            data = self.store.read_provider(name)
            self._run(self.set_provider_cache(name, data))
            return data
        return self.store.read_provider(name)

    async def read_provider_async(self, name: str) -> dict:
        cached = await self.get_provider_cache(name)
        if cached is not None:
            if self.store._providers_cache is not None:
                self.store._providers_cache[name] = cached
            return cached
        data = await self.store.read_provider_async(name)
        await self.set_provider_cache(name, data)
        return data

    def write_provider(self, name: str, data: dict) -> None:
        self.store.write_provider(name, data)
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            self._run(self.set_provider_cache(name, data))
        else:
            asyncio.create_task(self.set_provider_cache(name, data))

    async def write_provider_async(self, name: str, data: dict) -> None:
        await self.store.write_provider_async(name, data)
        await self.set_provider_cache(name, data)

    def list_providers(self) -> dict[str, dict]:
        return self.store.list_providers()

    async def list_providers_async(self) -> dict[str, dict]:
        providers = await self.store.list_providers_async()
        for name, data in providers.items():
            await self.set_provider_cache(name, data)
        return providers


RedisConfigStore = RedisConfigCache
