"""模型管理器 - 支持定时刷新"""
import asyncio
import time
from typing import Optional

from fastapi import HTTPException
from loguru import logger

import config
from rate_limiter import ModelClientPool, ProviderPool


class ModelManager:
    """模型管理器 - 静态类"""

    _pool: ModelClientPool = None
    _models: list[dict] = []
    _model_providers: dict[str, list[str]] = {}
    _refresh_task: Optional[asyncio.Task] = None
    _lock = asyncio.Lock()

    @classmethod
    async def initialize(cls):
        """初始化"""
        await cls.refresh_models()

        if config.Config.model_refresh_enabled():
            cls._start_refresh_task()

    @classmethod
    async def refresh_models(cls):
        """刷新模型列表"""
        async with cls._lock:
            cls._models = []
            cls._model_providers = {}

            for provider_name in ModelClientPool.get_provider_names():
                pool = ModelClientPool.get_provider_pool(provider_name)
                if not pool:
                    continue

                try:
                    client = await pool.get_available_client()
                    models = await client.fetch_model_list()

                    for m in models:
                        model_id = m["id"]
                        cls._models.append(m)

                        if model_id not in cls._model_providers:
                            cls._model_providers[model_id] = []
                        cls._model_providers[model_id].append(provider_name)

                    logger.info(f"{provider_name} 加载 {len(models)} 个模型")

                except Exception as e:
                    logger.warning(f"{provider_name} 获取模型失败: {e}")

            # 注册模型到 pool
            for model_id, providers in cls._model_providers.items():
                ModelClientPool.register_model(model_id, providers)

            logger.info(f"总共加载 {len(cls._models)} 个模型")

    @classmethod
    def _start_refresh_task(cls):
        """启动定时刷新"""
        interval = config.Config.model_refresh_interval()

        async def refresh_loop():
            while True:
                try:
                    await asyncio.sleep(interval * 60)
                    logger.info("定时刷新模型列表...")
                    await cls.refresh_models()
                except asyncio.CancelledError:
                    break
                except Exception as e:
                    logger.error(f"刷新失败: {e}")

        cls._refresh_task = asyncio.create_task(refresh_loop())
        logger.info(f"模型列表定时刷新启动，间隔 {interval} 分钟")

    @classmethod
    def stop_refresh(cls):
        """停止定时刷新"""
        if cls._refresh_task:
            cls._refresh_task.cancel()
            cls._refresh_task = None

    @classmethod
    def get_providers(cls, model_id: str) -> list[str]:
        """获取模型的提供商列表"""
        providers = cls._model_providers.get(model_id)
        if not providers:
            raise HTTPException(
                status_code=400,
                detail=f"模型 '{model_id}' 不存在"
            )
        return providers

    @classmethod
    def is_available(cls, model_id: str) -> bool:
        """检查模型是否存在"""
        return model_id in cls._model_providers

    @classmethod
    def get_models_response(cls) -> dict:
        """获取 OpenAI 格式模型列表"""
        return {
            "object": "list",
            "data": [
                {
                    "id": m["id"],
                    "object": "model",
                    "created": int(time.time()),
                    "owned_by": cls._model_providers.get(m["id"], ["unknown"])[0],
                }
                for m in cls._models
            ],
        }