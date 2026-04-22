"""模型管理器 - 支持定时刷新"""
import asyncio
import time
import traceback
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
    _provider_status: dict[str, str] = {}  # initializing, ready, failed
    _refresh_task: Optional[asyncio.Task] = None
    _lock = asyncio.Lock()

    @classmethod
    async def initialize(cls):
        """初始化"""
        # 启动各提供商初始化任务
        await asyncio.sleep(3)
        for provider_name in ModelClientPool.get_provider_names():
            cls._provider_status[provider_name] = "ready"

        await cls.refresh_models()
        logger.info(f"模型初始化完成，加载 {len(cls._models)} 个模型")

        if config.Config.model_refresh_enabled():
            cls._start_refresh_task()

    @classmethod
    async def refresh_models(cls):
        """刷新所有模型列表（全量）"""
        model_list = []
        _model_providers = {}

        for provider_name in ModelClientPool.get_provider_names():
            pool = ModelClientPool.get_provider_pool(provider_name)
            if not pool:
                cls._provider_status[provider_name] = "failed"
                continue

            try:
                # 获取模型列表
                client = await pool.get_available_client()
                logger.debug(f"获取 {provider_name} 模型列表, {client}...")
                if client is None:
                    logger.debug(f"{provider_name}获取不到可用的客户端列表")
                    continue
                for model in await client.fetch_model_list():
                    model_id = model["id"]
                    if model_id not in _model_providers:
                        model_list.append(model)
                    _model_providers.setdefault(model_id, []).append(provider_name)
            except:
                cls._provider_status[provider_name] = "failed"
                logger.error(f"获取 {provider_name} 模型列表失败: {traceback.format_exc()}")
        cls._models = model_list
        cls._model_providers = _model_providers
        ModelClientPool._model_providers = _model_providers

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