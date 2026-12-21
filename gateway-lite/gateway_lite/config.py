"""配置：JSON 文件（无第三方解析依赖），密钥支持 env:VAR 从环境变量读。

设计原则：
- 不连数据库、不连 Redis。渠道与密钥直接写在配置文件里。
- 密钥写 ``env:VAR`` 时从环境变量读取，读不到直接报错，不静默降级。
- 配置不合法 → 启动即失败，而不是跑起来一半再出错。
"""

from __future__ import annotations

import json
import os
import secrets
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal


class ConfigError(ValueError):
    """配置不合法。"""


def _resolve_secret(value: str) -> str:
    text = (value or "").strip()
    if text.startswith("env:"):
        name = text[4:].strip()
        resolved = os.environ.get(name, "")
        if not resolved:
            raise ConfigError(f"环境变量 {name} 为空，但配置里引用了 env:{name}")
        return resolved
    return text


@dataclass
class Account:
    """渠道账号。api_key 为空表示该上游无需鉴权。"""

    name: str
    api_key: str = ""
    base_url: str = ""
    enabled: bool = True

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Account":
        name = str(data.get("name") or "").strip()
        if not name:
            raise ConfigError("account.name 不能为空")
        return cls(
            name=name,
            api_key=_resolve_secret(str(data.get("api_key") or "")),
            base_url=str(data.get("base_url") or "").strip().rstrip("/"),
            enabled=bool(data.get("enabled", True)),
        )


@dataclass
class Channel:
    """一个上游渠道（OpenAI 兼容）。"""

    name: str
    base_url: str
    protocol: Literal["openai", "anthropic"] = "openai"
    models: list[str] = field(default_factory=list)
    accounts: list[Account] = field(default_factory=list)
    timeout: float = 120.0
    enabled: bool = True
    extra_headers: dict[str, str] = field(default_factory=dict)
    model_map: dict[str, str] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, name: str, data: dict[str, Any]) -> "Channel":
        base_url = str(data.get("base_url") or "").strip().rstrip("/")
        if not base_url:
            raise ConfigError(f"渠道 {name}: base_url 不能为空")
        protocol = str(data.get("protocol") or "openai").lower()
        if protocol not in ("openai", "anthropic"):
            raise ConfigError(f"渠道 {name}: protocol 只支持 openai / anthropic")
        accounts = [Account.from_dict(item) for item in (data.get("accounts") or [])]
        models = [str(m) for m in (data.get("models") or [])]
        if not accounts:
            raise ConfigError(f"渠道 {name}: 至少要有一个 account")
        if not any(a.enabled for a in accounts):
            raise ConfigError(f"渠道 {name}: 所有 account 都被禁用")
        return cls(
            name=name,
            base_url=base_url,
            protocol=protocol,
            models=models,
            accounts=accounts,
            timeout=float(data.get("timeout", 120.0)),
            enabled=bool(data.get("enabled", True)),
            extra_headers={str(k): str(v) for k, v in (data.get("extra_headers") or {}).items()},
            model_map={str(k): str(v) for k, v in (data.get("model_map") or {}).items()},
        )

    def enabled_accounts(self) -> list[Account]:
        return [a for a in self.accounts if a.enabled]


@dataclass
class ApiKey:
    """对外发放的 Key。allow_models / allow_channels 为空表示不限。"""

    key: str
    name: str = ""
    enabled: bool = True
    allow_models: list[str] = field(default_factory=list)
    allow_channels: list[str] = field(default_factory=list)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ApiKey":
        key = _resolve_secret(str(data.get("key") or ""))
        if not key:
            raise ConfigError("api_keys[].key 不能为空")
        return cls(
            key=key,
            name=str(data.get("name") or ""),
            enabled=bool(data.get("enabled", True)),
            allow_models=[str(m) for m in (data.get("allow_models") or [])],
            allow_channels=[str(c) for c in (data.get("allow_channels") or [])],
        )


@dataclass
class Server:
    host: str = "127.0.0.1"
    port: int = 8010
    require_api_key: bool = True
    request_timeout: float = 300.0


@dataclass
class GatewayConfig:
    server: Server
    channels: dict[str, Channel]
    api_keys: list[ApiKey]

    def find_key(self, key: str) -> ApiKey | None:
        for item in self.api_keys:
            if not item.enabled:
                continue
            if secrets.compare_digest(item.key.encode(), key.encode()):
                return item
        return None

    def candidate_channels(self, model: str, api_key: ApiKey | None) -> list[Channel]:
        """可服务该模型的启用渠道；按 key 的 allow_channels 过滤。"""
        allowed = set(api_key.allow_channels) if api_key else set()
        out: list[Channel] = []
        for channel in self.channels.values():
            if not channel.enabled:
                continue
            if allowed and channel.name not in allowed:
                continue
            if channel.models and model not in channel.models:
                continue
            out.append(channel)
        return out

    def public_models(self, api_key: ApiKey | None) -> list[str]:
        """对外模型列表：渠道声明模型并集，按 key 白名单收窄。"""
        names: list[str] = []
        for channel in self.channels.values():
            if not channel.enabled:
                continue
            for model in channel.models:
                if model not in names:
                    names.append(model)
        if api_key is not None and api_key.allow_models:
            names = [m for m in names if m in api_key.allow_models]
        return names


def load_config(path: str | Path) -> GatewayConfig:
    file = Path(path)
    if not file.exists():
        raise ConfigError(f"配置文件不存在：{file}")
    try:
        data = json.loads(file.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ConfigError(f"配置文件不是合法 JSON：{file}: {exc}") from exc
    return build_config(data)


def build_config(data: dict[str, Any]) -> GatewayConfig:
    server_raw = data.get("server") or {}
    server = Server(
        host=str(server_raw.get("host") or "127.0.0.1"),
        port=int(server_raw.get("port") or 8010),
        require_api_key=bool(server_raw.get("require_api_key", True)),
        request_timeout=float(server_raw.get("request_timeout") or 300.0),
    )

    channels_raw = data.get("channels") or {}
    if not isinstance(channels_raw, dict) or not channels_raw:
        raise ConfigError("至少要配置一个 channels.<name>")
    channels = {
        str(name): Channel.from_dict(str(name), cfg or {})
        for name, cfg in channels_raw.items()
    }

    api_keys = [ApiKey.from_dict(item) for item in (data.get("api_keys") or [])]
    if server.require_api_key and not api_keys:
        raise ConfigError("require_api_key=true 但 api_keys 为空：要么配 key，要么显式关掉鉴权")
    if not any(c.enabled for c in channels.values()):
        raise ConfigError("所有渠道都被禁用，服务无法提供任何模型")

    return GatewayConfig(server=server, channels=channels, api_keys=api_keys)