"""代码渠道 spec 契约 + 适配器。

作者在管理端「源码」Tab 贴一个**普通类**（不继承任何框架基类），方法用 ``@staticmethod``
声明、第一个参数 ``p`` 就是渠道实例。这个类只写想改的钩子；没写的一切回落到
``CustomProvider`` 的配置驱动实现（base_url / 协议 / 超时都读渠道配置）。

``build_adapter_class(name, spec)`` 把这个 spec 类包成一个 ``CustomProvider`` 子类适配器：
适配器持有指针 ``cls.spec = <作者的类>``，每个框架方法先查 spec 有没有对应钩子，有就
``hook(self, ...)``，没有就 ``super()`` 回落。于是「贴一个 spec 类 = 造一个同级渠道」。

钩子命名用友好别名（框架里带下划线的一律去掉）。完整清单见 ``HOOK_ALIASES`` 与
``docs/providers/code-channel.md``。调用约定：钩子首参 ``p`` = 渠道实例；``@staticmethod``
与普通 ``def self`` 两种写法都能跑（收集时统一按 ``fn(provider, ...)`` 调用）。
"""
from __future__ import annotations

import inspect
from typing import Callable

from providers.base import BaseProvider
from providers.custom import CustomProvider


class CodeSpecError(Exception):
    """spec 类不合法（无可识别钩子 / 多个候选 / 误继承基类）。"""


# ---- 钩子别名 -> 说明（值仅用于报错文案）----
HOOK_ALIASES: dict[str, str] = {
    # 认证生命周期
    "init_auth": "准备/刷新认证 (p, is_check=False) -> bool",
    "check_auth": "校验登录态 (p) -> bool",
    "is_init": "凭据是否就绪 (p) -> bool",
    "health_check": "健康检查 (p) -> bool",
    # refresh_token = **纯令牌刷新**（任务注册表里的 refresh_token 任务，也是「刷新账号信息」
    # 按钮的首选实现）：只换票，返回要窄写回账号的凭据字段，绝不签到、绝不同步额度。
    # refresh_auth = 旧「复合刷新」别名，保留兼容未迁移 spec：历史上它被实现成
    # 令牌+签到+额度一次做完。分发口径：admin 刷新槽位优先调 refresh_account_token
    # （=本钩子），只有没声明 refresh_token 的 spec 才回落 refresh_account_auth 复合刷新。
    "refresh_token": "纯令牌刷新 (p, account, cfg) -> dict（只含凭据字段，不含签到/额度）",
    "refresh_auth": "刷新令牌并写回 (p, account, cfg) -> dict（旧复合刷新别名，逐步退役）",
    # 聊天
    "stream_chat": "流式聊天 async def (p, model_id, messages, **kw) yield 帧",
    "non_stream_chat": "非流式聊天 (p, model_id, messages, **kw) -> OpenAI 响应体",
    # 媒体生成（图片/视频/语音）：默认走 CustomProvider 的 OpenAI 标准格式
    # （POST /v1/images/generations 等），但不少上游媒体生成是非标的（如 duck.ai
    # 图片走 chat SSE + GenerateImage 工具）。spec 声明这些钩子即可接管，否则回落默认。
    "generate_image": "图片生成 async def (p, model_id, prompt, **kw) -> OpenAI images 响应体 {created,data:[{b64_json|url}]}",
    "generate_video": "视频生成 async def (p, model_id, prompt, **kw) -> OpenAI 视频响应体",
    "generate_speech": "语音合成 async def (p, model_id, text, **kw) -> OpenAI TTS 响应体",
    # 模型列表
    "fetch_models": "拉取上游模型 (p) -> list[dict]",
    # 请求塑形
    "headers": "后处理请求头 (p, base_headers, kwargs) -> dict",
    "build_url": "覆盖聊天 URL (p, kwargs) -> str",
    "base_url": "覆盖渠道地址 (p) -> str|None；影响聊天/模型/图片/视频/语音全部路径",
    "payload": "后处理请求体 (p, endpoint, model_id, messages, stream, kwargs) -> dict；kwargs['_base_payload'] 是标准 body",
    "parse_chunk": "自定义 SSE 帧解析 (p, event_str) -> dict|None",
    # 响应 / 配额回调
    "on_response_headers": "响应头回调 (p, headers, model_id, ctx)",
    "update_quota": "从响应头更新配额 (p, headers, model_id)",
    "check_message": "请求前放行判定 (p, model_id, messages[, request_ctx]) -> bool | (bool, reason)；带 request_ctx 时可复现出站体做体量判定，拒绝带 reason（context_window_exceeded→400）",
    "record_message": "请求记账 (p, model_id, messages)",
    # 账号授权
    "account_schema": "声明前端字段/授权入口 () -> dict",
    "build_auth_start": "回调式授权启动 (name, account, redirect_uri, state, cfg, auth_context=None) -> dict",
    "handle_auth_callback": "回调式授权回调 (name, params, state_data, cfg) -> dict",
    "handle_loopback_callback": "本机回调处理 (p, params, poll_params, callback_url='') -> dict|None",
    "begin_device_flow": "设备码授权启动 (p, auth_context=None) -> dict",
    "poll_device_flow": "设备码授权轮询 (p, poll_params, auth_context=None) -> dict",
    # 账号动作（account actions）：签到 / 同步额度 / 领积分等「作用于账号但不属于聊天」的动作。
    # 与 refresh_auth（token 续期）并列，由 admin 统一调度（默认值写在 account_schema()["account_actions"]
    # 的 default 里，用户在渠道「账号动作」面板改频率/开关/账号范围）+ 手动触发。
    # 每个 action_id 一个独立动作：独立调度、独立手动按钮、独立结果字段，互不牵连。
    "perform_action": "执行账号动作 (p, action_id, account, cfg) -> dict 要窄写回账号的字段",
    # 签到条件判断：签到类动作执行前的门（逻辑在 spec，可查 Redis / 账号字段 / 上游）。
    # 返回 {"ok": bool, "reason": str}：ok=True 具备签到条件（框架继续执行 perform_action）；
    # ok=False 不具备（框架跳过本次签到，记 skipped + reason，不解冻账号）。
    # 可选钩子：不声明则框架不做条件门，直接执行（与现有 spec 完全兼容）。
    "checkin_condition": "签到条件判断 (p, action_id, account, cfg) -> {ok: bool, reason: str}",
    # 步骤认证（step auth）：spec 完全自定义步骤序列，框架只负责状态存储 + UI 渲染 + 提交分发
    "begin_step_auth": "步骤认证启动 (p, auth_context=None) -> {task_type:'steps', step:StepDescriptor, step_state:dict, expires_in?:int}",
    "submit_step_auth": "提交步骤输入 (p, step_id, values, step_state, action=None, auth_context=None) -> {status:'next'|'pending'|'authorized'|'error', ...}",
    # 凭据文件导入识别
    "parse_credential_file": "解析上传的凭据文件 (p, filename, content_bytes, cfg=None) -> {fields:{...}, extras:{...}, notes:[...]}",
    # 杂项生命周期
    "on_channel_attached": "渠道配置注入后钩子 (p)",
    "clear_conversations": "清理会话 (p, max_age_hours) -> int",
    "close": "收尾 (p)",
}

# 复制到适配器类的类级开关（作者在 spec 上写 SUPPORTS_XXX = True 即生效）。
CLASS_FLAGS = (
    "SUPPORTS_TOKEN_AUTO_REFRESH",
    "SUPPORTS_MULTI_MESSAGES",
    "NEEDS_STREAM_TOOL_FALLBACK",
    "SCHEDULED_REFRESH",
    # SSE 请求是否用 chunked 编码发 body（默认 True，对齐历史行为）。个别上游
    # （Intern InkStone /api/orbit/v1/chat）无法解析 chunked 的 JSON body，回
    # 400 "field xxx is not set"；spec 写 SSE_CHUNKED = False 关掉。
    "SSE_CHUNKED",
    # tools-as-prompt：上游不认 OpenAI function calling，或上游有自己的服务端工具集。
    # spec 写 TOOLS_AS_PROMPT = True 即可让框架统一：payload 不带 tools（用
    # p.tools_for_payload(kwargs.get("tools")) 取值）、工具说明进 system、历史轮
    # tool_calls/tool 结果自动文本化。不声明则按原生 tools 直传上游。
    # 不发 tools 是硬要求：上游收到该字段就查自家工具表，本地工具在它那边不存在，
    # 会直接回「工具名称不存在: xxx」，提示词措辞拦不住。
    "TOOLS_AS_PROMPT",
    # 围栏解析在渠道内做（含「调用名是否存在于入参 tools」的校验：方法存在 -> 按
    # tool_calls 返回；方法不存在 -> 围栏文本原封不动当正文透传）。声明 True 后框架
    # 流式出口与非流式聚合出口不再对 content 二次解析围栏，避免把渠道已判不存在的
    # 方法又解析成 tool_calls、推翻渠道校验。
    "TOOL_PARSE_IN_CHANNEL",
    # 文本形态：xml / json / hermes，决定提示词与历史轮渲染（两侧必须同形态）。
    "TOOLS_PROMPT_FORMAT",
    # 渠道地址是否必填。默认 True：管理端建/改渠道时 base_url 空就 400，因为「渠道地址」
    # 是前端让用户填的字段，spec 不该把上游域名写死（写死等于骗用户：填了不生效）。
    # 完全不打外网的 spec（如 Echo 样例、纯本地 mock）写 REQUIRES_BASE_URL = False 豁免。
    "REQUIRES_BASE_URL",
    # 账号级字段名清单：这些 key 从账号配置取值、挂成实例属性，spec 钩子直接 p.xxx 读。
    # 与 account_schema() 声明的字段自动求并集，所以只需在这里补 schema 里没有的运行时
    # 派生字段（如 access_token_expires_at_ms）。详见 _account_field_names。
    "ACCOUNT_FIELDS",
    # 是否套 client_preset 伪装头。默认 True（沿用 CustomProvider 行为）。
    # 上游按自己的 CLI 校验请求头、不能带 opencode/claude-code 那套伪装头的渠道写 False：
    # 框架只发认证头，spec 再用 headers 钩子补自己的。注意 client_preset="none" 不等于
    # 不套——_effective_client_preset 会按协议兜到默认 preset，只有这个开关能真正关掉。
    "APPLY_CLIENT_PRESET",
    # 渠道定时任务（原站点服务 register_task 的移植）：spec 声明 SCHEDULED_TASKS = [
    #   {"id": "keepalive", "frequency_unit": "minutes", "frequency_value": 10},
    #   {"id": "sync", "frequency_unit": "daily", "daily_time": "10:30", "enabled": False},
    # ]，每个 id 对应 spec 里一个 @staticmethod def keepalive(p)。
    # 由 admin 的账号动作调度循环（_account_action_loop）统一驱动——同一调度引擎、
    # 同一调度词汇（_account_action_due 的 daily/minutes/hours），零新调度器。
    # 不声明则无渠道任务。声明了任务但没写对应方法的 spec 在加载时即报错（防静默不跑）。
    "SCHEDULED_TASKS",
)


def collect_hooks(spec: type) -> dict[str, Callable]:
    """扫 spec 类（含 MRO）收集所有可识别钩子 -> 裸函数。子类覆盖父类同名钩子。"""
    hooks: dict[str, Callable] = {}
    for klass in reversed(spec.__mro__):
        if klass is object:
            continue
        for alias in HOOK_ALIASES:
            fn = _resolve_hook(klass, alias)
            if fn is not None:
                hooks[alias] = fn
    return hooks


def _unknown_public_methods(spec: type) -> list[str]:
    """spec 里既不是合法钩子、又不是私有/下划线的公开可调用名——大概率是拼错的钩子。"""
    out: list[str] = []
    for name, raw in vars(spec).items():
        if name.startswith("_") or name in HOOK_ALIASES or name in CLASS_FLAGS:
            continue
        target = raw.__func__ if isinstance(raw, (staticmethod, classmethod)) else raw
        if callable(target):
            out.append(name)
    return out


def validate_scheduled_tasks(name: str, spec: type) -> list[dict]:
    """校验 spec 声明的渠道定时任务（SCHEDULED_TASKS），返回规范化后的任务表。

    - 每项必须有字符串 ``id``（对应 spec 里同名 ``@staticmethod def id(p)``）与合法调度
      词汇（``frequency_unit``: daily 需要 ``daily_time`` "HH:MM"；minutes/hours 需要
      正整数 ``frequency_value``——与 admin ``_account_action_due`` 的取值口径一致）。
    - id 与合法钩子/类旗标/下划线冲突时报错（防止任务方法名遮蔽钩子）。
    - ``enabled`` 缺省 True。声明了但方法不存在 → 报错（防静默不跑）。
    """
    raw = getattr(spec, "SCHEDULED_TASKS", None)
    if raw is None:
        return []
    if not isinstance(raw, (list, tuple)):
        raise CodeSpecError(
            f"代码渠道 {name!r} 的 SCHEDULED_TASKS 必须是任务对象列表，得到 {type(raw).__name__}"
        )
    out: list[dict] = []
    seen: set[str] = set()
    for i, task in enumerate(raw):
        if not isinstance(task, dict):
            raise CodeSpecError(f"代码渠道 {name!r} 的 SCHEDULED_TASKS[{i}] 必须是对象")
        task_id = str(task.get("id") or "").strip()
        if not task_id or not task_id.replace("_", "").isalnum():
            raise CodeSpecError(
                f"代码渠道 {name!r} 的 SCHEDULED_TASKS[{i}].id 非法：{task_id!r}（应为方法名字面量）"
            )
        if task_id in seen:
            raise CodeSpecError(f"代码渠道 {name!r} 的 SCHEDULED_TASKS 里 id 重复：{task_id!r}")
        seen.add(task_id)
        if task_id in HOOK_ALIASES or task_id in CLASS_FLAGS or task_id.startswith("_"):
            raise CodeSpecError(
                f"代码渠道 {name!r} 的任务 id {task_id!r} 与框架钩子/旗标冲突，请换名"
            )
        fn = _resolve_hook(spec, task_id)
        if fn is None:
            raise CodeSpecError(
                f"代码渠道 {name!r} 声明了定时任务 {task_id!r} 但 spec 里没有同名方法"
                f"（应写 @staticmethod def {task_id}(p)）"
            )
        unit = str(task.get("frequency_unit") or "daily").lower()
        if unit == "daily":
            hhmm = str(task.get("daily_time") or "10:00")
            try:
                hh, mm = hhmm.split(":", 1)
                if not (0 <= int(hh) < 24 and 0 <= int(mm) < 60):
                    raise ValueError
            except (ValueError, AttributeError):
                raise CodeSpecError(
                    f"代码渠道 {name!r} 任务 {task_id!r} 的 daily_time 非法：{hhmm!r}（应为 \"HH:MM\"）"
                ) from None
        elif unit in ("minutes", "hours"):
            try:
                value = int(task.get("frequency_value") or 0)
            except (TypeError, ValueError):
                value = 0
            if value <= 0:
                raise CodeSpecError(
                    f"代码渠道 {name!r} 任务 {task_id!r} 的 frequency_value 必须是正整数"
                    f"（unit={unit}）"
                )
        else:
            raise CodeSpecError(
                f"代码渠道 {name!r} 任务 {task_id!r} 的 frequency_unit 非法：{unit!r}"
                f"（daily / minutes / hours）"
            )
        normalized = {"id": task_id, "frequency_unit": unit}
        if unit == "daily":
            normalized["daily_time"] = str(task.get("daily_time") or "10:00")
        else:
            normalized["frequency_value"] = int(task.get("frequency_value") or 1)
        if "enabled" in task:
            normalized["enabled"] = bool(task["enabled"])
        # 双语说明透传：spec 可写 label="清理会话" 或 label={"zh": "清理会话", "en": "Cleanup"}，
        # 任务注册表（GET /providers/{name}/base 的 scheduled_tasks）直接取这份 label 展示；
        # 没声明的注册表按 id 兜底。校验层不改写内容、只做类型收口。
        label = task.get("label")
        if isinstance(label, str) and label.strip():
            normalized["label"] = label.strip()
        elif isinstance(label, dict):
            cleaned = {k: str(v).strip() for k, v in label.items()
                       if k in ("zh", "en") and isinstance(v, (str, int, float)) and str(v).strip()}
            if cleaned:
                normalized["label"] = cleaned
        out.append(normalized)
    return out


def validate_spec(name: str, spec: type) -> dict[str, Callable]:
    """校验 spec 类，返回钩子表。误继承基类 / 无可识别钩子都抛 CodeSpecError。

    例外：一个钩子都没写、但 SCHEDULED_TASKS 声明合法的 spec 放行（纯保活型渠道，
    例如只做浏览器池保温、不打上游 HTTP 的渠道）。
    """
    if issubclass(spec, BaseProvider):
        raise CodeSpecError(
            f"代码渠道 {name!r} 的类 {spec.__name__} 不应继承 BaseProvider / CustomProvider。"
            f"请写一个普通类，方法用 @staticmethod、第一个参数为渠道实例 p，"
            f"框架能力通过 p.xxx 调用。合法钩子：{', '.join(sorted(HOOK_ALIASES))}"
        )
    hooks = collect_hooks(spec)
    if not hooks:
        if getattr(spec, "SCHEDULED_TASKS", None):
            validate_scheduled_tasks(name, spec)  # 合法则放行，非法把报错抛上去
            return hooks
        unknown = _unknown_public_methods(spec)
        hint = f"（发现未识别方法：{', '.join(unknown)}，是否拼错？）" if unknown else ""
        raise CodeSpecError(
            f"代码渠道 {name!r} 的类 {spec.__name__} 未定义任何可识别钩子{hint}。"
            f"合法钩子：{', '.join(sorted(HOOK_ALIASES))}"
        )
    # 有钩子的 spec 也校验任务声明（防 id 拼错 / 方法缺失静默不跑）。
    if getattr(spec, "SCHEDULED_TASKS", None):
        validate_scheduled_tasks(name, spec)
    return hooks


def _resolve_hook(spec: type, alias: str) -> Callable | None:
    """在 spec 类里找别名钩子，返回可直接 ``fn(provider, ...)`` 调用的裸函数。

    ``@staticmethod`` / ``@classmethod`` 取 ``__func__``，普通 ``def`` 取函数本身；
    找不到返回 None。
    """
    raw = spec.__dict__.get(alias)
    if raw is None:
        return None
    if isinstance(raw, (staticmethod, classmethod)):
        return raw.__func__
    if callable(raw):
        return raw
    return None


async def _maybe_await(value):
    if inspect.isawaitable(value):
        return await value
    return value


def _accepts_extra_positional(fn: Callable, base_count: int) -> bool:
    """钩子能否多收一个位置参数（在 ``base_count`` 个必传参数之后）。

    用于 ``auth_context`` 这类**追加的可选尾参**：老 spec 写 ``begin_device_flow(p)``，
    新 spec 写 ``begin_device_flow(p, auth_context=None)``，框架按签名决定传几个参数。

    必须是**事先探测签名**而不是「先多传、撞 TypeError 再重试少传」——钩子体内部自己抛的
    ``TypeError`` 会被那种写法误当成签名不匹配而重放一次，产生重复的上游副作用
    （设备码流里就是重复申请一次授权）。签名取不到时按老签名调用（保守）。
    """
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):  # 内建/C 实现等取不到签名
        return False
    slots = 0
    for param in sig.parameters.values():
        if param.kind is inspect.Parameter.VAR_POSITIONAL:
            return True  # *args 能吃下任意多个
        if param.kind in (inspect.Parameter.POSITIONAL_ONLY,
                          inspect.Parameter.POSITIONAL_OR_KEYWORD):
            slots += 1
    return slots > base_count


async def _call_with_optional_context(fn: Callable, args: tuple, auth_context):
    """调钩子；签名容得下就把 ``auth_context`` 作为尾参传入，否则按老签名调。"""
    if auth_context is not None and _accepts_extra_positional(fn, len(args)):
        return await _maybe_await(fn(*args, auth_context))
    return await _maybe_await(fn(*args))


def _spec_plain_callable(spec: type, alias: str) -> Callable | None:
    """解析「无渠道实例」的类级钩子（account_schema / build_auth_start / handle_auth_callback）。

    返回一个可直接调用的 callable：``@staticmethod`` / 普通 ``def`` 原样返回；
    ``@classmethod`` 包一层把 spec 作为 cls 传入。找不到返回 None。
    """
    raw = None
    for klass in spec.__mro__:
        if alias in klass.__dict__:
            raw = klass.__dict__[alias]
            break
    if raw is None:
        return None
    if isinstance(raw, classmethod):
        fn = raw.__func__

        def wrapper(*a, **k):
            return fn(spec, *a, **k)

        # ``inspect.signature`` normally sees ``*a, **k`` on the wrapper, which would make
        # every legacy class hook look context-aware. Preserve the underlying signature
        # minus ``cls`` so optional trailing auth_context stays genuinely backward compatible.
        try:
            params = list(inspect.signature(fn).parameters.values())[1:]
            wrapper.__signature__ = inspect.Signature(params)  # type: ignore[attr-defined]
        except (TypeError, ValueError):
            pass
        return wrapper
    if isinstance(raw, staticmethod):
        return raw.__func__
    if callable(raw):
        return raw
    return None


def _account_field_names(spec: type) -> tuple[str, ...]:
    """spec 要挂成实例属性的账号字段名：``account_schema()`` 声明的字段 ∪ ``ACCOUNT_FIELDS``。

    ``account_schema`` 是「前端表单显示哪些输入框」的声明，凡是声明了的字段前端都会写回
    账号行，spec 钩子理应能读到，所以自动纳入、不必重复列一遍。``ACCOUNT_FIELDS`` 补的是
    表单里没有、但运行时要读写的派生字段（如 ``access_token_expires_at_ms``）。

    ``account_schema`` 求值失败（作者写挂了）不阻断加载：字段集退化成只有 ``ACCOUNT_FIELDS``，
    钩子照常注入，作者在管理端点开授权时才会看到自己的报错。
    """
    names: list[str] = []
    fn = _spec_plain_callable(spec, "account_schema")
    if fn is not None:
        try:
            schema = fn()
        except Exception:  # noqa: BLE001 - schema 是作者代码，坏了不该拖垮整个渠道加载
            schema = None
        if isinstance(schema, dict):
            for field in schema.get("fields") or []:
                if isinstance(field, dict):
                    key = field.get("key")
                    # username/password 由 BaseProvider.__init__ 持有，别在这里二次覆盖。
                    if isinstance(key, str) and key and key not in ("username", "password"):
                        names.append(key)
    declared = getattr(spec, "ACCOUNT_FIELDS", ()) or ()
    if isinstance(declared, str):  # 作者写成 "access_token" 而非元组时的容错
        declared = (declared,)
    for key in declared:
        if isinstance(key, str) and key and key not in ("username", "password"):
            names.append(key)
    return tuple(dict.fromkeys(names))  # 去重且保序


def _make_adapter_init(account_fields: tuple[str, ...]):
    """造适配器 ``__init__``：把账号字段挂成实例属性，再跑 CustomProvider 的。

    ``CustomProvider.__init__`` 只从 kwargs 取 ``_api_key``，其余账号字段（access_token /
    refresh_token / enterprise_id / …）会丢掉，spec 钩子就读不到。这里按字段集补挂，让
    ``p.access_token`` 这类写法成立。

    同时也是 admin 热更新的前提：``_apply_account_update_in_place`` 用
    ``hasattr(provider, key)`` 决定要不要把新凭据写进运行态实例，属性不存在就整段跳过，
    刷新出来的 token 永远进不了内存对象。所以缺值也要显式挂空串占位，不能只挂有值的。
    """
    def __init__(self, username: str, password: str = "", proxy: str = None, **kwargs):
        # 先挂字段再跑父类：CustomProvider.__init__ 会为池外临时实例 attach fallback Channel，
        # 进而调用 spec.on_channel_attached；设备码 scanner / 手动刷新实例没有第二次 attach，
        # 若晚挂字段，钩子看到的 access_token/region 等会是 AttributeError。
        for key in account_fields:
            value = kwargs.get(key)
            setattr(self, key, "" if value is None else value)
        CustomProvider.__init__(self, username, password, proxy, **kwargs)

    return __init__


# ==================== 适配器方法（模块级，装进每个适配器类的 namespace）====================
# 统一用显式 ``CustomProvider.xxx(self, ...)`` 回落，而非零参 super()——这些函数在模块级定义、
# 动态塞进 type() 造的类里，没有 __class__ cell，零参 super() 会失效。适配器直接继承
# CustomProvider（中间无其它基类），显式调用等价于 super()。


async def _adapter_init_auth(self, is_check: bool = False) -> bool:
    hook = self._spec_hooks.get("init_auth")
    if hook is not None:
        return bool(await _maybe_await(hook(self, is_check)))
    return await CustomProvider.init_auth(self, is_check)


async def _adapter_check_auth(self) -> bool:
    hook = self._spec_hooks.get("check_auth")
    if hook is not None:
        return bool(await _maybe_await(hook(self)))
    return await CustomProvider.check_auth(self)


def _adapter_is_init(self) -> bool:
    hook = self._spec_hooks.get("is_init")
    if hook is not None:
        return bool(hook(self))
    return CustomProvider.is_init(self)


async def _adapter_health_check(self) -> bool:
    hook = self._spec_hooks.get("health_check")
    if hook is not None:
        return bool(await _maybe_await(hook(self)))
    return await CustomProvider.health_check(self)


async def _adapter_fetch_upstream_model_list(self) -> list:
    hook = self._spec_hooks.get("fetch_models")
    if hook is not None:
        return await _maybe_await(hook(self))
    return await CustomProvider.fetch_upstream_model_list(self)


async def _adapter_do_stream_chat(self, model_id, messages, **kwargs):
    hook = self._spec_hooks.get("stream_chat")
    if hook is not None:
        async for chunk in hook(self, model_id, messages, **kwargs):
            yield chunk
        return
    # 只写了 non_stream_chat：把非流式结果拍成单帧 yield（绝不回落配置驱动去发第二次）。
    ns_hook = self._spec_hooks.get("non_stream_chat")
    if ns_hook is not None:
        result = await _maybe_await(ns_hook(self, model_id, messages, **kwargs))
        message = (result.get("choices") or [{}])[0].get("message", {}) if isinstance(result, dict) else {}
        yield {
            "content": message.get("content", ""),
            "thinking": message.get("reasoning_content", ""),
            "tool_calls": message.get("tool_calls", []),
            "usage": result.get("usage") if isinstance(result, dict) else None,
        }
        return
    async for chunk in CustomProvider._do_stream_chat(self, model_id, messages, **kwargs):
        yield chunk


async def _adapter_do_non_stream_chat(self, model_id, messages, **kwargs):
    hook = self._spec_hooks.get("non_stream_chat")
    if hook is not None:
        return await _maybe_await(hook(self, model_id, messages, **kwargs))
    # 只写了 stream_chat：聚合流式帧成 OpenAI 响应体（绝不回落配置驱动去发第二次）。
    if "stream_chat" in self._spec_hooks:
        return await self._collect_stream_chat_result(model_id, messages, **kwargs)
    return await CustomProvider._do_non_stream_chat(self, model_id, messages, **kwargs)


# ---- 媒体生成：spec 声明即接管，否则回落 CustomProvider 的 OpenAI 标准格式 ----

async def _adapter_generate_image(self, model_id, prompt, **kwargs):
    hook = self._spec_hooks.get("generate_image")
    if hook is not None:
        return await _maybe_await(hook(self, model_id, prompt, **kwargs))
    return await CustomProvider.generate_image(self, model_id, prompt, **kwargs)


async def _adapter_generate_video(self, model_id, prompt, **kwargs):
    hook = self._spec_hooks.get("generate_video")
    if hook is not None:
        return await _maybe_await(hook(self, model_id, prompt, **kwargs))
    return await CustomProvider.generate_video(self, model_id, prompt, **kwargs)


async def _adapter_generate_speech(self, model_id, text, **kwargs):
    hook = self._spec_hooks.get("generate_speech")
    if hook is not None:
        return await _maybe_await(hook(self, model_id, text, **kwargs))
    return await CustomProvider.generate_speech(self, model_id, text, **kwargs)


# ---- 请求塑形：headers/payload 是「后处理」，build_url/parse_chunk 是「覆盖」 ----

def _adapter_headers(self, endpoint=None, apply_preset: bool = True, kwargs: dict | None = None) -> dict:
    # CustomProvider._headers 的签名是 (endpoint, apply_preset, kwargs)；先按框架算好，
    # 再交作者后处理。作者钩子签名 headers(p, base_headers, kwargs)。
    # APPLY_CLIENT_PRESET=False 的 spec 强制关掉伪装头：只留认证头，其余交 headers 钩子补。
    # 必须在这里关——client_preset="none" 会被 _effective_client_preset 兜到协议默认 preset，
    # 配置层关不掉。
    if getattr(self, "APPLY_CLIENT_PRESET", True) is False:
        apply_preset = False
    base = CustomProvider._headers(self, endpoint, apply_preset, kwargs)
    hook = self._spec_hooks.get("headers")
    if hook is not None:
        out = hook(self, base, kwargs or {})
        if out:
            return out
    return base


def _adapter_base_url(self):
    """覆盖型 property：作者 base_url(p) 返回非空字符串即生效，否则回落渠道配置。

    比 build_url 更靠底层——_url / _chat_url / _image_url / _video_url / _speech_url 和
    模型列表都读 self.base_url，所以一个钩子覆盖全部出站路径（Copilot 的
    endpoints.api 动态 base 就是这个形态）。
    """
    hook = self._spec_hooks.get("base_url")
    if hook is not None:
        out = hook(self)
        if out:
            return out
    return CustomProvider.base_url.fget(self)


def _adapter_chat_url(self, kwargs: dict | None = None) -> str:
    hook = self._spec_hooks.get("build_url")
    if hook is not None:
        out = hook(self, kwargs or {})
        if out:
            return out
    return CustomProvider._chat_url(self, kwargs)


def _adapter_build_protocol_payload(self, endpoint, model_id, messages, stream, **kwargs) -> dict:
    base = CustomProvider._build_protocol_payload(self, endpoint, model_id, messages, stream, **kwargs)
    hook = self._spec_hooks.get("payload")
    if hook is not None:
        # 作者通常只想在标准 body 上改一个字段。把框架结果以内部键透传给钩子，
        # 不改变对外签名；钩子返回 falsy 仍保留标准 body。
        hook_kwargs = {**kwargs, "_base_payload": base}
        out = hook(self, endpoint, model_id, messages, stream, hook_kwargs)
        if out:
            return out
    return base


def _adapter_parse_sse_data(self, event_str):
    """覆盖型：作者 parse_chunk(p, event_str) 返回 dict|None。

    dict -> (content, thinking, tool_calls) 元组（对齐 BaseProvider.parse_sse_data 契约）；
    None / 未声明 -> 回落标准协议解析。
    """
    hook = self._spec_hooks.get("parse_chunk")
    if hook is not None:
        out = hook(self, event_str)
        if out:
            return (
                out.get("content", "") or "",
                out.get("thinking", "") or "",
                out.get("tool_calls", []) or [],
            )
        if out is not None:  # 显式返回 falsy dict / 空 -> 视为「本帧无内容」
            return "", "", []
    return CustomProvider.parse_sse_data(event_str)


# ---- 响应 / 配额回调 ----

async def _adapter_on_response_headers(self, headers, model_id=None, context=None) -> None:
    hook = self._spec_hooks.get("on_response_headers")
    if hook is not None:
        await _maybe_await(hook(self, headers, model_id, context))
        return
    await CustomProvider.on_response_headers(self, headers, model_id, context)


async def _adapter_update_quota_from_headers(self, headers, model_id=None) -> None:
    hook = self._spec_hooks.get("update_quota")
    if hook is not None:
        await _maybe_await(hook(self, headers, model_id))
        return
    await CustomProvider.update_quota_from_headers(self, headers, model_id)


async def _adapter_check_message_with_reason(self, model_id, messages=None) -> tuple[bool, str]:
    """check_message 的「带原因」版本：钩子可返回 bool 或 ``(bool, reason)``。

    钩子签名容得下第 4 个尾参（``request_ctx``）时才多传——选路前由编排层塞进任务级
    ContextVar 的出站上下文（messages/tools/tool_choice），足够 spec 复现「自己实际发给
    供应商的请求体」做体量/形态判定（例：IMA 按 build_question 字节数卡 120KB 上游硬闸）。
    拿不到（admin 只读预检、单测）或老 spec 三参签名 → 按老签名调。绝不「先多传撞
    TypeError 再重放」——钩子体内的 TypeError 会被误判成签名不符而重跑一次副作用
    （复用 _call_with_optional_context 的事先探测签名先例，base_count=3：4 参钩子
    slots=4>3 才多传，3 参钩子 slots=3>3 为假）。
    """
    hook = self._spec_hooks.get("check_message")
    if hook is None:
        return (bool(await CustomProvider.check_message(self, model_id, messages)), "")
    from rate_limiter import current_routing_request_ctx
    result = await _call_with_optional_context(
        hook, (self, model_id, messages), current_routing_request_ctx())
    if isinstance(result, tuple) and len(result) == 2:
        return (bool(result[0]), str(result[1] or ""))
    return (bool(result), "")


async def _adapter_check_message(self, model_id, messages=None) -> bool:
    # 恒等返回 bool：保住 `p.check_message(...) is True/False` 的身份断言（现役 spec 测试）
    # 与 limits/provider_state 的 check() 把返回值直接当 allowed 的用法。
    allowed, _reason = await _adapter_check_message_with_reason(self, model_id, messages)
    return allowed


async def _adapter_record_message(self, model_id, messages=None) -> None:
    hook = self._spec_hooks.get("record_message")
    if hook is not None:
        await _maybe_await(hook(self, model_id, messages))
        return
    await CustomProvider.record_message(self, model_id, messages)


# ---- 账号授权：设备码（实例方法）+ 本机回调 + 刷新 ----

async def _adapter_begin_device_flow(self, auth_context: dict | None = None) -> dict:
    hook = self._spec_hooks["begin_device_flow"]  # 仅在声明时注入
    return await _call_with_optional_context(hook, (self,), auth_context)


async def _adapter_poll_device_flow(self, poll_params: dict, auth_context: dict | None = None) -> dict:
    hook = self._spec_hooks.get("poll_device_flow")
    if hook is not None:
        return await _call_with_optional_context(hook, (self, poll_params), auth_context)
    return {"status": "pending"}


async def _adapter_handle_loopback_callback(self, params: dict, poll_params: dict, callback_url: str = ""):
    """本机回调（上游只认 127.0.0.1:{port} 那类桌面客户端模型）。未认领返回 None。

    ``params`` 是解析好的 query 参数；``callback_url`` 是整条回调地址——手工补投
    （跨机场景用户把地址栏 URL 粘回来）时按签名可选接收，spec 需要片段（#fragment）
    或非常规参数时自己解析。真实浏览器回调没有整条 URL（只有 query），传空串。
    """
    hook = self._spec_hooks.get("handle_loopback_callback")
    if hook is None:
        return None
    if callback_url and _accepts_extra_positional(hook, 3):
        return await _maybe_await(hook(self, params, poll_params, callback_url))
    return await _maybe_await(hook(self, params, poll_params))


async def _adapter_refresh_account_auth(self, account: dict, cfg: dict | None = None) -> dict:
    """复合刷新入口（旧 ``refresh_auth`` 语义）。

    拆分后 spec 有三种形态，这里都要走得通：
    - 只写 ``refresh_auth``（未迁移）：按老语义复合刷新（令牌+签到+额度一次做完）。
    - 同时写了 ``refresh_auth`` 与 ``refresh_token``：**显式声明的复合优先**——账号动作
      id ``refresh_auth``（如 zcode「刷新授权（全部）」）语义就是全刷，不能被静默降级成
      纯换票。「刷新账号信息」按钮与 refresh_token 任务另有入口
      （``refresh_account_token``），admin 优先走它，不经过这里。
    - 只写 ``refresh_token``（迁移完成）：没有复合钩子，回落纯换票，保证老调用点
      （按 ``refresh_account_auth`` 探测/分发的路径）零改动可用。
    """
    hook = self._spec_hooks.get("refresh_auth") or self._spec_hooks["refresh_token"]
    return await _maybe_await(hook(self, account, cfg))


async def _adapter_refresh_account_token(self, account: dict, cfg: dict | None = None) -> dict:
    """纯令牌刷新（``refresh_token`` 钩子）分发。仅在 spec 声明 refresh_token 时注入。

    与 ``refresh_account_auth`` 的关系：refresh_token 是**拆分后的独立任务**（只换票，
    不签到、不同步额度），refresh_auth 是旧的复合刷新别名（正在退役）。admin 的
    「刷新账号信息」按钮与 refresh_token 任务都走这里；注册表用
    ``cls.refresh_account_token is not BaseProvider.refresh_account_token`` 判存在性。
    """
    hook = self._spec_hooks["refresh_token"]  # 仅在声明时注入
    return await _maybe_await(hook(self, account, cfg))


async def _adapter_perform_account_action(self, action_id: str, account: dict,
                                           cfg: dict | None = None) -> dict:
    """执行一个账号动作（签到 / 同步额度 / 领积分…）。仅在 spec 声明时注入。

    与 ``refresh_account_auth`` 平行：admin 的调度器和手动触发都通过
    ``provider.perform_account_action(action_id, account, cfg)`` 分发；返回值窄写回
    该账号（与 refresh_auth 同语义——只写返回里出现的字段，不整份重写）。
    未声明该钩子的渠道走不了非 refresh_auth 的动作（admin 会报「该渠道未声明此动作」）。
    """
    hook = self._spec_hooks["perform_action"]  # 仅在声明时注入
    return await _maybe_await(hook(self, action_id, account, cfg))


async def _adapter_checkin_condition(self, action_id: str, account: dict,
                                      cfg: dict | None = None) -> dict:
    """签到条件门：执行签到类动作前问一句「这个账号现在具备签到条件吗」。仅在声明时注入。

    逻辑归 spec（可查 Redis、账号字段、上游活动状态），框架只按返回值决定要不要真的签到：
    ``{"ok": True}`` → 具备条件，继续跑 perform_action；
    ``{"ok": False, "reason": "今日已签到"}`` → 不具备，框架记 skipped、**不解冻账号**。

    这是可选钩子：不声明就没有门（框架直接执行，老 spec 行为不变）。
    """
    hook = self._spec_hooks["checkin_condition"]  # 仅在声明时注入
    return await _maybe_await(hook(self, action_id, account, cfg))


# ---- 账号授权：步骤认证（同步多步交互）+ 凭据文件导入 ----

async def _adapter_begin_step_auth(self, auth_context: dict | None = None) -> dict:
    """步骤认证启动：返回第一步 + opaque step_state。仅在 spec 声明时注入。

    与 ``begin_device_flow`` 不同，步骤认证是**同步交互**：不轮询、不进扫描器，
    用户每提交一步服务端立刻执行该步动作并返回下一步。
    """
    hook = self._spec_hooks["begin_step_auth"]  # 仅在声明时注入
    return await _call_with_optional_context(hook, (self,), auth_context)


async def _adapter_submit_step_auth(self, step_id: str, values: dict, step_state: dict,
                                    action: str | None = None,
                                    auth_context: dict | None = None) -> dict:
    """提交一步的输入；返回 next / pending / authorized / error。仅在 spec 声明时注入。

    ``action`` 是可选的动作 id（如「重新发送验证码」），spec 按签名决定是否接收。
    """
    hook = self._spec_hooks["submit_step_auth"]  # 仅在声明时注入
    args: tuple = (self, step_id, values, step_state)
    if _accepts_extra_positional(hook, len(args)):
        args = args + (action,)
    return await _call_with_optional_context(hook, args, auth_context)


async def _adapter_parse_credential_file(self, filename: str, content_bytes: bytes,
                                         cfg: dict | None = None) -> dict:
    """解析上传的凭据文件（JSON / HAR / cookies.txt 或渠道自定义格式）。仅在声明时注入。

    返回 ``{"fields": {...}, "extras": {...}, "notes": [...]}``；框架把它并入账号表单。
    """
    hook = self._spec_hooks["parse_credential_file"]  # 仅在声明时注入
    args: tuple = (self, filename, content_bytes)
    if cfg is not None and _accepts_extra_positional(hook, len(args)):
        args = args + (cfg,)
    return await _maybe_await(hook(*args))


# ---- 杂项生命周期 ----

def _adapter_on_channel_attached(self) -> None:
    CustomProvider._on_channel_attached(self)
    hook = self._spec_hooks.get("on_channel_attached")
    if hook is not None:
        hook(self)


async def _adapter_clear_conversations(self, max_age_hours: int = 2):
    """spec 声明了 clear_conversations 才注入（presence 探测型）。

    旧会话清理循环（rate_limiter clean_message / message_delete 配置）已退役，清理改由
    spec 在 SCHEDULED_TASKS 里声明任务并自己实现。注册表靠「钩子在不在」区分
    「注册了清理任务」与「no-op」，always 常驻的空壳兜底（CustomProvider 返回 0）会把
    两者搅成一样，所以这里改成 **仅在声明时注入**：未声明的渠道不再挂该方法，
    admin 注册表探测 getattr(cls, 'clear_conversations', None) 即得真实口径。
    """
    hook = self._spec_hooks["clear_conversations"]  # 仅在声明时注入
    return await _maybe_await(hook(self, max_age_hours))


async def _adapter_close(self):
    hook = self._spec_hooks.get("close")
    if hook is not None:
        await _maybe_await(hook(self))
        return
    await CustomProvider.close(self)


# ---- 浏览器操作门（原站点服务 SiteRuntimeBase 的能力面，现常驻在渠道实例 p 上）----
#
# spec 直接驱动 CDP（开 tab / 跑 JS / 抓包），不再绕站点资源 + 回环 HTTP + token。
# 全部薄委托 ``mcp_builtin.site_server.SiteServer`` 静态方法（无状态公共操作层，与站点
# 无关）；延迟 import——providers 层不硬依赖 mcp_builtin，对齐 site_runner 的延迟风格。
# ``p.list_clients()`` 按**渠道归属者**收窄（owner 语义 = 原 site owner：站点/渠道的
# creator），不认渠道归属就无法枚举别人的浏览器。
#
# 约定：渠道自己的常驻 tab（如 duck.ai 池）由 spec 模块级状态自管（namespace 单例，
# 跨账号存活）；这里的门是一次性/指定 tab 操作，池内 tab 的归属约定在 spec 文档。

def _channel_owner_user_id(p) -> str:
    """渠道归属者 user id（Channel 原始 cfg 的 owner_user_id；无渠道时空串=管理员视图）。"""
    channel = getattr(p, "_channel", None)
    if channel is None:
        return ""
    try:
        return str(channel.get("owner_user_id", "") or "")
    except Exception:  # noqa: BLE001
        return ""


async def _adapter_site_list_clients(self) -> list[dict]:
    from mcp_builtin.site_server import SiteServer
    return await SiteServer.list_clients(_channel_owner_user_id(self))


async def _adapter_site_run_js(self, client_id: str, code: str, *, tab_id: str = ""):
    from mcp_builtin.site_server import SiteServer
    return await SiteServer.run_js(client_id, code, tab_id=tab_id)


async def _adapter_site_open_tab(self, client_id: str, url: str = "", *, active: bool = False) -> str:
    from mcp_builtin.site_server import SiteServer
    return await SiteServer.open_tab(client_id, url, active=active)


async def _adapter_site_find_tab(self, client_id: str, url_contains: str = "") -> str:
    from mcp_builtin.site_server import SiteServer
    return await SiteServer.find_tab(client_id, url_contains)


async def _adapter_site_set_default_tab(self, client_id: str, session_key: str) -> None:
    from mcp_builtin.site_server import SiteServer
    await SiteServer.set_default_tab(client_id, session_key)


async def _adapter_site_navigate(self, client_id: str, url: str, *, tab_id: str = "") -> None:
    from mcp_builtin.site_server import SiteServer
    await SiteServer.navigate(client_id, url, tab_id=tab_id)


async def _adapter_site_capture_start(self, client_id: str, url_pattern: str = "") -> str:
    from mcp_builtin.site_server import SiteServer
    return await SiteServer.capture_start(client_id, url_pattern)


async def _adapter_site_wait_capture(self, client_id: str, capture_id: str, *, timeout: float = 30) -> list[dict]:
    from mcp_builtin.site_server import SiteServer
    return await SiteServer.wait_capture(client_id, capture_id, timeout=timeout)


async def _adapter_site_capture_stop(self, client_id: str, capture_id: str) -> None:
    from mcp_builtin.site_server import SiteServer
    await SiteServer.capture_stop(client_id, capture_id)


async def _adapter_site_close_tab(self, client_id: str, tab_id: str = "") -> None:
    from mcp_builtin.site_server import SiteServer
    await SiteServer.close_tab(client_id, tab_id)


# 渠道实例上的浏览器门：方法名 -> 适配器函数。挂载进 namespace，无条件常驻。
_BROWSER_DOORS = {
    "run_js": _adapter_site_run_js,
    "open_tab": _adapter_site_open_tab,
    "find_tab": _adapter_site_find_tab,
    "set_default_tab": _adapter_site_set_default_tab,
    "navigate": _adapter_site_navigate,
    "capture_start": _adapter_site_capture_start,
    "wait_capture": _adapter_site_wait_capture,
    "capture_stop": _adapter_site_capture_stop,
    "close_tab": _adapter_site_close_tab,
    "list_clients": _adapter_site_list_clients,
}


# 别名钩子 -> 适配器方法名 + 挂载点（实例方法名）。
# always=True 常驻（回落 CustomProvider）；always=False 仅在 spec 声明对应钩子时才注入
# （admin 靠 getattr/501 探测能力，无脑常驻会让探测误判）。
_INSTANCE_BINDINGS = (
    # (适配器函数, 挂到适配器类上的方法名, always)
    (_adapter_init_auth, "init_auth", True),
    (_adapter_check_auth, "check_auth", True),
    (_adapter_is_init, "is_init", True),
    (_adapter_health_check, "health_check", True),
    (_adapter_fetch_upstream_model_list, "fetch_upstream_model_list", True),
    (_adapter_do_stream_chat, "_do_stream_chat", True),
    (_adapter_do_non_stream_chat, "_do_non_stream_chat", True),
    (_adapter_headers, "_headers", True),
    (_adapter_chat_url, "_chat_url", True),
    (_adapter_build_protocol_payload, "_build_protocol_payload", True),
    (_adapter_parse_sse_data, "parse_sse_data", True),
    (_adapter_on_response_headers, "on_response_headers", True),
    (_adapter_update_quota_from_headers, "update_quota_from_headers", True),
    (_adapter_check_message, "check_message", True),
    (_adapter_check_message_with_reason, "check_message_with_reason", True),
    (_adapter_record_message, "record_message", True),
    (_adapter_on_channel_attached, "_on_channel_attached", True),
    (_adapter_close, "close", True),
    # 能力探测型：仅在声明时注入
    (_adapter_begin_device_flow, "begin_device_flow", False),
    (_adapter_poll_device_flow, "poll_device_flow", False),
    (_adapter_handle_loopback_callback, "handle_loopback_callback", False),
    (_adapter_refresh_account_auth, "refresh_account_auth", False),
    # 纯令牌刷新（refresh_token 钩子）的专用实例方法：任务注册表与 admin「刷新账号
    # 信息」按钮按 ``cls.refresh_account_token is not BaseProvider.refresh_account_token``
    # 判「该渠道有没有独立 token 刷新任务」，优先走它、没有才回落复合 refresh_auth。
    (_adapter_refresh_account_token, "refresh_account_token", False),
    # 会话清理：原 always=True 常驻（回落 CustomProvider 的 0 空壳）。旧框架清理循环
    # 退役后改 presence 探测——注册表要区分「spec 注册了清理」与「压根没清理」，
    # 常驻空壳会让两者长得一样。
    (_adapter_clear_conversations, "clear_conversations", False),
    (_adapter_perform_account_action, "perform_account_action", False),
    (_adapter_checkin_condition, "checkin_condition", False),
    (_adapter_begin_step_auth, "begin_step_auth", False),
    (_adapter_submit_step_auth, "submit_step_auth", False),
    (_adapter_parse_credential_file, "parse_credential_file", False),
    (_adapter_generate_image, "generate_image", False),
    (_adapter_generate_video, "generate_video", False),
    (_adapter_generate_speech, "generate_speech", False),
)

# always=False 的方法名 -> 触发注入的 spec 钩子别名。
_PRESENCE_TRIGGER = {
    "begin_device_flow": "begin_device_flow",
    "poll_device_flow": "poll_device_flow",
    "handle_loopback_callback": "handle_loopback_callback",
    # refresh_account_auth 由两个钩子任一触发：声明复合 refresh_auth 的未迁移 spec，
    # 与只声明纯 refresh_token 的已迁移 spec，都要能走老调用点（admin 按
    # refresh_account_auth 探测/分发）。分发次序见 _adapter_refresh_account_auth。
    "refresh_account_auth": ("refresh_auth", "refresh_token"),
    # refresh_account_token 只由 refresh_token 钩子触发注入；只声明 refresh_auth 的
    # spec（未迁移）不注入该方法 → 存在性探测自然回落复合刷新。
    "refresh_account_token": "refresh_token",
    "perform_account_action": "perform_action",
    "checkin_condition": "checkin_condition",
    "begin_step_auth": "begin_step_auth",
    "submit_step_auth": "submit_step_auth",
    "parse_credential_file": "parse_credential_file",
    "generate_image": "generate_image",
    "generate_video": "generate_video",
    "generate_speech": "generate_speech",
    "clear_conversations": "clear_conversations",
}


def build_adapter_class(name: str, spec: type) -> type:
    """把作者的 spec 类包成一个 ``CustomProvider`` 子类适配器。

    - 校验 spec（误继承基类 / 无钩子都抛 CodeSpecError）。
    - 适配器持有 ``cls.spec = <作者的类>`` 与 ``cls._spec_hooks = {别名: 裸函数}`` 指针，
      每个框架方法先查钩子、有就调、没有就回落 CustomProvider。
    - 类级开关（SUPPORTS_*/SCHEDULED_REFRESH）从 spec 复制。
    - classmethod 型账号钩子（account_schema/build_auth_start/handle_auth_callback）在
      适配器上定义为 classmethod，读 cls.spec —— 因为 admin 用 provider_class.<method>() 调用。
    - always=False 的能力探测方法仅在 spec 声明对应钩子时注入（否则不出现，admin 探测走 501 回落）。
    """
    hooks = validate_spec(name, spec)

    namespace: dict = {
        "PROVIDER_NAME": name,
        "spec": spec,
        "_spec_hooks": hooks,
        "__doc__": getattr(spec, "__doc__", None),
    }

    for fn, method_name, always in _INSTANCE_BINDINGS:
        if always:
            namespace[method_name] = fn
        else:
            trigger = _PRESENCE_TRIGGER.get(method_name, method_name)
            # 一个实例方法可由多个钩子别名触发（如 refresh_account_auth 由 refresh_auth
            # 或 refresh_token 任一触发：复合刷新与纯换票两种 spec 形态都要能分发到）。
            triggers = trigger if isinstance(trigger, (tuple, list)) else (trigger,)
            if any(t in hooks for t in triggers):
                namespace[method_name] = fn

    # base_url 是 property，不能走 _INSTANCE_BINDINGS（那里挂的是普通函数）。
    # 仅在声明时注入，未声明就继承 CustomProvider 原 property。
    if "base_url" in hooks:
        namespace["base_url"] = property(_adapter_base_url)

    # 浏览器操作门：无条件常驻（spec 随时可 p.run_js / p.open_tab / p.capture_* 驱动 CDP）。
    for door_name, door_fn in _BROWSER_DOORS.items():
        namespace[door_name] = door_fn

    # 类级开关：spec 上写了就复制到适配器类。
    for flag in CLASS_FLAGS:
        if flag in vars(spec):
            namespace[flag] = getattr(spec, flag)

    # 账号字段挂实例属性：有字段要挂才加 __init__，否则保持 CustomProvider 的（行为不变）。
    account_fields = _account_field_names(spec)
    if account_fields:
        namespace["ACCOUNT_FIELDS"] = account_fields
        namespace["__init__"] = _make_adapter_init(account_fields)

    # classmethod 型账号钩子：仅在 spec 声明时注入（admin 探测 account_schema/回调授权）。
    if "account_schema" in hooks:
        namespace["account_schema"] = classmethod(_make_account_schema(spec))
    if "build_auth_start" in hooks:
        namespace["build_account_auth_start"] = classmethod(_make_build_auth_start(spec))
    if "handle_auth_callback" in hooks:
        namespace["handle_account_auth_callback"] = classmethod(_make_handle_auth_callback(spec))

    adapter = type(f"CodeChannel_{name}", (CustomProvider,), namespace)
    return adapter


def _make_account_schema(spec: type):
    fn = _spec_plain_callable(spec, "account_schema")

    def account_schema(cls) -> dict:
        schema = fn() if fn is not None else {}
        if not isinstance(schema, dict):
            schema = {}
        schema.setdefault("provider_name", cls.PROVIDER_NAME)
        return schema

    return account_schema


def _make_build_auth_start(spec: type):
    fn = _spec_plain_callable(spec, "build_auth_start")

    async def build_account_auth_start(cls, provider_name, account, redirect_uri, state, cfg=None, auth_context=None) -> dict:
        return await _call_with_optional_context(
            fn, (provider_name, account, redirect_uri, state, cfg), auth_context)

    return build_account_auth_start


def _make_handle_auth_callback(spec: type):
    fn = _spec_plain_callable(spec, "handle_auth_callback")

    async def handle_account_auth_callback(cls, provider_name, params, state_data, cfg=None) -> dict:
        return await _maybe_await(fn(provider_name, params, state_data, cfg))

    return handle_account_auth_callback


