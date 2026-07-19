"""Jiekou AI 模型提供商

Jiekou 复用自定义渠道（CustomProvider）的全部行为：API Key 鉴权、
base_url / chat_path / 协议 / 请求头风格等均与自定义渠道一致，由前端配置驱动。

唯一保留的 Jiekou 专属逻辑是上游模型列表接口：域名与路径固定写死在本类里，
不取前端填写的 models_path —— 前端配置的模型列表地址对本渠道不生效。
"""
import json
import time

from loguru import logger

from providers.base import format_aiohttp_error
from providers.custom import CustomProvider


class JiekouProvider(CustomProvider):
    """Jiekou AI 模型提供商

    继承 CustomProvider：token 即 API Key，域名与其他参数与自定义渠道一致。
    仅模型列表来源固定（上游免费试用模型接口），不随前端配置变化。
    """

    PROVIDER_NAME = "jiekou"
    SUPPORTS_MULTI_MESSAGES = True

    # 上游免费试用模型列表接口固定不变，不取前端 models_path。
    MODELS_URL = "https://api-server.highwayapi.ai/v1/free-trial/models"

    def __init__(self, username: str, password: str = "", proxy: str = None, **kwargs):
        # 兼容旧账号：历史上 Jiekou 凭据存在 `token` 字段，现统一视作 API Key。
        token = kwargs.pop("token", None)
        api_key = kwargs.get("api_key") or kwargs.get("key") or token or password
        if api_key and not kwargs.get("api_key"):
            kwargs["api_key"] = api_key
        if password == "" and api_key:
            password = api_key
        super().__init__(username, password, proxy, **kwargs)

    @classmethod
    def account_schema(cls) -> dict:
        schema = super().account_schema()
        schema.update({
            "provider_name": cls.PROVIDER_NAME,
            "display_name": "Jiekou AI",
            "add_guidance": "填写 Jiekou 的 API Key（即原 token）；域名等其余参数与自定义渠道一致，模型列表由系统固定拉取。",
            "metadata_badges": [],
        })
        return schema

    async def fetch_upstream_model_list(self) -> list[dict]:
        """拉取上游免费试用模型列表。

        接口固定写死，不读渠道 models_path：前端填写的模型列表地址对本渠道不生效。
        鉴权用 API Key（Bearer），与自定义渠道口径一致。
        """
        if not self.api_key:
            self._last_fetch_models_error = "api_key 未配置"
            return []

        headers = {"Authorization": f"Bearer {self.api_key}"}
        try:
            async with self._make_session() as session:
                async with session.get(self.MODELS_URL, headers=headers, proxy=self.proxy) as response:
                    text = await response.text()
                    if response.status != 200:
                        err = f"GET {self.MODELS_URL} → HTTP {response.status}"
                        self._last_fetch_models_error = err
                        logger.warning(
                            f"[Jiekou] fetch models failed: username={self.username} {err}"
                        )
                        return []
                    try:
                        data = json.loads(text)
                    except (ValueError, TypeError) as e:
                        err = f"GET {self.MODELS_URL} 返回非 JSON: {type(e).__name__}; body_len={len(text)}"
                        self._last_fetch_models_error = err
                        logger.warning(
                            f"[Jiekou] fetch models invalid JSON: username={self.username} {err}"
                        )
                        return []
        except Exception as e:
            err = format_aiohttp_error(e, self.MODELS_URL)
            self._last_fetch_models_error = err
            logger.warning(
                f"[Jiekou] fetch models exception: username={self.username} {err}"
            )
            return []

        self._last_fetch_models_error = ""
        return self._normalize_jiekou_models(data)

    def _normalize_jiekou_models(self, data) -> list[dict]:
        """把上游 free-trial/models 响应规整为统一模型列表。

        返回上游全部模型，不用实时配额（hasQuota）过滤——配额是运行时可用性，
        会随 quotaResetAt 恢复，交给限流层判断；否则配额一用完模型就从列表消失。
        """
        if not isinstance(data, dict):
            return []
        now = int(time.time())
        models: list[dict] = []
        for m in data.get("models", []) or []:
            if not isinstance(m, dict):
                continue
            model_id = m.get("modelId")
            if not model_id:
                continue
            models.append({
                "id": model_id,
                "name": model_id,
                "owned_by": "jiekou",
                "created": now,
                "object": "model",
                "has_quota": m.get("hasQuota"),
                "rpm_limit": m.get("rpmLimit"),
                "quota_reset_at": m.get("quotaResetAt"),
            })
        return models


# 兼容旧导入
JiekouModel = JiekouProvider
