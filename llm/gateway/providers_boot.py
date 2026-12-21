"""渠道/账号加载（网关启动核心）——从 main.py lifespan 抽出的 provider 初始化。

两个消费方：
- main.py lifespan（内嵌）：``await bootstrap_providers()``（全默认参数，行为与
  拆分前一致：ModelClientPool.initialize() 连带启动 5 个定时循环 + 启动期在线认证）
- llm/gateway/app.py（独立网关进程）：``run_loops=False, online_auth_init=False``

run_loops=False 供「请求面」角色：只加载账号/模型快照供请求选路，不启动
刷新/清理/体检/定时检测/小时聚合 5 个循环——它们必须单例，由主服务或
llm.scheduler 进程承担。

online_auth_init=False：跳过启动期在线认证（init_all 的 recheck_auth 会拿凭据
逐个打上游换票）。请求面副本与主服务同时启动时，两份 init 流量叠加会触发上游
风控/WAF（实测 codearts CloudWAF 418）；账号健康态由主服务/定时面维护并写库，
请求面按需 recheck（请求失败自然触发），不需要启动时全量在线验证。

两者都为 False 时同时置 ``ModelClientPool._request_plane = True``：运行期所有
「主动打上游维护状态」的旁路（账号热加载后的 recheck_auth + refresh_models、
上游模型拉取）一并关闭——请求面进程只被动接受流量、读库内快照。
"""
from __future__ import annotations

from loguru import logger

import config
from channel import chat_protocols_from_legacy, _LEGACY_CHAT_KEYS
from providers import CustomProvider, EdgeOneAIProvider
from providers.cloudflare import CloudflareProvider
from providers.proxy_manager import get_proxy_manager
from proxy_utils import runtime_accounts
from rate_limiter import ModelClientPool


async def _migrate_deprecated_builtin_channels(provider_configs: dict) -> None:
    """把已下架的 CLI 逆向渠道旧行迁移成空代码渠道。

    规范行有两种形态：codebuddy 等模板派生行靠 builtin_type 认领；旧的 canonical
    copilot/atomcode/eaichat 行靠渠道名认领且没有 builtin_type。两者都要覆盖。
    """
    deprecated = {"copilot", "codebuddy", "atomcode", "eaichat", "qoder"}
    for provider_name, provider_config in list(provider_configs.items()):
        if not isinstance(provider_config, dict):
            continue
        builtin_type = provider_config.get("builtin_type") or ""
        legacy_key = builtin_type or provider_name
        if legacy_key not in deprecated:
            continue
        migrated = dict(provider_config)
        migrated["builtin_type"] = "code"
        migrated["code"] = ""
        provider_configs[provider_name] = migrated
        try:
            await config.CONFIG_STORE.write_provider_async(provider_name, migrated)
            logger.warning(
                f"渠道 {provider_name} 的 builtin_type={builtin_type!r} 已下架，"
                f"已迁移为代码渠道（code 为空）。请在管理端「源码」Tab 贴上对应 spec 后保存。"
            )
        except Exception as exc:
            logger.error(f"渠道 {provider_name} 下架迁移写回失败: {exc}")


async def bootstrap_providers(run_loops: bool = True, online_auth_init: bool = True) -> None:
    """注册内置/自定义/代码渠道 + 加载账号 + 初始化模型池。"""
    ModelClientPool._request_plane = not (run_loops or online_auth_init)

    # 注册内置提供商：只保留走官方公开 API 的 Cloudflare / EdgeOne。
    # copilot/codebuddy/atomcode/eaichat/qoder 已下架为「代码渠道」形态——
    # 见下方 _DEPRECATED_BUILTIN_TYPES 迁移，spec 源码由使用者自行粘贴。
    ModelClientPool.register_provider("cloudflare", CloudflareProvider)
    ModelClientPool.register_provider("edgeone-ai", EdgeOneAIProvider)

    provider_configs = await config.Config.get_providers()

    # 一次性迁移：旧渠道只有顶层 protocol/chat_path 而无 chat_protocols 时，合成一条协议行写回 DB。
    # 迁移后单一事实来源统一为 chat_protocols；顶层旧字段被移除。
    for provider_name, provider_config in list(provider_configs.items()):
        if not isinstance(provider_config, dict):
            continue
        existing = provider_config.get("chat_protocols")
        has_rows = isinstance(existing, list) and any(isinstance(x, dict) for x in existing)
        has_legacy = any(k in provider_config for k in _LEGACY_CHAT_KEYS)
        if has_rows and not has_legacy:
            continue
        rows = chat_protocols_from_legacy(provider_config)
        migrated = dict(provider_config)
        if rows:
            migrated["chat_protocols"] = rows
        for legacy_key in _LEGACY_CHAT_KEYS:
            migrated.pop(legacy_key, None)
        if migrated == provider_config:
            continue
        provider_configs[provider_name] = migrated
        try:
            await config.CONFIG_STORE.write_provider_async(provider_name, migrated)
            logger.info(f"渠道 {provider_name} 已迁移顶层协议字段到 chat_protocols")
        except Exception as exc:
            logger.warning(f"渠道 {provider_name} 协议字段迁移写回失败: {exc}")

    # 一次性迁移：CLI 逆向内置渠道（copilot/codebuddy/atomcode/eaichat/qoder）
    # 已下架为「代码渠道」形态——产品只发框架能力，spec 源码由使用者自行粘贴与分发。
    # 旧行的 builtin_type 改写成 "code"、code 留空：渠道进入代码渠道编辑器形态，
    # 用户贴上 spec 后保存即恢复。code 为空时下面加载分支会跳过并记一条 error。
    await _migrate_deprecated_builtin_channels(provider_configs)

    # 注册自定义渠道 / 基于内置模板创建的派生渠道（排除已内置的固定名称）
    BUILTIN_PROVIDERS = {"cloudflare", "edgeone-ai"}
    BUILTIN_PROVIDER_CLASSES = {
        "cloudflare": CloudflareProvider,
        "edgeone-ai": EdgeOneAIProvider,
    }
    # builtin_type 已删除但旧行仍在的渠道只 warn 一次，按 builtin_type 记名去重
    _warned_deprecated_builtin_types = set()
    for provider_name, provider_config in provider_configs.items():
        if provider_name in BUILTIN_PROVIDERS:
            continue
        builtin_type = provider_config.get("builtin_type") or ""
        builtin_class = BUILTIN_PROVIDER_CLASSES.get(builtin_type)
        if builtin_class:
            ModelClientPool.register_provider(provider_name, builtin_class)
            continue
        # 代码渠道：贴的 Python 源码 exec 出 spec 类，包成 CustomProvider 子类适配器。
        # 启动加载即跑，后续 CRUD 热更新走 admin._get_provider_class 同一 loader。
        if builtin_type == "code" and provider_config.get("code"):
            from providers.code_loader import load_code_provider_class, CodeChannelError
            try:
                code_cls = load_code_provider_class(provider_name, provider_config["code"])
            except CodeChannelError as exc:
                logger.error(f"代码渠道 {provider_name} 加载失败，跳过: {exc}")
                continue
            ModelClientPool.register_provider(provider_name, code_cls)
            continue
        # builtin_type 非空但对应类已删除（如用户尚未清理的 qwen/gemini 旧行）：
        # 兜底走 CustomProvider，用 base_url/chat_protocols 继续服务，避免启动即崩。
        if builtin_type:
            if builtin_type not in _warned_deprecated_builtin_types:
                _warned_deprecated_builtin_types.add(builtin_type)
                logger.warning(
                    f"渠道 {provider_name} 的 builtin_type={builtin_type!r} 已下线，"
                    f"回退为通用自定义渠道；请在管理端删除或重新保存该行。"
                )
            ModelClientPool.register_provider(provider_name, CustomProvider)
            continue
        if provider_config.get("type") == "custom" or provider_config.get("custom_channel"):
            ModelClientPool.register_provider(provider_name, CustomProvider)

    # 添加账号：渠道禁用只影响发送消息路由，不影响账号加载/认证/初始化/测试/模型同步。
    main_config = config.Config._load()
    proxies = main_config.get("proxies", [])
    # 先把代理池全量喂给共享 ProxyManager，再加账号：保证 provider 出站收口到
    # ProxyManager 时路由配置已就绪，network/url_prefix 账号不会因缺配置降级直连。
    # 该函数同时收敛 MARKETPLACE_PROXY_URL 合成代理（市场发行包下载依赖）。
    from proxy_utils import sync_proxy_manager_configs

    await sync_proxy_manager_configs(proxies)
    for provider_name, provider_config in provider_configs.items():
        accounts = runtime_accounts(provider_config.get("accounts", []), proxies)
        await ModelClientPool.add_accounts(provider_name, accounts)

    # 初始化账号与模型管理器（start_loops=False 时 5 个循环不启动，见 rate_limiter）
    await ModelClientPool.initialize(start_loops=run_loops, online_auth_init=online_auth_init)


__all__ = ["bootstrap_providers", "_migrate_deprecated_builtin_channels"]