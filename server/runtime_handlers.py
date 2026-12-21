"""跨实例同步 handler 注册：把 pubsub 事件落到本实例内存。

设计（见方案 Part E/F + docs/sync-subsystem-design.md）：
- 每类事件的 handler 从 DB/Redis 重读**单条**，更新本实例内存（消息不带全量数据）。
- 对账循环强制刷内存快照，兜底 pubsub 丢消息。
- 实体是**声明式**的：`SYNC_ENTITIES` 是唯一真相源，handler 与 reconciler 由它驱动注册；
  进程按角色（main / gateway / scheduler）只订自己需要的实体，不再共用一张全量表。
- 由各进程 lifespan 在"先订阅、再全量加载"之前调用 register_for_role(role)。
"""

from __future__ import annotations

from loguru import logger

import runtime_sync
from sync_registry import (
    ROLE_ALL,
    ROLE_GATEWAY,
    ROLE_MAIN,
    ROLE_SCHEDULER,
    SyncEntity,
    entities_for_role,
    register_entities,
)
from sync_probes import probe_for_config_key, probe_for_provider_config, probe_for_table

# 模型行对账节流：全量查库较贵（100+ 渠道 × 多模型），每 N 轮对账才真正扫一次。
_PROVIDER_MODELS_RECONCILE_EVERY = 5
_provider_models_reconcile_tick = 0
# 冻结态对账节流：逐账号 GET+TTL + 全库 SCAN 冻结节，4 个网关 worker 每分钟全量
# 扫一遍太重。事件路径覆盖正常变更，这里只是丢事件兜底，5 分钟时窗足够。
_COOLDOWNS_RECONCILE_EVERY = 5
_cooldowns_reconcile_tick = 0
# 限流策略对账节流（与模型行对账同口径：事件路径覆盖正常变更，对账只是兜底）。
_LIMIT_POLICY_RECONCILE_EVERY = 5
_limit_policies_reconcile_tick = 0


def _apply_channel_config(name: str, cfg: dict) -> None:
    """把渠道配置快照应用到运行池的 Channel（enabled/协议/健康检查等配置桶）。

    只更新配置桶，保留模型表与运行统计（Channel.apply 语义）。事件与 60s 对账
    共用，避免两处各写一份 provider_extra 装配口径。
    """
    from rate_limiter import ModelClientPool

    pool = ModelClientPool.get_provider_pool(name)
    if pool is None or pool.channel is None:
        return
    provider_extra = {k: v for k, v in cfg.items() if k not in ("accounts", "rate_limit")}
    provider_extra.update({"provider_name": name, "rate_limit": cfg.get("rate_limit", {})})
    pool.channel.apply(provider_extra)


def _code_source_hash(cfg: dict) -> str:
    """渠道源码指纹（必须与 code_loader._CLASS_CACHE 的 key 完全一致：sha1(源码原文)）。

    非代码渠道返回空串；空源码也返回空串（视为「没有可比的类」）。
    注意不能像 admin._code_fingerprint 那样先规范化换行——那样算出的值与
    加载器缓存里存的 hash 不同，会让每次对账都误判「源码变了」而反复重建池。
    """
    if str(cfg.get("builtin_type") or "") != "code":
        return ""
    source = str(cfg.get("code") or "")
    if not source.strip():
        return ""
    import hashlib

    return hashlib.sha1(source.encode("utf-8")).hexdigest()


def _runtime_code_hash(name: str) -> str | None:
    """本进程**运行池里实际挂着**的该渠道源码指纹；未入池 / 池里不是代码渠道返回 None。

    必须读池里的 ``client_class``，不能读 ``code_loader._CLASS_CACHE``：后者只要被任何
    一次 ``_get_provider_class`` 解析刷新过，就会等于 DB 的当前哈希，但池里的 ``client_class``
    仍是旧类——拿缓存当基准会让对账/事件误判「源码没变」而**永不重建池**，跨进程热更新
    （gateway / scheduler 收到渠道 code 变更后换类）就此失效。``client_class.__code_source_hash__``
    由 ``code_loader`` 在 exec 出类时烙上，才是池里真正跑的那版源码。
    """
    from rate_limiter import ModelClientPool

    pool = ModelClientPool.get_provider_pool(name)
    if pool is None:
        return None
    cls = getattr(pool, "client_class", None)
    if cls is None:
        return None
    return getattr(cls, "__code_source_hash__", None) or None


def _provider_is_loadable(cfg: dict) -> bool:
    """该渠道行在启动引导阶段是否会被注册进运行池。

    与 ``providers_boot.bootstrap_providers`` 的注册条件同一口径：内置渠道、代码渠道、
    自定义渠道（``type=custom`` / ``custom_channel``）。用于对账时区分「新建渠道尚未入池」
    与「历史遗留、本就不该加载」的行——后者不能被对账强行建池。
    """
    return bool(
        (cfg.get("builtin_type") or "")
        or cfg.get("type") == "custom"
        or cfg.get("custom_channel")
        or str(cfg.get("name") or "") in ("cloudflare", "edgeone-ai")
    )


def _needs_full_provider_reload(name: str, cfg: dict) -> str:
    """判断接收端是否需要整体重建该渠道池（换类 / 首次入池）。

    返回原因字符串（空串 = 只需就地刷新配置桶）：
    - ``"missing"``：本进程还没有这个渠道的运行池（新建渠道，或启动后首次出现）。
    - ``"code"``：代码渠道的源码变了，已加载的类与 DB 不一致，必须重新 exec 换类。
    """
    from rate_limiter import ModelClientPool

    if ModelClientPool.get_provider_pool(name) is None:
        return "missing"
    expected = _code_source_hash(cfg)
    if expected and expected != (_runtime_code_hash(name) or ""):
        return "code"
    return ""


# 完整重载失败的冷却窗口（秒）：非法源码等持久性错误不逐分钟刷屏日志。
_RELOAD_FAILURE_COOLDOWN = 300
_last_reload_failure_at: dict[str, float] = {}


async def _reload_provider_full(name: str, cfg: dict, reason: str) -> None:
    """接收端完整重载：换类 / 建池，并立即重灌模型表（缩小白屏窗口）。

    失败（典型：贴了非法源码的代码渠道，``_get_provider_class`` 抛 400）时给一个
    冷却窗口：否则 60s 对账每轮都重试、日志每分钟刷一遍。冷却期内跳过，窗口过后
    继续重试（修好源码后自然恢复）。
    """
    import time

    import admin

    failed_at = _last_reload_failure_at.get(name)
    if failed_at is not None and (time.time() - failed_at) < _RELOAD_FAILURE_COOLDOWN:
        logger.debug("[runtime_handlers] 渠道 {} 重载冷却中（原因={}）", name, reason)
        return
    logger.info("[runtime_handlers] 渠道 {} 完整重载（原因={}）", name, reason)
    try:
        await admin._load_provider_runtime(name, cfg)
    except Exception as exc:
        _last_reload_failure_at[name] = time.time()
        logger.warning(
            "[runtime_handlers] 渠道 {} 完整重载失败（{}s 内不再重试）: {}",
            name, _RELOAD_FAILURE_COOLDOWN, exc,
        )
        raise
    _last_reload_failure_at.pop(name, None)


async def _on_channel_event(name: str | None, payload: dict) -> None:
    """渠道配置变更：刷新内存快照 + 应用配置桶；换类/新建时整体重建运行池。

    事件本身只带渠道名，接收端从 DB 重读权威行。三类需要重建池的场景：
    - 本进程还没有该渠道池（新建渠道，或本进程启动后首次收到）→ 建池；
    - 代码渠道 ``code`` 变化 → 重新 exec 换类（旧池持有旧类，不换就永不生效）；
    - 其余配置变更 → 就地 ``Channel.apply`` 刷新配置桶，保留运行统计。
    """
    if not name:
        return
    try:
        import config
        from rate_limiter import ModelClientPool

        try:
            cfg = await config.CONFIG_STORE.read_provider_async(name)  # 刷新 _providers_cache[name]
        except FileNotFoundError:
            # 渠道被删：read_provider_async 对不存在的渠道抛 FileNotFoundError，借此清内存快照 + 移除运行池
            store = config.CONFIG_STORE
            if getattr(store, "_providers_cache", None) is not None:
                store._providers_cache.pop(name, None)
            pool = ModelClientPool._provider_pools.pop(name, None)
            if pool is not None:
                for client in list(getattr(pool, "clients", []) or []):
                    try:
                        await client.provider.close()
                    except Exception:  # noqa: BLE001 — 释放资源失败不阻断移除
                        pass
            return
        reason = _needs_full_provider_reload(name, cfg)
        if reason:
            await _reload_provider_full(name, cfg, reason)
        else:
            # 就地刷新：配置桶 + 账号限额 + billing_mode。事件不带 changed_keys，
            # 统一按「rate_limit/billing_mode 可能变了」处理——这两个字段的更新
            # 都是幂等的，代价只有几次内存赋值，换来 rate_limit 改动不再等 60s 对账。
            import admin

            admin._hot_update_custom_provider(name, cfg, {"rate_limit", "billing_mode"})
    except Exception as exc:
        logger.warning(f"[runtime_handlers] channel 事件 {name} 处理失败: {exc}")


async def _on_account_event(name: str | None, payload: dict) -> None:
    """单账号变更：重读该渠道配置 → 热加载/移除该账号入池。

    name 形如 "provider:username"；extra 也带 provider/username。
    """
    extra = payload.get("extra") or {}
    provider = extra.get("provider")
    username = extra.get("username")
    if not provider and name and ":" in str(name):
        provider, username = str(name).split(":", 1)
    if not provider or not username:
        return
    try:
        import config
        import admin
        from rate_limiter import ModelClientPool

        # 账号的 proxy_id 要靠 main 配置里的代理池才能解析成 proxy_config_id（出站路由
        # 真相字段）。read_provider_async 只刷渠道快照，不碰 _main_cache——本机若还没
        # 收到 EVENT_PROXY，新建的代理条目查不到就会把账号误解析成直连。故先刷 main。
        try:
            await config.CONFIG_STORE.read_main_async()
        except Exception as exc:  # noqa: BLE001
            # 尽力而为：读失败仍用现有 main 缓存继续。阻断整条账号更新（含凭据变更）
            # 比短暂的代理解析漂移代价更大，且 EVENT_PROXY / 60s 对账会纠正。
            logger.warning(f"[runtime_handlers] account 事件 {name} 刷新 main 配置失败: {exc}")

        try:
            cfg = await config.CONFIG_STORE.read_provider_async(provider)
        except FileNotFoundError:
            return
        account = next(
            (a for a in cfg.get("accounts", []) if a.get("username") == username), None
        )
        if account is None:
            # 该账号已被删：从运行池移除。
            admin._remove_account_from_pool(provider, username)
            return
        if ModelClientPool.get_provider_pool(provider):
            admin._reload_account_into_pool(
                provider, account, admin._provider_rpm(cfg), admin._provider_extra(provider, cfg)
            )
    except Exception as exc:
        logger.warning(f"[runtime_handlers] account 事件 {name} 处理失败: {exc}")


async def _on_model_event(name: str | None, payload: dict) -> None:
    """渠道模型行变更：重灌该渠道 Channel.models + 置脏 _models。"""
    if not name:
        return
    try:
        from db import PostgresClient
        from rate_limiter import ModelClientPool

        rows = await PostgresClient.list_provider_models(name)
        ModelClientPool.reload_channel_models(name, rows)
    except Exception as exc:
        logger.warning(f"[runtime_handlers] model 事件 {name} 处理失败: {exc}")


async def _reload_catalog_and_mark_models_dirty(reason: str) -> bool:
    """从 DB 重载目录；仅快照变化时置脏 /v1/models。"""
    import model_catalog
    from rate_limiter import ModelClientPool

    changed = await model_catalog.reload_from_db(reason=reason)
    if changed:
        ModelClientPool._mark_models_dirty()
    return changed


async def _on_metadata_event(name: str | None, payload: dict) -> None:
    """模型元数据变更：重载本实例目录，变化时置脏 /v1/models。"""
    try:
        await _reload_catalog_and_mark_models_dirty(f"sync:metadata:{name or '__all__'}")
    except Exception as exc:
        logger.warning(f"[runtime_handlers] metadata 事件 {name} 处理失败: {exc}")


async def _on_group_event(name: str | None, payload: dict) -> None:
    """模型组变更：重载本实例目录，变化时置脏 /v1/models。"""
    try:
        await _reload_catalog_and_mark_models_dirty(f"sync:group:{name or '__all__'}")
    except Exception as exc:
        logger.warning(f"[runtime_handlers] group 事件 {name} 处理失败: {exc}")


async def _on_apikey_event(name: str | None, payload: dict) -> None:
    """API Key 事件：两类语义，按 extra 区分。

    - ``extra.snapshot``：Key 增删改。鉴权走内存快照，本实例必须重读 DB 才能看到
      其它进程的写入，否则新建的 Key 在这里一直 401、被删的 Key 一直可用。
      重灌时不再广播，避免与发起方互相激发。
    - ``extra.blocked_field``：限流 block 状态变更。广播只作为触发信号；
      blocked_until 的权威值在 Redis 计数窗口的 TTL 里。不直接采用
      payload.extra.until，避免广播体失真时内存与权威存储脱离。
    """
    subject = name
    extra = payload.get("extra") or {}
    if extra.get("snapshot"):
        try:
            import config

            await config.Config.refresh_api_keys_cache(broadcast=False)
        except Exception as exc:
            logger.warning(f"[runtime_handlers] apikey 快照事件处理失败: {exc}")
        return
    field = extra.get("blocked_field")
    if not subject or not field:
        return
    try:
        from limits.backend import RedisLimitBackend
        from rate_limiter import RateLimiter

        until = await RedisLimitBackend.get_api_key_block_until(subject, field)
        if until is None:
            # Redis 里已无该 block（过期或被清）：与权威对齐，清掉本实例内存 block。
            RateLimiter.clear_block_event(subject, field)
            return
        RateLimiter.apply_block_event(subject, field, until)
    except Exception as exc:
        logger.warning(f"[runtime_handlers] apikey 事件 {subject} 处理失败: {exc}")


async def _on_cooldown_event(name: str | None, payload: dict) -> None:
    """账号/模型级冻结解冻事件：按 name 回查 Redis 权威冷却，落到本实例内存镜像。

    name 形如 ``provider:username``（账号级）或 ``model-tpm:model_id``（模型 TPM）。
    广播只作为触发信号；冷却到期时间权威在 Redis（TTL），不采用 payload.extra.until。
    """
    extra = payload.get("extra") or {}
    if extra.get("scope") == "model_tpm":
        # 模型 TPM 冷却按 (渠道, 模型) 隔离；旧版事件没有 provider 字段，无法定位渠道，忽略。
        provider_name = str(extra.get("provider") or "")
        model_id = str(extra.get("model_id") or "")
        if not provider_name or not model_id:
            return
        try:
            from limits.backend import RedisLimitBackend
            from rate_limiter import ModelClientPool

            until = await RedisLimitBackend.get_model_tpm_cooldown_until(provider_name, model_id)
            if until is None:
                ModelClientPool.clear_model_tpm_cooldown_event(provider_name, model_id)
                return
            ModelClientPool.apply_model_tpm_cooldown_event(provider_name, model_id, until)
        except Exception as exc:
            logger.warning(f"[runtime_handlers] model_tpm cooldown 事件处理失败: {exc}")
        return

    provider = extra.get("provider")
    username = extra.get("username")
    if not provider or not username:
        if name and ":" in str(name):
            provider, username = str(name).split(":", 1)
    if not provider or not username:
        return
    model_id = extra.get("model_id")
    cleared = bool(extra.get("cleared"))
    try:
        from limits.backend import RedisLimitBackend
        from rate_limiter import ModelClientPool

        if model_id:
            # 模型级：显式解冻事件（cleared）才清镜像；否则以 Redis 为权威——读到就设镜像，
            # 读不到（SET 尚未落地/竞态、Redis 抖动）不清，避免误清导致月底冻结被选号重新选中。
            if cleared:
                ModelClientPool.clear_cooldown_event(provider, username, model_id)
                return
            info = await RedisLimitBackend.get_account_model_cooldown_info(provider, username, model_id)
            if info is None:
                return
            # permanent → until=None；临时 → until 为到期点。
            until = None if info.get("permanent") else float(info.get("until") or 0)
            ModelClientPool.apply_cooldown_event(
                provider, username, model_id, until, str(info.get("reason") or "")
            )
            return
        if cleared:
            # 账号级显式解冻事件：发送端已经清过内存 + Redis 兜底键，接收端直接清镜像即可。
            # **绝不能回读 Redis**：发送端的 DEL 与广播是两个异步任务，广播先到时回读会
            # 读到尚未删除的旧键，把「额度耗尽」条件态重新装回来——签到成功后账号仍显示
            # 额度耗尽、且 60s 对账只加不清，一旦复活就再也不会自己消失（2026-12-02 回归）。
            ModelClientPool.clear_cooldown_event(
                provider, username, None,
                condition_kind=extra.get("condition_kind"),
            )
            return
        info = await RedisLimitBackend.get_account_cooldown_info(provider, username)
        if info is None:
            ModelClientPool.clear_cooldown_event(provider, username, None)
            return
        until = None if info.get("permanent") else float(info.get("until") or 0)
        ModelClientPool.apply_cooldown_event(
            provider, username, None, until, str(info.get("reason") or ""),
            str(info.get("category") or "")
        )
    except Exception as exc:
        logger.warning(f"[runtime_handlers] cooldown 事件 {name} 处理失败: {exc}")
        return
    # 认证状态顺带回灌：任何进程做认证/冻结都可能更新 auth_ok/auth_error（写 Redis），
    # 这里把最新值同步到本实例内存，避免「scheduler 认证完、gateway 仍认为未认证」。
    try:
        from limits.backend import RedisLimitBackend
        from rate_limiter import ModelClientPool

        auth = await RedisLimitBackend.get_account_auth_state(provider, username)
        if auth is not None:
            ModelClientPool.apply_auth_state_event(
                provider, username,
                ok=bool(auth.get("ok")), error=str(auth.get("error") or ""),
                checked_at=float(auth.get("checked_at") or 0),
            )
    except Exception as exc:
        logger.debug(f"[runtime_handlers] auth 状态回灌失败 {name}: {exc}")


async def _refresh_proxy_runtime() -> None:
    """兼容调用点，统一委托公共代理同步服务。"""
    from proxy_runtime import refresh
    await refresh()


async def _on_proxy_event(name: str | None, payload: dict) -> None:
    await _refresh_proxy_runtime()


async def _on_main_config_event(name: str | None, payload: dict) -> None:
    """主配置变更：从权威存储重读并替换本实例内存缓存。

    output_interception_rules 等请求热路径配置均由 Config._load() 读取 _main_cache；
    编译后的拦截正则使用规则内容作为缓存键，因此主配置刷新后下一请求会自然重编译。
    """
    try:
        import config

        await config.CONFIG_STORE.read_main_async()
    except Exception as exc:
        logger.warning(f"[runtime_handlers] 主配置事件处理失败: {exc}")


async def _on_header_templates_event(name: str | None, payload: dict) -> None:
    """全局 Header 模板变更：从 DB 重读列表并替换本机同步缓存。"""
    try:
        from db import PostgresClient
        from rate_limiter import ModelClientPool

        templates = await PostgresClient.get_header_templates()
        ModelClientPool.set_header_template_cache(templates)
    except Exception as exc:
        logger.warning(f"[runtime_handlers] Header 模板事件处理失败: {exc}")


async def _on_model_rule_templates_event(name: str | None, payload: dict) -> None:
    """全局模型规则模版变更：从 DB 重读列表并替换本机模版缓存。

    模版引用是活引用——改模版不改任何渠道配置，靠这里回灌让下一轮模型同步生效。
    """
    try:
        import channel
        from db import PostgresClient

        templates = await PostgresClient.get_model_rule_templates()
        channel.set_model_rule_template_cache(templates)
    except Exception as exc:
        logger.warning(f"[runtime_handlers] 模型规则模版事件处理失败: {exc}")


async def _on_limit_policy_event(name: str | None, payload: dict) -> None:
    """渠道限流/冷却/冻结策略变更：清本进程策略缓存 → 回源生效值 → 应用进池账号。

    ``get_effective_provider_policy_sync``（冻结规则热路径读的那个）只读进程内缓存，
    且 ``peek_cached_provider_policy`` 不按 TTL 过期。若不广播 + 回源，接收端会
    永远沿用启动时那份策略——改冻结规则/账号限额在网关不生效、只有重启才更新。
    """
    if not name:
        return
    try:
        import admin
        from limit_policy_store import clear_policy_cache, get_effective_provider_policy

        clear_policy_cache(name)
        policy = await get_effective_provider_policy(name, refresh=True)
        admin._apply_policy_to_runtime(name, policy)
    except Exception as exc:
        logger.warning(f"[runtime_handlers] limit_policy 事件 {name} 处理失败: {exc}")


async def _reconcile_limit_policies() -> None:
    """60s 对账：兜底 EVENT_LIMIT_POLICY 丢消息。

    节流到每 5 轮（默认 5 分钟）才全量回源一次——逐渠道查 provider_limit_policies
    100+ 行本身不贵，但 60s 一次太频繁；策略变更本来就有事件路径 + 事件里已回源。
    """
    global _limit_policies_reconcile_tick
    _limit_policies_reconcile_tick += 1
    if _limit_policies_reconcile_tick % _LIMIT_POLICY_RECONCILE_EVERY != 1:
        return
    try:
        import admin
        from limit_policy_store import clear_policy_cache, get_effective_provider_policy
        from rate_limiter import ModelClientPool

        for provider_name in list(ModelClientPool._provider_pools.keys()):
            try:
                clear_policy_cache(provider_name)
                policy = await get_effective_provider_policy(provider_name, refresh=True)
                admin._apply_policy_to_runtime(provider_name, policy)
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    f"[runtime_handlers] limit_policy 对账 provider={provider_name} 失败: {exc}"
                )
    except Exception as exc:
        logger.warning(f"[runtime_handlers] limit_policy 对账失败: {exc}")


async def _reconcile_catalog() -> None:
    """60s 对账：重载模型组/元数据目录，兜底 pubsub 丢消息。"""
    try:
        await _reload_catalog_and_mark_models_dirty("reconcile:catalog")
    except Exception as exc:
        logger.warning(f"[runtime_handlers] 模型目录对账失败: {exc}")


async def _reconcile_providers() -> None:
    """60s 对账：强制从 DB 重灌渠道配置内存快照 + 账号运行态，兜底 pubsub 丢消息。

    reload_from_db 只刷 _providers_cache（快照层），运行池里的 AccountClient 对象
    （concurrent/balance/disabled/is_frozen/credentials 等）不会被它纠正。跨实例丢
    EVENT_ACCOUNT 时，本机快照已含新值但运行对象仍持旧值——选路读的是运行对象。
    所以刷完快照再遍历渠道账号调 _reload_account_into_pool，就地对齐运行对象字段
    （保留 _in_flight/冷却/统计/auth 缓存）。就地更新已确保每 60s 跑一次无副作用。

    遍历 DB 账号只能修正「存在但字段漂移」，修不了「DB 已删、运行池还留着」——丢一条
    EVENT_ACCOUNT 删除事件的实例会无限期拿已删账号继续发请求。故本函数还要反向对账：
    DB 账号名集合之外的运行对象一律移出池。
    """
    try:
        import config
        # write_cache=False：对账只读不写缓存。回写是写路径的职责，这里再逐渠道
        # json.dumps + SET 一遍纯属重复劳动（渠道上百时每 60s × 每 worker 一遍）。
        await config.Config.reload_from_db(write_cache=False)
    except Exception as exc:
        logger.warning(f"[runtime_handlers] 渠道配置对账失败: {exc}")
    # 账号运行态对账：兜底 EVENT_ACCOUNT pubsub 丢消息导致的运行对象漂移。
    try:
        import admin
        from rate_limiter import ModelClientPool
        providers = await config.Config.get_providers()
        # 先刷新 main 配置并只规范化一次代理池，再复用于全部账号；否则每个账号各自
        # _read_proxies 会产生 O(账号数 × 代理数) 的重复解析，且可能读到陈旧 main 缓存。
        try:
            await config.CONFIG_STORE.read_main_async()
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[runtime_handlers] 账号对账刷新 main 配置失败: {exc}")
        proxies = admin._read_proxies()
        for provider_name, cfg in (providers or {}).items():
            if not isinstance(cfg, dict):
                continue
            # 换类/新建：与事件路径同一套判定，兜底丢 EVENT_CHANNEL 的实例。
            # 「池缺失」只对本该入池的行建池——历史遗留、引导阶段就不加载的行不能被
            # 对账强行拉起来（否则每 60s 都会尝试注册一批本不该存在的渠道）。
            reason = _needs_full_provider_reload(provider_name, cfg)
            if reason == "missing" and not _provider_is_loadable(cfg):
                reason = ""
            if reason:
                try:
                    await _reload_provider_full(provider_name, cfg, reason)
                except Exception as exc:  # noqa: BLE001
                    logger.warning(f"[runtime_handlers] 渠道对账整体重载 provider={provider_name} 失败: {exc}")
                    continue
            pool = ModelClientPool.get_provider_pool(provider_name)
            if pool is None:
                continue  # 渠道未入池（禁用/未初始化），跳过；入池由上面的重载负责
            # 渠道配置桶（enabled/协议/健康检查）对账：EVENT_CHANNEL 丢失时运行池
            # 会一直停在旧 enabled——禁用渠道继续被选路，或已启用渠道不接流量。
            try:
                _apply_channel_config(provider_name, cfg)
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"[runtime_handlers] 渠道配置对账 provider={provider_name} 失败: {exc}")
            rpm = admin._provider_rpm(cfg)
            extra = admin._provider_extra(provider_name, cfg)
            accounts = cfg.get("accounts", [])
            for account in accounts:
                try:
                    admin._reload_account_into_pool(
                        provider_name, account, rpm, extra, proxies=proxies
                    )
                except Exception as exc:
                    logger.warning(f"[runtime_handlers] 账号对账 provider={provider_name} account={account.get('username')} 失败: {exc}")
            # 反向对账：清理 DB 已不存在的运行对象（丢删除事件的兜底）。
            # 空账号列表也照常执行——渠道账号被清空同样要清池；但只在快照确实读到该渠道
            # 配置时才走（外层已按 providers 遍历，cfg 来自 DB 快照，不会是缺失态）。
            db_usernames = {a.get("username") for a in accounts if isinstance(a, dict)}
            stale = [c.username for c in pool.clients if c.username not in db_usernames]
            if stale:
                # 移除前用一次直连 PG 读复核。上面的快照取自本轮开头的 reload_from_db，
                # 而 add_account 是「先写 DB 再入池」：若某账号的写入刚好在快照之后、入池
                # 又在这里之前，它就会被误判成已删而遭误删（虽然下一轮对账会补回，但中间
                # 60s 该账号不可用）。复核只在确实要删时发生，无 stale 的常态零额外开销。
                # 不走 CONFIG_STORE.read_provider_async——那层有 Redis 缓存，复核要读权威源。
                try:
                    from db import PostgresClient
                    fresh = await PostgresClient.get_provider_config(provider_name)
                except Exception as exc:  # noqa: BLE001
                    fresh, exc_hint = None, exc
                    logger.warning(f"[runtime_handlers] 账号对账复核 provider={provider_name} 读 DB 失败，跳过本轮移除: {exc_hint}")
                    stale = []
                else:
                    if fresh is None:
                        # 渠道行已不存在：整渠道退场由 channel 事件负责，这里不越权清池。
                        stale = []
                    else:
                        confirmed = {
                            a.get("username")
                            for a in (fresh.get("accounts") or [])
                            if isinstance(a, dict)
                        }
                        stale = [u for u in stale if u not in confirmed]
            for username in stale:
                try:
                    admin._remove_account_from_pool(provider_name, username)
                    logger.info(f"[runtime_handlers] 账号对账移除已删账号 provider={provider_name} account={username}")
                except Exception as exc:
                    logger.warning(f"[runtime_handlers] 账号对账移除 provider={provider_name} account={username} 失败: {exc}")
    except Exception as exc:
        logger.warning(f"[runtime_handlers] 账号运行态对账失败: {exc}")
    # 代理池对账：兜底代理池 pubsub 丢消息/Redis 不可用/订阅重连期间的遗漏。
    # 代理对账由公共 proxy_runtime 独立注册。


async def _reconcile_cooldowns() -> None:
    """60s 对账：以 Redis 兜底键为准回灌账号级/模型级冻结 + 条件态 + 模型 TPM 冷却。

    冻结/条件态只活在进程内存 + Redis，pubsub 只发「变更那一刻」的增量事件：
    进程重启期间、订阅断线重连、事件丢失都会让某实例对历史冻结长期失明——额度
    耗尽/凭证失效账号在 state()=CHECKING 下被反复选中（2026-11-24 CatPaw 实锤）。
    模型 TPM 冻结同样只在内存镜像里判（选路热路径不查 Redis）。

    口径是「只加不清」：Redis 抖动/键刚写入尚不可见时宁可多冻不可误清；清方向
    由事件（cleared）与成功路径（clear_runtime_freeze_on_success）负责。
    """
    global _cooldowns_reconcile_tick
    _cooldowns_reconcile_tick += 1
    if _cooldowns_reconcile_tick % _COOLDOWNS_RECONCILE_EVERY != 1:
        return
    try:
        from limits.backend import RedisLimitBackend
        from rate_limiter import ModelClientPool

        if RedisLimitBackend.redis() is None:
            return  # Redis 不可用：本轮回灌全跳过（读不到 ≠ 没有）
        await ModelClientPool.restore_runtime_state()
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[runtime_handlers] 冻结态对账失败: {exc}")


def _model_row_signature(row: dict) -> tuple:
    """模型行对账签名：只取运行时路由真正读的字段，避免每分钟无谓重灌。"""
    import json as _json

    extra = row.get("extra_config") or {}
    if not isinstance(extra, dict):
        extra = {}
    return (
        row.get("model_id"),
        row.get("upstream_model_id"),
        row.get("enabled") is not False,
        row.get("cost_multiplier"),
        _json.dumps(extra, sort_keys=True, ensure_ascii=False),
    )


async def _reconcile_provider_models() -> None:
    """60s 对账：渠道模型行（enabled/映射/配置）与 DB 对齐，兜底 EVENT_MODEL 丢消息。

    请求面启动只 ``refresh_models`` 一次、之后只靠事件增量：丢一条 EVENT_MODEL，
    该实例的模型路由表（含模型停用）会陈旧到下次重启。一次全量查询后在内存里
    按渠道算签名，只有变化的渠道才重灌（重灌会置 /v1/models 脏 + 清理幽灵冻结）。

    模型行变更频率很低，全量查询本身也不便宜（100+ 渠道 × 多模型），这里节流到
    每 5 轮（默认 5 分钟）才真正查库；其余轮次直接返回。
    """
    global _provider_models_reconcile_tick
    _provider_models_reconcile_tick += 1
    if _provider_models_reconcile_tick % _PROVIDER_MODELS_RECONCILE_EVERY != 1:
        return
    try:
        from db import PostgresClient
        from rate_limiter import ModelClientPool

        rows = await PostgresClient.list_provider_models(None)
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[runtime_handlers] 模型行对账读 PG 失败: {exc}")
        return
    per_provider: dict[str, list[dict]] = {}
    for r in rows or []:
        provider = r.get("provider")
        if provider:
            per_provider.setdefault(provider, []).append(r)
    for provider_name, pool in list(ModelClientPool._provider_pools.items()):
        channel = getattr(pool, "channel", None)
        if channel is None:
            continue
        fresh = [ModelClientPool._route_row_from_db(r) for r in per_provider.get(provider_name, [])]
        current = list(getattr(channel, "models", None) or [])
        if sorted(map(_model_row_signature, fresh)) == sorted(map(_model_row_signature, current)):
            continue
        try:
            ModelClientPool.reload_channel_models(provider_name, per_provider.get(provider_name, []))
            logger.info(f"[runtime_handlers] 模型行对账重灌 provider={provider_name} rows={len(fresh)}")
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[runtime_handlers] 模型行对账重灌失败 provider={provider_name}: {exc}")


async def _reconcile_main_config() -> None:
    """60s 对账：强制重读主配置，兜底 PubSub 丢消息或 Redis 不可用。"""
    await _on_main_config_event("__default__", {})


async def _reconcile_header_templates() -> None:
    """60s 对账：重读 Header 模板列表，兜底 PubSub 丢消息。"""
    await _on_header_templates_event("__default__", {})


async def _reconcile_model_rule_templates() -> None:
    """60s 对账：重读模型规则模版列表，兜底 PubSub 丢消息。"""
    await _on_model_rule_templates_event("__default__", {})


async def _reconcile_api_keys() -> None:
    """60s 对账：重灌 API Key 内存快照，兜底 pubsub 丢消息。

    鉴权直接读这份快照，漏一条事件的后果是「新建 Key 一直 401 / 已删 Key 一直可用」，
    必须有对账兜底。另外快照事件全部共用同一个 name 哨兵，_dispatch 的按 (type,name)
    版本去重在多实例时钟偏斜下会丢掉本该处理的一条——这里同样是那种情况的兜底。
    """
    try:
        import config

        await config.Config.refresh_api_keys_cache(broadcast=False)
    except Exception as exc:
        logger.warning(f"[runtime_handlers] API Key 快照对账失败: {exc}")


async def _on_channel_catalog_event(_name: str | None, _payload: dict) -> None:
    from user_platform.marketplace.channel_catalog import reload_from_db
    await reload_from_db()


async def _reconcile_channel_catalog() -> None:
    await _on_channel_catalog_event("__all__", {})


async def _on_node_release_event(_name: str | None, _payload: dict) -> None:
    """节点发行版本广播：从 PG 重载快照，让其他实例无需等 sync_loop 即时生效。"""
    try:
        import node_release_catalog
        await node_release_catalog.reload_from_db()
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[runtime_handlers] 节点发行快照重载失败: {exc}")


async def _reconcile_node_release() -> None:
    await _on_node_release_event("__all__", {})


async def _on_mobile_release_event(_name: str | None, _payload: dict) -> None:
    """移动端发行版本广播：从 PG 重载快照（与节点同构）。"""
    try:
        import mobile_release_catalog
        await mobile_release_catalog.reload_from_db()
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[runtime_handlers] 移动端发行快照重载失败: {exc}")


async def _reconcile_mobile_release() -> None:
    await _on_mobile_release_event("__all__", {})


async def _on_device_control_release_event(_name: str | None, _payload: dict) -> None:
    """设备控制 App 发行版本广播：从 PG 重载快照（与节点/移动端同构）。"""
    try:
        import device_control_release_catalog
        await device_control_release_catalog.reload_from_db()
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[runtime_handlers] 设备控制 App 发行快照重载失败: {exc}")


async def _reconcile_device_control_release() -> None:
    await _on_device_control_release_event("__all__", {})


async def _on_tokenizer_vocab_event(repo: str | None, _payload: dict) -> None:
    """词表更新广播：失效本实例缓存并从 PG 重载该 repo，保证估算口径一致。"""
    if not repo:
        return
    try:
        import usage_utils
        usage_utils.invalidate_hf_tokenizer_cache(repo)
        await usage_utils.load_hf_tokenizer_from_pg(repo)
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[runtime_handlers] 词表重载失败 repo={repo}: {exc}")


async def _reconcile_tokenizer_vocabs() -> None:
    """60s 对账：PG 词表更新晚于本实例内存 seen 时，重载该 repo。

    兜底 pubsub 丢消息（Redis 不可用 / 订阅重连空窗）。词表更新很罕见，
    每轮只比对 updated_at 版本号，不读 content，开销可忽略。
    """
    try:
        import usage_utils
        from db import PostgresClient
        if not PostgresClient.pool:
            return
        versions = await PostgresClient.get_tokenizer_vocab_versions()
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[runtime_handlers] 词表对账读 PG 失败: {exc}")
        return
    for repo, updated_at in versions:
        seen = (usage_utils._HF_VOCAB_META.get(repo) or {}).get("updated_at") or 0
        if updated_at and updated_at > seen:
            try:
                usage_utils.invalidate_hf_tokenizer_cache(repo)
                await usage_utils.load_hf_tokenizer_from_pg(repo)
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"[runtime_handlers] 词表对账重载失败 repo={repo}: {exc}")


def register_all() -> None:
    """注册全部事件 handler + 对账回调（等价 role=ROLE_ALL）。lifespan 在订阅前调用。"""
    from proxy_runtime import register as register_proxy_runtime
    register_proxy_runtime()
    register_entities(SYNC_ENTITIES, role=ROLE_ALL)


def register_for_role(role: str) -> dict[str, int]:
    """按进程角色登记同步实体：网关/定时面/主服务各自订自己需要的。

    与 register_all() 的区别只在过滤（register_all = ROLE_ALL，行为完全不变）。
    拆分部署下三个进程曾共用一份无差别注册表，网关被迫每 60s 全量重读它零引用的
    市场/节点目录；角色化后「谁需要什么」写在实体声明里，不再靠事后删特例。
    详见 docs/sync-subsystem-design.md。
    """
    from proxy_runtime import register as register_proxy_runtime
    register_proxy_runtime()
    return register_entities(SYNC_ENTITIES, role=role)

# ==================== 同步实体声明（唯一真相源）====================
# 每个实体一行：谁需要它（subscribers）、怎么实时更新（handler）、怎么兜底（reconciler）。
# 新增一类需要跨进程同步的数据时，只需在这里加一行——不再有「写了 handler 忘了
# reconciler」或「忘了加进 register_all」的漏项形态。
#
# 顺序即 reconciler 注册顺序（与重构前逐一对应，便于对照与回滚）。
# 角色归属依据 docs/architecture.md §14.1 与 docs/sync-subsystem-design.md §1.3：
# 市场/节点域的版本目录只有 main 需要（网关/定时面 grep 无任何读取点）。
_ALL = frozenset({ROLE_MAIN, ROLE_GATEWAY, ROLE_SCHEDULER})
_MAIN_ONLY = frozenset({ROLE_MAIN})

SYNC_ENTITIES: tuple[SyncEntity, ...] = (
    # ① 模型目录（模型组 + 元数据，同源 model_groups，一个对账覆盖两者）
    SyncEntity(
        name="model_catalog",
        scope="global",
        subscribers=_ALL,
        event_type=runtime_sync.EVENT_METADATA,
        handler=_on_metadata_event,
        reconciler=_reconcile_catalog,
        probe=probe_for_table("model_groups"),
        reconcile_seconds=60,
    ),
    # ② 渠道配置（含账号：同一张 provider_configs，账号事件另有专用 handler 做就地热更）
    SyncEntity(
        name="provider_config",
        scope="item",
        subscribers=_ALL,
        event_type=runtime_sync.EVENT_CHANNEL,
        handler=_on_channel_event,
        reconciler=_reconcile_providers,
        # 探针必须同时盖住 provider_accounts：账号窄写（改代理/凭据/switch…）不碰
        # provider_configs.updated_at，纯账号变更对单表探针不可见——丢 EVENT_ACCOUNT
        # 的实例只能等 900s 强制全量兜底（「改了代理久久不生效」的兜底盲区）。落库侧
        # （upsert/delete_provider_account）会把账号变更回灌渠道行 updated_at，双保险。
        probe=probe_for_provider_config(),
        reconcile_seconds=60,
    ),
    # ③ 冻结态（Redis 权威，只能 SCAN + TTL 比对，不套行版本模型）
    SyncEntity(
        name="cooldown",
        scope="global",
        subscribers=_ALL,
        event_type=runtime_sync.EVENT_COOLDOWN,
        handler=_on_cooldown_event,
        reconciler=_reconcile_cooldowns,
        # 注意：无探针（Redis 冻结态无行版本），且内部有「每 5 轮才扫」的节流——
        # 门控必须是 60（基础 tick），否则 300 × 内部 5 = 25 分钟才回灌一次。
        reconcile_seconds=60,
    ),
    # ④ 渠道模型行（provider_models）
    SyncEntity(
        name="model_row",
        scope="item",
        subscribers=_ALL,
        event_type=runtime_sync.EVENT_MODEL,
        handler=_on_model_event,
        reconciler=_reconcile_provider_models,
        # 无探针：该 reconciler 内部有「每 5 轮才真正查库」的节流（_PROVIDER_MODELS_RECONCILE_EVERY）。
        # 门控与内部节流是两套东西，叠在一起会把 5 分钟变成 25 分钟，故门控取基础 tick 60。
        reconcile_seconds=60,
    ),
    # ⑤ API Key（鉴权热路径；错判代价是 401 / 越权，兜底最积极）
    SyncEntity(
        name="api_key",
        scope="global",
        subscribers=_ALL,
        event_type=runtime_sync.EVENT_APIKEY,
        handler=_on_apikey_event,
        reconciler=_reconcile_api_keys,
        probe=probe_for_table("api_keys"),
        reconcile_seconds=60,
    ),
    # ⑥ 主配置（app_config['main']，含代理池）
    SyncEntity(
        name="main_config",
        scope="global",
        subscribers=_ALL,
        event_type=runtime_sync.EVENT_MAIN_CONFIG,
        handler=_on_main_config_event,
        reconciler=_reconcile_main_config,
        probe=probe_for_config_key("main"),
        reconcile_seconds=180,
    ),
    # ⑦ Header 模板（请求头拼装）
    SyncEntity(
        name="header_template",
        scope="global",
        subscribers=_ALL,
        event_type=runtime_sync.EVENT_HEADER_TEMPLATES,
        handler=_on_header_templates_event,
        reconciler=_reconcile_header_templates,
        probe=probe_for_config_key("header_templates"),
        reconcile_seconds=180,
    ),
    # ⑧ 模型规则模版（渠道 model_id 改写引用）
    SyncEntity(
        name="model_rule_template",
        scope="global",
        subscribers=_ALL,
        event_type=runtime_sync.EVENT_MODEL_RULE_TEMPLATES,
        handler=_on_model_rule_templates_event,
        reconciler=_reconcile_model_rule_templates,
        probe=probe_for_config_key("model_rule_templates"),
        reconcile_seconds=180,
    ),
    # ⑨ 限流/冻结策略（选路热路径读进程内缓存）
    SyncEntity(
        name="limit_policy",
        scope="item",
        subscribers=_ALL,
        event_type=runtime_sync.EVENT_LIMIT_POLICY,
        handler=_on_limit_policy_event,
        reconciler=_reconcile_limit_policies,
        # 无探针：内部「每 5 轮」节流（_LIMIT_POLICY_RECONCILE_EVERY），门控取基础 tick 60。
        reconcile_seconds=60,
    ),
    # ⑩ 市场/节点域：只有 main 需要（网关/定时面对这四份快照零引用）
    SyncEntity(
        name="channel_catalog",
        scope="global",
        subscribers=_MAIN_ONLY,
        event_type=runtime_sync.EVENT_CHANNEL_CATALOG,
        handler=_on_channel_catalog_event,
        reconciler=_reconcile_channel_catalog,
        probe=probe_for_config_key("channel_catalog_snapshot"),
        reconcile_seconds=600,
    ),
    SyncEntity(
        name="node_release",
        scope="global",
        subscribers=_MAIN_ONLY,
        event_type=runtime_sync.EVENT_NODE_RELEASE,
        handler=_on_node_release_event,
        reconciler=_reconcile_node_release,
        probe=probe_for_config_key("node_release_snapshot"),
        reconcile_seconds=600,
    ),
    SyncEntity(
        name="mobile_release",
        scope="global",
        subscribers=_MAIN_ONLY,
        event_type=runtime_sync.EVENT_MOBILE_RELEASE,
        handler=_on_mobile_release_event,
        reconciler=_reconcile_mobile_release,
        probe=probe_for_config_key("mobile_release_snapshot"),
        reconcile_seconds=600,
    ),
    SyncEntity(
        name="device_control_release",
        scope="global",
        subscribers=_MAIN_ONLY,
        event_type=runtime_sync.EVENT_DEVICE_CONTROL_RELEASE,
        handler=_on_device_control_release_event,
        reconciler=_reconcile_device_control_release,
        probe=probe_for_config_key("device_control_release_snapshot"),
        reconcile_seconds=600,
    ),
    # ⑪ 词表（极低频，已是「比 updated_at」的形态）
    SyncEntity(
        name="tokenizer_vocab",
        scope="global",
        subscribers=_ALL,
        event_type=runtime_sync.EVENT_TOKENIZER_VOCAB,
        handler=_on_tokenizer_vocab_event,
        reconciler=_reconcile_tokenizer_vocabs,
        probe=probe_for_table("tokenizer_vocabs"),
        reconcile_seconds=600,
    ),
    # —— 仅事件、无独立对账的实体（变更被上面的实体对账覆盖）——
    SyncEntity(
        name="account",
        scope="item",
        subscribers=_ALL,
        event_type=runtime_sync.EVENT_ACCOUNT,
        handler=_on_account_event,
        reconcile_seconds=60,
    ),
    # 模型组与元数据同源（model_groups），由 model_catalog 对账覆盖。
    SyncEntity(
        name="model_group",
        scope="global",
        subscribers=_ALL,
        event_type=runtime_sync.EVENT_GROUP,
        handler=_on_group_event,
        reconcile_seconds=60,
    ),
)


def sync_entities_for_role(role: str) -> tuple[SyncEntity, ...]:
    """该角色订阅的同步实体（供 /admin 观测与测试断言）。"""
    return entities_for_role(SYNC_ENTITIES, role)
