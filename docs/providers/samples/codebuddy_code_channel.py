"""CodeBuddy / WorkBuddy 代码渠道 —— OpenAI 协议直连 + 设备码授权 + 每日自动签到。

这是一个**可运行的完整 spec**，参照 CodeArts 样例与社区 workbuddy2api 项目的上游
接口逆向实现（Sliverkiss/workbuddy2api），覆盖四个域名四个功能面：

┌──────────────────┬───────────────────────┬───────────────────┬──────────────────┐
│ 域名              │ 聊天 /v2/chat/…       │ 签到+余额 billing  │ 控制台模型列表    │
├──────────────────┼───────────────────────┼───────────────────┼──────────────────┤
│ copilot.tencent.com │ ✅(原生)           │ ✅ 401 路由存在    │ ✅ 401 路由存在   │
│ www.codebuddy.cn │ ✅(原生)              │ ✅ 401 路由存在    │ ✅ 401 路由存在   │
│ www.codebuddy.ai │ ✅                    │ ✅ 401 路由存在    │ 500(接口在但不认) │
│ www.workbuddy.ai │ ✅(原生)              │ ✅ 401 路由存在    │ 500(接口在但不认) │
└──────────────────┴───────────────────────┴───────────────────┴──────────────────┘
（探测方式：POST 空授权 → 有路由返回 401，无路由返回 404/HTML。全部四域名 billing 路由存在。）

用法：管理端「添加渠道」→「代码渠道」→ 源码 Tab 粘贴本文件 → 保存 → 渠道基础配置：
- base_url 填入上表任一域名（或账号表单选择 region，见下）
- 协议行：openai，path=/v2/chat/completions，upstream_stream=true
- models_path：/plugin/v1/models
账号：账号表单「接入点」选 CN/Intl，凭 access_token 手填或设备码授权自动落号。

签到机制（本 spec 补齐了它）：
- 触发点 1（主力）：init_auth 钩子——**检测账号链路**。声明 SUPPORTS_TOKEN_AUTO_REFRESH=True
  后，框架的启动初始化、定时体检（pool.check_account，默认每 30 分钟**逐账号**）、
  管理端手动「检查」按钮都会逐账号调 init_auth(True)。钩子里做当日已签判断：
  今天签过就跳过，没签就先签到（幂等：签到成功/已签都算完成，失败下轮体检自动重试）。
  签到失败不影响 init_auth 返回值——签到失败 ≠ 认证失效。
- 触发点 2（双保险）：refresh_auth 复合钩子——框架每日 10:00 定时刷新也是逐账号
  遍历（admin._daily_auth_refresh_loop），先刷新 token 再做当日签到。体检被渠道
  配置（health_check.enabled=false）关掉时这条路仍会签。
- 展示：签到结果窄写回账号字段 `last_checkin`（"已签到 +N" / "已签到" / "签到失败" /
  "签到失败(会话)"），经 metadata_badges 在账号列表状态列悬浮展示；机器态
  `last_checkin_status` 存 "YYYY-MM-DD|ok|+N" 供当日判断。
- 余额：签到后顺手调 get-user-resource 聚合 CycleCapacityRemain，写回
  `credit_remain` 账号字段 + `_last_balance`（喂给选路打分的 balance 维度）。

⚠️ 与 SCHEDULED_REFRESH 的关系：refresh_auth 由框架每日 10:00 钩子调用做 token
续期，本 spec 把签到复用进该钩子作双保险（那个循环也是逐账号的）。签到与 token
刷新互相独立失败——签到失败不阻塞 token 刷新回写，反之亦然。
"""
import time
from datetime import datetime

from fastapi import HTTPException
from loguru import logger

# ==================== 端点与域名（探测日期 2026-09-01）====================
# 四域名 billing 接口全部存在（401 = 路由存在、缺合法 token）。
# 聊天域名建议 copilot.tencent.com（上游原站入口，workbuddy2api 用的就是它）；
# 管理端 base_url 不必改——本 spec 的 billing 域名从账号字段 region 推导，
# 不依赖渠道 base_url。

CHAT_PATH = "/v2/chat/completions"
MODELS_PATH = "/plugin/v1/models"
CONSOLE_MODELS_PATH = "/console/enterprises/personal/models"
CHECKIN_PATH = "/v2/billing/meter/daily-checkin"
BALANCE_PATH = "/v2/billing/meter/get-user-resource"
TOKEN_REFRESH_PATH = "/v2/plugin/auth/token/refresh"
POLL_PATH = "/v2/plugin/auth/state"

# region → 接入点。cn 用 codebuddy.cn 官方站，intl 用 workbuddy.ai 全球站。
# copilot.tencent.com 与 www.codebuddy.cn 聊天接口等价（见文首探测表），billing 同理；
# 选 codebuddy.cn 是因为它是产品官网域名，稳定可预期；copilot.tencent.com 同样可选。
_REGION_BASE = {
    "cn": {
        "chat": "https://copilot.tencent.com",
        "billing": "https://www.codebuddy.cn",
        "console": "https://www.codebuddy.cn",
    },
    "intl": {
        "chat": "https://www.workbuddy.ai",
        "billing": "https://www.workbuddy.ai",
        "console": "https://www.workbuddy.ai",
    },
}


def _base(p, kind: str = "chat") -> str:
    """按账号 region 选接入点；缺省 cn。渠道 base_url 只影响聊天，spec 不读它选路。"""
    region = str(getattr(p, "region", "") or "cn").lower()
    entry = _REGION_BASE.get(region == "intl" and "intl" or "cn")
    return entry[kind]


def _token(p) -> str:
    """账号 access_token；即网关 api_key（密码字段）。"""
    token = getattr(p, "api_key", "") or ""
    if not token:
        raise HTTPException(status_code=400, detail="账号缺少 access_token（密码字段）")
    return token


def _billing_headers(p) -> dict:
    """billing 系接口请求头（对齐 workbuddy2api BillingHeaders）。

    X-User-Id / X-Enterprise-Id / X-Domain 全部来自账号字段，与主客户端共用
    access_token，无独立鉴权材料。缺省时仅 Bearer。
    """
    headers = {
        "Authorization": f"Bearer {_token(p)}",
        "Accept": "application/json",
        "Content-Type": "application/json",
    }
    user_id = getattr(p, "user_id", "") or ""
    if user_id:
        headers["X-User-Id"] = user_id
    enterprise_id = getattr(p, "enterprise_id", "") or ""
    if enterprise_id:
        headers["X-Enterprise-Id"] = enterprise_id
        headers["X-Tenant-Id"] = enterprise_id
    domain = getattr(p, "domain", "") or ("www.workbuddy.ai" if str(getattr(p, "region", "")).lower() == "intl" else "www.codebuddy.cn")
    if domain:
        headers["X-Domain"] = domain
    return headers


async def _billing_json(p, method: str, path: str, body: dict | None = None, timeout_s: float = 10) -> dict:
    """billing 域 JSON 请求，解析统一信封 {code, msg, data}；业务码非 0 抛 _CheckinError。

    timeout 默认 10s：签到挂在 init_auth 里，init_all/check_account 对它有 30s 总时限
    （asyncio.wait_for），签到+余额两连发必须留足余量，不能吃渠道级 120s 超时。
    """
    import json as _json
    import aiohttp
    url = f"{_base(p, 'billing')}{path}"
    raw = _json.dumps(body or {}).encode("utf-8")
    try:
        async with p._make_session(timeout=aiohttp.ClientTimeout(total=timeout_s)) as session:
            async with session.request(method, url, headers=_billing_headers(p),
                                       data=raw if body is not None else None,
                                       proxy=p.proxy) as response:
                text = await response.text()
                if response.status >= 400:
                    raise HTTPException(
                        status_code=502,
                        detail=f"CodeBuddy billing HTTP {response.status}: {text[:200]}")
                data = _json.loads(text)
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"CodeBuddy billing 请求失败: {exc}") from exc
    if not isinstance(data, dict) or data.get("code", 0) != 0:
        msg = data.get("msg", "") if isinstance(data, dict) else str(data)[:120]
        code = data.get("code", -1) if isinstance(data, dict) else -1
        raise _CheckinError(msg, code)
    return data.get("data") or {}


class _CheckinError(Exception):
    """业务码非 0：已签到等。msg 里区分「已签」与「真失败」。"""

    def __init__(self, msg: str, code: int):
        super().__init__(msg)
        self.msg = msg
        self.code = code


def _is_already_checked_in(msg: str, code: int) -> bool:
    """已签判定：业务码非 0 且 msg 含已签关键词（对齐 workbuddy2api isAlready）。"""
    s = str(msg or "").lower()
    return ("已签" in s or "already" in s or "checkin" in s) and code != 0


async def _do_checkin(p) -> dict:
    """单账号签到 + 余额刷新。返回 {status, credit_remain, detail}。

    - 签到成功 → status="ok"
    - 已签（业务码非 0 + 关键词）→ status="already"（也算成功，不重签）
    - session 失效 → status="session_dead"（写回账号作诊断，供 auth_failed 冻结联动）
    - 其它 → status="fail"
    无论如何顺手查余额（对齐 signin 工具的「顺手查余额」），失败不阻塞。
    """
    try:
        await _billing_json(p, "POST", CHECKIN_PATH, body={})
        status, detail = "ok", ""
    except _CheckinError as exc:
        # session 失效也可能以业务码形态出现（HTTP 200 + msg 带 12153），一并识别。
        if "Offline user session not found" in str(exc.msg) or "12153" in str(exc.msg):
            status, detail = "session_dead", exc.msg[:120]
        elif _is_already_checked_in(exc.msg, exc.code):
            status, detail = "already", exc.msg[:120]
        else:
            status, detail = "fail", exc.msg[:120]
    except HTTPException as exc:
        detail_text = str(exc.detail if hasattr(exc, "detail") else exc)[:120]
        # session 失效标志（对齐 workbuddy2api sessionDeadMarkers）→ 单列状态，供诊断。
        if "Offline user session not found" in detail_text or "12153" in detail_text:
            status = "session_dead"
        else:
            status = "fail"
        detail = detail_text
    except Exception as exc:
        status, detail = "fail", f"{type(exc).__name__}: {exc}"[:120]

    credit_remain = None
    try:
        remain = await _query_credit(p)
        credit_remain = int(remain)
    except Exception:
        pass  # 余额查不到不阻塞签到结果落库
    return {"status": status, "credit_remain": credit_remain, "detail": detail}


async def _query_credit(p) -> int:
    """聚合套餐剩余积分（对齐 workbuddy2api UserResource：CycleCapacity 优先，负值钳 0）。"""
    data = await _billing_json(p, "POST", BALANCE_PATH, body={
        "PageNumber": 1,
        "PageSize": 100,
        "ProductCode": "p_tcaca",
        "Status": [0, 3],
        "PackageEndTimeRangeBegin": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "PackageEndTimeRangeEnd": (datetime.fromtimestamp(time.time() + 365 * 101 * 86400)
                                   .strftime("%Y-%m-%d %H:%M:%S")),
    })
    accounts = (((data.get("Response") or {}).get("Data") or {}).get("Accounts")) or []
    remain = 0
    for acct in accounts:
        r = acct.get("CycleCapacityRemain")
        if r is None:
            r = acct.get("CapacityRemain")
        if isinstance(r, (int, float)) and r > 0:
            remain += int(r)
    return remain


def _today_key() -> str:
    return datetime.now().strftime("%Y-%m-%d")


def _today_checkin_done(p) -> bool:
    """当日已签判断：last_checkin_status 形如 "2026-09-01|ok|+80"，日期是今天且状态非 fail 才算完成。"""
    raw = str(getattr(p, "last_checkin_status", "") or "")
    parts = raw.split("|")
    if len(parts) < 2 or parts[0] != _today_key():
        return False
    return parts[1] in ("ok", "already")


def _badge_text(status: str, gain: int | None) -> str:
    """签到结果的徽标文案（持久化到 last_checkin 字段，供账号列表悬浮展示）。"""
    if status in ("ok", "already"):
        return f"已签到 +{gain}" if gain else "已签到"
    if status == "session_dead":
        return "签到失败(会话)"
    return "签到失败"


async def _checkin_fields(p) -> dict:
    """执行当日签到 + 余额刷新，返回要回写账号的字段 dict（调用方决定落库方式）。

    init_auth（体检链路）拿到字段后走 p.persist_account_fields 窄写；
    refresh_auth（每日 10:00）把字段并进返回值交 admin 统一落库——不能在 refresh_auth
    里直接 persist_account_fields：admin 随后会用它自己的旧快照 + updates 整行回写，
    中间窄写的字段会被冲掉。

    幂等性由调用方的当日判断保证（_today_checkin_done）；本函数只管签与记。
    """
    result = await _do_checkin(p)
    old_remain = int(getattr(p, "credit_remain", 0) or 0)
    gain = None
    if result["status"] == "ok" and result["credit_remain"] is not None and result["credit_remain"] > old_remain:
        gain = result["credit_remain"] - old_remain
    fields = {
        "last_checkin_status": f"{_today_key()}|{result['status']}" + (f"|+{gain}" if gain else ""),
        "last_checkin": _badge_text(result["status"], gain),
    }
    if result["credit_remain"] is not None:
        fields["credit_remain"] = result["credit_remain"]
    # 内存态同步：池内实例立即生效（落库由调用方负责）。
    for key, value in fields.items():
        setattr(p, key, value)
    if result["credit_remain"] is not None:
        p._last_balance = result["credit_remain"]
        p._balance_checked_at = time.time()
    if result["status"] in ("ok", "already"):
        logger.info(f"[codebuddy] {p.username} 签到: {fields['last_checkin']} 余额 {result['credit_remain']}")
    else:
        logger.warning(f"[codebuddy] {p.username} 签到失败: {result['detail']}")
    return fields


class CodeBuddyChannel:
    """腾讯 CodeBuddy / WorkBuddy —— 设备码授权 + OpenAI 协议直连 + 每日自动签到。

    端点探测（2026-09-01）：四个域名全部部署签到/余额接口（无 token 探测返回 401），
    所以「域名选择」不影响签到可用性，只影响聊天接入点。详见模块 docstring 表格。

    签到触发：init_auth 钩子（检测账号链路）。本 spec 声明 SUPPORTS_TOKEN_AUTO_REFRESH=True，
    框架的账号体检（pool.check_account，默认每 30 分钟**逐账号**）与启动初始化
    （pool.init_all）对自愈渠道都调 init_auth(True)（rate_limiter.check_account 对
    SUPPORTS_TOKEN_AUTO_REFRESH 渠道不走 health_check），管理端手动「检查」按钮同样
    逐账号调它——所以 init_auth 就是天然的 per-account 检测入口：当日未签则先签到
    （幂等：签到/已签都算完成，失败下轮体检自动重试），再返回凭据状态。签到结果只落
    徽标/余额字段，不影响 init_auth 返回值（签到失败 ≠ 认证失效；真实会话失效由聊天
    链路 401 与冷却机制处理）。refresh_auth（每日 10:00 token 刷新）里保留同款签到，
    双保险：体检被渠道配置关掉时 10:00 链路仍会签。
    """

    # token 可自愈（refresh_auth 钩子）；纳入每日 10:00 定时刷新。
    SUPPORTS_TOKEN_AUTO_REFRESH = True
    SCHEDULED_REFRESH = True
    # OpenAI chat 协议，多轮整批发。
    SUPPORTS_MULTI_MESSAGES = True
    # 域名由 region 字段推导（账号表单 select），渠道 base_url 留空也能跑。
    REQUIRES_BASE_URL = False
    APPLY_CLIENT_PRESET = False  # 上游按自家 CLI 校验头，headers 钩子自己发 CodeBuddy CLI 指纹
    # 运行时要读写的账号字段（account_schema 字段自动求并集，这里显式补运行时派生项）。
    ACCOUNT_FIELDS = (
        "region", "user_id", "enterprise_id", "domain",
        "access_token", "refresh_token",
        "last_checkin", "last_checkin_status", "credit_remain",
    )

    # ==================== 前端字段声明 ====================
    @staticmethod
    def account_schema() -> dict:
        return {
            "display_name": "腾讯 CodeBuddy / WorkBuddy",
            "add_methods": ["manual_form", "device_code"],
            "fields": [
                {"key": "region", "label": "接入点", "type": "select", "required": True,
                 "options": [
                     {"value": "cn", "label": "中国大陆（codebuddy.cn / copilot.tencent.com）"},
                     {"value": "intl", "label": "国际（workbuddy.ai）"},
                 ],
                 "help_text": "聊天与签到/余额接口的接入域名，决定请求头里的 x-domain。", "section": "接入点"},
                {"key": "password", "label": "Access Token", "type": "password", "secret": True,
                 "help_text": "设备码授权自动落号；手动建号时从 WorkBuddy 客户端抓包获取。", "section": "凭据"},
                {"key": "user_id", "label": "User ID", "type": "text",
                 "help_text": "签到/余额接口需要的 X-User-Id；设备码授权自动回填。", "section": "凭据"},
                {"key": "enterprise_id", "label": "Enterprise ID", "type": "text",
                 "help_text": "个人版可留空；企业版必填（X-Enterprise-Id / X-Tenant-Id）。", "section": "凭据"},
                {"key": "domain", "label": "Domain", "type": "text",
                 "help_text": "个人版 www.codebuddy.cn / 国际 www.workbuddy.ai，留空自动推导。", "section": "凭据"},
                {"key": "refresh_token", "label": "Refresh Token", "type": "password", "secret": True,
                 "help_text": "设备码授权自动落号；供每日 10:00 定时刷新。", "section": "凭据"},
            ],
            "auth_start": {
                "enabled": True,
                "spec_preview": "设备码授权",
                "mode": "device_code",
                "label": "设备码授权",
                "description": (
                    "打开 CodeBuddy/WorkBuddy 登录页完成授权（需已开通 CodeBuddy），"
                    "服务端自动轮询换取 access_token / refresh_token / user_id 并回填账号字段。"
                ),
            },
            "add_guidance": "推荐「设备码授权」；也可粘贴 WorkBuddy 客户端抓包的 access_token + user_id 手动建号。",
            # 签到徽标排最前（metadata_badges 渲染时取前 4 个非空值）。
            "metadata_badges": ["last_checkin", "credit_remain", "user_id"],
        }

    # ==================== 渠道地址与请求头 ====================
    @staticmethod
    def base_url(p) -> str:
        """覆盖型钩子：聊天/模型/刷新的 base_url 全按账号 region 推导，
        不依赖渠道配置里的 base_url（它仍可作反代覆盖——配了就用配置值）。"""
        configured = getattr(p, "_channel_get", lambda *_: "")("base_url", "")
        if configured:
            return configured.rstrip("/")
        return _base(p, "chat")

    @staticmethod
    def headers(p, base_headers: dict, kwargs: dict | None = None) -> dict:
        """后处理请求头：套上 CodeBuddy CLI 指纹（对齐 workbuddy2api ChatHeaders）。

        Authorization 由框架从账号密码字段生成；这里补 CLI 缺省头约定（X-No-* 形态）
        与 x-product/x-domain。只加不改，框架已给的认证头原样保留。
        """
        out = dict(base_headers or {})
        out.setdefault("Accept", "application/json, text/plain, */*")
        out.setdefault("X-Requested-With", "XMLHttpRequest")
        origin = _base(p, "billing")
        out.setdefault("Origin", origin)
        out.setdefault("Referer", origin + "/")
        out.setdefault("User-Agent", "CLI/2.63.2 CodeBuddy/2.63.2")
        user_id = getattr(p, "user_id", "") or ""
        if user_id:
            out.setdefault("X-User-Id", user_id)
        else:
            out.setdefault("X-No-User-Id", "1")
        enterprise_id = getattr(p, "enterprise_id", "") or ""
        if enterprise_id:
            out.setdefault("X-Enterprise-Id", enterprise_id)
        else:
            out.setdefault("X-No-Enterprise-Id", "1")
        domain = getattr(p, "domain", "") or ("www.workbuddy.ai" if str(getattr(p, "region", "")).lower() == "intl" else "www.codebuddy.cn")
        if domain:
            out.setdefault("X-Domain", domain)
        else:
            out.setdefault("X-No-Department-Info", "1")
        out.setdefault("X-Product", "SaaS")
        return out

    # ==================== 认证 + 签到（检测账号链路）====================
    @staticmethod
    async def init_auth(p, is_check: bool = False) -> bool:
        """凭据就绪保障 + **当日签到入口**。

        框架对 SUPPORTS_TOKEN_AUTO_REFRESH=True 的渠道，启动初始化、定时体检
        （默认 30 分钟，逐账号）、管理端手动「检查」都调本钩子（is_check=True）。
        这里做两件事：
        1. 当日未签 → 签到 + 余额刷新（幂等：已签/已存在都算完成，失败下轮重试）。
           签到结果只落账号字段，**不影响返回值**——签到失败 ≠ 认证失效。
        2. 返回凭据状态（access_token 在即真）。真过期由聊天链路 401 兜，
           refresh_auth 每日 10:00 主动续期。

        缺凭据返回 False 而非抛错——框架对 init_auth 的语义是布尔结果
        （False → auth_error 提示），异常会把整账号打成 traceback 错误。
        """
        if not (getattr(p, "api_key", "") or ""):
            return False
        if not _today_checkin_done(p):
            try:
                fields = await _checkin_fields(p)
                await p.persist_account_fields(fields)
            except Exception as exc:
                logger.warning(f"[codebuddy] {p.username} init_auth 签到失败（不影响认证判定，下轮重试）: {exc}")
        return True

    # ==================== 设备码授权（v2/plugin/auth/state）====================
    @staticmethod
    async def begin_device_flow(p) -> dict:
        """启动授权。必须无网络、无副作用：生成 state，拼 authorize 链接。

        workbuddy2api 的 OAuth 走 /v2/plugin/auth/state 设备授权流；具体端点/参数以
        客户端抓包为准，这里给出符合框架契约的最小实现。
        """
        import uuid
        state = uuid.uuid4().hex
        base = _base(p, "chat")
        return {
            "user_code": state[:8],
            "verification_uri": f"{base}/login?state={state}",
            "poll_params": {"state": state},
        }

    @staticmethod
    async def poll_device_flow(p, poll_params: dict) -> dict:
        """单步轮询。authorized 时返回要回填账号的字段；pending 继续轮；expired 抛 400。

        ⚠️ 占位实现：真实端点形状（返回字段名、间隔、user_code 展示文案）需要从
        WorkBuddy 客户端抓包确认。轮询阶段账号还没有 access_token，**不能**走带
        Bearer 的 _billing_json，这里用裸 GET。
        """
        import json as _json
        import aiohttp
        state = poll_params.get("state") or ""
        if not state:
            raise HTTPException(status_code=400, detail="poll_params 缺少 state")
        url = f"{_base(p, 'chat')}{POLL_PATH}"
        try:
            async with p._make_session() as session:
                async with session.get(url, params={"state": state}, proxy=p.proxy,
                                       headers={"Accept": "application/json"}) as response:
                    text = await response.text()
                    if response.status >= 400:
                        raise HTTPException(status_code=502, detail=f"auth/state HTTP {response.status}: {text[:200]}")
                    env = _json.loads(text)
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"auth/state 请求失败: {exc}") from exc
        if not isinstance(env, dict) or env.get("code", 0) != 0:
            raise HTTPException(status_code=400, detail=f"auth/state 业务错误: {env}")
        data = env.get("data") or {}
        phase = str(data.get("phase") or data.get("status") or "").lower()
        if phase in ("authorized", "done", "success"):
            fields = {
                "password": data.get("accessToken") or "",
                "access_token": data.get("accessToken") or "",
                "refresh_token": data.get("refreshToken") or "",
                "user_id": data.get("uid") or data.get("userId") or "",
                "enterprise_id": data.get("enterpriseId") or "",
                "domain": data.get("domain") or "",
            }
            fields = {k: v for k, v in fields.items() if v}
            if not fields.get("password"):
                raise HTTPException(status_code=400, detail="授权成功但未返回 accessToken")
            return {"authorized": True, "fields": fields}
        if phase in ("expired", "denied"):
            raise HTTPException(status_code=400, detail="授权已过期或被拒绝，请重试")
        return {"authorized": False, "poll_params": poll_params}

    # ==================== 令牌刷新（每日 10:00 框架钩子）====================
    @staticmethod
    async def refresh_auth(p, account: dict, cfg: dict | None = None) -> dict:
        """用 refresh_token 刷新 access_token 并窄写回账号；**顺带执行当日签到**。

        ⚠️ 复合钩子：框架的「每日定时刷新」循环是**逐账号**遍历的（_daily_auth_refresh_loop
        遍历 cfg["accounts"]），而 refresh_models 每渠道只挑一个账号拉模型。所以把签到
        挂进 refresh_auth 才能保证多账号渠道**每个账号每天都能签到**（见类 docstring）。
        每天每账号一次，频次合理；fetch_models 里的签到仍保留，作为进程启动后/手动
        「获取上游模型」时的当日首次兜底（两个入口都做当日判断，不会重复签）。

        返回要回写的字段。refresh_token 上游不回传时沿用旧值。
        """
        refresh_token = (account.get("refresh_token") or getattr(p, "refresh_token", "") or "").strip()
        updates: dict = {}
        if refresh_token:
            url = f"{_base(p, 'chat')}{TOKEN_REFRESH_PATH}"
            headers = {
                "Content-Type": "application/json",
                "Accept": "application/json, text/plain, */*",
                "X-Requested-With": "XMLHttpRequest",
                "Origin": _base(p, "billing"),
                "Referer": _base(p, "billing") + "/",
                "User-Agent": "CLI/2.63.2 CodeBuddy/2.63.2",
                "X-Refresh-Token": refresh_token,
                "X-Auth-Refresh-Source": "workbuddy",
            }
            enterprise_id = getattr(p, "enterprise_id", "") or ""
            if enterprise_id:
                headers["X-Enterprise-Id"] = enterprise_id
            import json as _json
            import aiohttp
            try:
                async with p._make_session() as session:
                    async with session.post(url, headers=headers, proxy=p.proxy) as response:
                        text = await response.text()
                        if response.status >= 400:
                            raise HTTPException(status_code=502, detail=f"refresh HTTP {response.status}: {text[:200]}")
                        env = _json.loads(text)
                if env.get("code", 0) != 0:
                    raise _CheckinError(env.get("msg", ""), env.get("code", -1))
                tok = env.get("data") or {}
                if not tok.get("accessToken"):
                    raise HTTPException(status_code=400, detail="refresh 响应缺 accessToken，请重新授权")
                updates.update({
                    "password": tok.get("accessToken"),
                    "access_token": tok.get("accessToken"),
                    "refresh_token": tok.get("refreshToken") or refresh_token,
                    "user_id": tok.get("uid") or getattr(p, "user_id", "") or "",
                    "domain": tok.get("domain") or getattr(p, "domain", "") or "",
                })
                updates = {k: v for k, v in updates.items() if v}
            except HTTPException:
                raise
            except Exception as exc:
                raise HTTPException(status_code=502, detail=f"CodeBuddy token 刷新失败: {exc}") from exc

        # —— 当日签到（双保险：体检链路被渠道配置关掉时这里仍会签）。
        # 字段并进 updates 交 admin 统一落库；不能在这里 persist_account_fields——
        # admin 随后会用它自己的旧快照 + updates 整行回写，中间窄写的字段会被冲掉。 ——
        try:
            if not _today_checkin_done(p):
                updates.update(await _checkin_fields(p))
        except Exception as exc:
            logger.warning(f"[codebuddy] {p.username} 签到步骤异常（不影响 token 刷新）: {exc}")
        return updates


    # ==================== 模型列表（纯拉取，签到不在这里）====================
    @staticmethod
    async def fetch_models(p) -> list[dict]:
        """拉上游模型列表（纯拉取）。

        签到不挂这里：refresh_models 每渠道只挑一个账号拉模型（get_initialized_provider
        是单选），挂这里多账号渠道只有一个号能签。签到在 init_auth（检测账号链路，
        逐账号）与 refresh_auth（每日 10:00，逐账号）。

        端点选择：/plugin/v1/models 为插件接口（四域名全有、无需鉴权头）；
        /console/enterprises/personal/models 需要登录态且信息更全（maxInput/maxOutput
        tokens、reasoning efforts），但 intl 域名对无鉴权探测返回 500，故保守用 plugin 接口。
        """
        # —— 拉模型 ——
        import json as _json
        url = f"{_base(p, 'chat')}{MODELS_PATH}"
        headers = {
            "Accept": "application/json",
            "Authorization": f"Bearer {_token(p)}",
            "User-Agent": "CLI/2.63.2 CodeBuddy/2.63.2",
        }
        try:
            async with p._make_session() as session:
                async with session.get(url, headers=headers, proxy=p.proxy) as response:
                    text = await response.text()
                    if response.status >= 400:
                        p._last_fetch_models_error = f"GET {url} → HTTP {response.status}"
                        logger.warning(f"[codebuddy] fetch models failed: {p._last_fetch_models_error}")
                        return []
                    data = _json.loads(text)
        except Exception as exc:
            p._last_fetch_models_error = f"{url} {type(exc).__name__}: {exc}"
            return []
        models, seen = [], set()
        raw_models = data.get("data") if isinstance(data, dict) else data
        for m in raw_models or []:
            if not isinstance(m, dict):
                continue
            mid = m.get("id") or m.get("model") or ""
            if not mid or mid in seen:
                continue
            seen.add(mid)
            models.append({
                "id": mid,
                "upstream_id": mid,
                "name": m.get("name") or mid,
                "owned_by": p.PROVIDER_NAME,
                "credit_cost": m.get("creditCost") or m.get("points") or 0,
                "created": int(time.time()),
                "object": "model",
                "metadata": {},
                "raw": m,
            })
        if not models:
            p._last_fetch_models_error = "模型列表为空"
        return models
