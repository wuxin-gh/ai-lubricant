"""模型基础信息配置。

用于补充渠道模型列表里缺失的公共字段。渠道自身返回的字段优先。
模型元数据从 model_metadata.json 读取，方便不改代码扩展。
"""
import json
from pathlib import Path

from loguru import logger

CONFIG_PATH = Path(__file__).with_name("model_metadata.json")

FALLBACK_DEFAULT_MODEL_METADATA = {
    "max_tokens": 4096,
    "max_context_tokens": 4096,
    "input_modalities": ["text"],
    "output_modalities": ["text"],
    "function_calling": False,
    "auto_search": False,
    "auto_thinking": False,
    "capabilities": {},
}


def load_model_metadata_config() -> dict:
    if not CONFIG_PATH.exists():
        return {"default": FALLBACK_DEFAULT_MODEL_METADATA, "models": {}}

    with CONFIG_PATH.open("r", encoding="utf-8") as f:
        config = json.load(f)

    config.setdefault("default", {})
    config.setdefault("models", {})
    return config


def get_model_metadata(model_id: str) -> dict:
    config = load_model_metadata_config()
    metadata = dict(FALLBACK_DEFAULT_MODEL_METADATA)
    metadata.update(config.get("default", {}))
    metadata.update(config.get("models", {}).get(model_id, {}))
    return metadata


def apply_model_metadata(provider: str, model: dict) -> dict:
    metadata = get_model_metadata(model["id"])
    for key, value in metadata.items():
        if model.get(key) is None:
            model[key] = value

    if "multimodal" not in model and "input_modalities" in model:
        model["multimodal"] = model["input_modalities"]

    return model
