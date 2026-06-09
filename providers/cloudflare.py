"""Cloudflare Workers AI provider."""
import json
import time

from loguru import logger

from providers.base import format_aiohttp_error
from providers.custom import CustomProvider


class CloudflareProvider(CustomProvider):
    PROVIDER_NAME = "cloudflare"
    SUPPORTS_MULTI_MESSAGES = True

    def __init__(self, username: str, password: str, proxy: str = None, **kwargs):
        account_id = (kwargs.get("account_id") or username or "").strip()
        if account_id and not kwargs.get("base_url"):
            kwargs["base_url"] = f"https://api.cloudflare.com/client/v4/accounts/{account_id}/ai/v1"
        if account_id and not kwargs.get("models_path"):
            kwargs["models_path"] = f"https://api.cloudflare.com/client/v4/accounts/{account_id}/ai/models/search"
        kwargs.setdefault("protocol", "openai")
        kwargs.setdefault("chat_path", "/chat/completions")
        kwargs.setdefault("supports_stream", True)
        kwargs.setdefault("auto_update_models", True)
        super().__init__(username, password, proxy, **kwargs)
        self.PROVIDER_NAME = "cloudflare"
        self.account_id = account_id

    def is_init(self) -> bool:
        return bool(self.account_id and self.api_key)

    async def fetch_upstream_model_list(self) -> list[dict]:
        if not self.is_init():
            self._last_fetch_models_error = "account_id 或 api_key 未配置"
            return []
        models_url = self._url(self.models_path)
        try:
            async with self._make_session() as session:
                async with session.get(models_url, headers=self._headers(), proxy=self.proxy) as response:
                    text = await response.text()
                    if response.status != 200:
                        self._last_fetch_models_error = f"GET {models_url} → HTTP {response.status}"
                        logger.warning(f"[Cloudflare] fetch models failed: username={self.username} {self._last_fetch_models_error}")
                        return []
                    try:
                        data = json.loads(text)
                    except (json.JSONDecodeError, ValueError) as e:
                        self._last_fetch_models_error = f"GET {models_url} 返回非 JSON: {type(e).__name__}; body_len={len(text)}"
                        logger.warning(f"[Cloudflare] fetch models invalid JSON: username={self.username} {self._last_fetch_models_error}")
                        return []
        except Exception as e:
            self._last_fetch_models_error = format_aiohttp_error(e, models_url)
            logger.warning(f"[Cloudflare] fetch models exception: username={self.username} {self._last_fetch_models_error}")
            return []

        self._last_fetch_models_error = ""
        raw_models = data.get("result") if isinstance(data, dict) else data
        return self._normalize_models(raw_models or [])

    def _normalize_models(self, raw_models: list) -> list[dict]:
        models = []
        now = int(time.time())
        for item in raw_models:
            if isinstance(item, str):
                model_id = item
                model = {"id": model_id, "name": model_id}
            elif isinstance(item, dict):
                model_id = self._model_id_from_item(item)
                if not model_id:
                    continue
                model = dict(item)
                if item.get("id") and item.get("id") != model_id:
                    model["cloudflare_id"] = item.get("id")
                model["id"] = model_id
                model["name"] = model_id
            else:
                continue
            model.setdefault("owned_by", "cloudflare")
            model.setdefault("created", now)
            model.setdefault("object", "model")
            if self.channel_remark:
                model["channel_remark"] = self.channel_remark
            models.append(model)
        return models

    @staticmethod
    def _model_id_from_item(item: dict) -> str:
        for key in ("name", "model", "id"):
            value = str(item.get(key) or "").strip()
            if value.startswith("@cf/"):
                return value
        return str(item.get("name") or item.get("model") or item.get("id") or "").strip()
