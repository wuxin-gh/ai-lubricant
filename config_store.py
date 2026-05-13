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
        return {k: v for k, v in data.items() if k in ("postgres", "server")}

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
            self._run(PostgresClient.set_config("main", data))
        else:
            asyncio.create_task(PostgresClient.set_config("main", data))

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
        await PostgresClient.set_config("main", data)
        self.fallback.write_main(self._bootstrap_main(data))
        self._main_cache = data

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


class RedisConfigStore:
    def __init__(self, *_args, **_kwargs):
        raise NotImplementedError("Redis 配置存储后端待接入")
