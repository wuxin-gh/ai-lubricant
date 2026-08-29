# !!! 冻结的兜底副本，请勿直接编辑 !!!
#
# 这是 eaichat 代码渠道「启用 Web-Signature 签名链路 / 切 wenc/v3 路由」之前的版本——
# 即纯老路由、无签名链路代码的形态。
#
# 现网主版本（eaichat_code_channel.py）已合并两套路由，靠顶部常量
# EAICHAT_USE_LEGACY_CHAT 在老 v3（不签名、不受 wenc 长度限制、长历史不 413）与
# 新 wenc/v3（带签名）之间切。需要老路由行为时，改那个常量为 True 即可，**通常不需要
# 本兜底副本**。
#
# 本副本保留为终极兜底：万一主版本的开关机制本身在框架里出问题（_build_chat_headers
# 的 with_signature 分支、握手 if 分支等在 p._make_session 形态下行为异常），把本文件
# 内容整份贴回代码渠道「源码」Tab，即退回纯老路由、零签名代码——最简形态，最不容易出错。
#
# 注意：本文件 NOT 被 providers/code_docs.py 加载（它只读 _SAMPLES 里写死的
# eaichat_code_channel.py），所以不会出现在前端样例清单里，也不进 test_code_docs。
# 想用本兜底版时，直接复制本文件全文到代码渠道编辑器即可。

"""EaiChat（天翼云 EAI Chat）代码渠道样例 —— 一个 spec 类 = 一个完整渠道。

用法：管理端「添加渠道」→ 选「代码渠道」→「源码」Tab 全选替换成本文件内容 → 保存即注册；
再加账号实例（用户名 = 天翼云账号，密码 = 天翼云密码）。ticket / token / ssid 自动落 Redis
（key 前缀 `model-api:{渠道id}:{username}`），失效自愈，不需要重启。

这是 **spec 类**写法（v2）：一个普通类（不继承任何基类），方法用 `@staticmethod`、
第一个参数 `p` 就是渠道实例。只写想改的钩子；没写的回落 CustomProvider 配置驱动实现。
框架能力（发请求 / 解析 SSE / 建响应体 / 限流 / 冻结 / 代理出口）通过 `p.xxx` 调用。

> 原内置 `EaiChatProvider`（providers/eaichat.py）已下架，本文件就是它的代码渠道替代实现。
> 与旧内置类相比只删不加：
- 删掉源文件里已停用的 sk / RSA 分支与 Web-Signature 计算 —— 现网 ticketAuthorize 不再带
  clientKey，签名头也没实际发出。
- 删掉未接入主链路的 upload_file、build_tools_prompt 与只调 super() 的空覆盖。
- 删掉手写的 `_raise_error_json` —— 改用框架的 `p._raise_upstream_error(err)`。
- 聊天/SSO 域名走 `_base(p)`（= `p.base_url` 兜底官方域名），渠道地址是前端给用户填的字段，
  代码写死就等于骗用户。留空回落官方域名，填了就用填的（换自建反代/换区域改配置即可）。
- 删掉手写的 usage 估算（`_usage_has_tokens` + `estimate_usage`）—— 上游不回 token 统计时，
  框架会按实际内容自动估算兜底。spec 只有在拿到上游真实 usage 时才需要覆盖：流式
  `yield {"usage": {...}}`，非流式在响应体里放 `usage`。
- 删掉手写的 `non_stream_chat` 与 `_normalize_tool_calls` —— 只写 `stream_chat`，框架把流式帧
  聚合成非流式响应（`CustomProvider._collect_stream_chat_result`）；上游 tool_calls 里 dict
  形态的 arguments 也由框架 `_merge_tool_calls` 统一序列化成 JSON 字符串，spec 不用自己归一。
  这是本样例最大的一处瘦身：原来流式 / 非流式是同一个 SSE 循环的两份近似复制品。
- 工具走 **tools-as-prompt**（类属性 `TOOLS_AS_PROMPT = True`）：上游收到原生 `tools`
  字段会调它自己的服务端工具，本地工具在它那边不存在，直接回「工具名称不存在: xxx」。
  声明这一个开关后，payload 不带 tools、工具说明进 system、历史轮 tool_calls/tool 结果
  自动文本化，全由框架负责；模型吐的文本工具调用也由框架解析成 tool_calls（流式缓冲
  切块 / 非流式兜底）。spec 只需在拼 body 时用 `p.tools_for_payload(tools)` 取值。

下面 import 的 logger / JdbcClient 等，加载器已注入 exec 命名空间，保留 import 只为让本文件
在编辑器里也是合法 Python，删掉照样能跑。不要写 PROVIDER_NAME：加载器强制覆盖为渠道 id。
不需要 `import aiohttp`：发请求走 `p._make_session()` / `p.send_sse_request()`，出站代理、
连接复用、请求留痕都由框架接管。
"""
import asyncio
import hashlib
import json
import secrets
import string
import time
import uuid
from urllib.parse import urlparse, parse_qs

from fastapi import HTTPException
from loguru import logger

from rd import JdbcClient

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/146.0.0.0 Safari/537.36"
)

BASE_URL = "https://eaichat.ctyun.cn"
LOGIN_URL = "https://desk.ctyun.cn"


def _base(p) -> str:
    """聊天/接口域名：优先读渠道配置里用户填的「渠道地址」，留空才回落官方域名。

    渠道地址是前端让用户填的字段，代码里写死就等于骗用户——填了不生效，还得反过来在
    前端把这个输入框禁掉。所以这里统一走 ``p.base_url``，写死的 BASE_URL 只当缺省值。
    换自建反代 / 换区域域名时，改渠道配置即可，不用改代码。
    """
    return (p.base_url or "").rstrip("/") or BASE_URL

DEFAULT_HEADERS = {
    "User-Agent": USER_AGENT,
    "X-Timezone": "Asia/Shanghai",
}
EAI_HEADERS = {
    "X-Eai-Env": "pubWeb",
    "X-Eai-Mode": "eai",
    "X-Eai-Source": "web-eai",
    "X-Eai-Version": "202060101",
    "X-User-Agent": USER_AGENT,
    "Yl-Main-Version": "202060101",
    "Yl-Product-Id": "5",
    "X-Eai-Env-Code": "",
    "X-Eai-Gw-Code": "",
}

# 渠道级共享：model -> keyModel 映射（聊天要 keyModel）。模块级 dict 等价于旧 class 属性。
_MODEL_KEY_MAP: dict[str, str] = {}


def _ensure_state(p) -> None:
    """账号级运行态（token / ssid / tenant_id / xuid）挂在渠道实例 p 上，惰性初始化。"""
    if not hasattr(p, "_eai_token"):
        p._eai_token = None
        p._eai_ssid = None
        p._eai_tenant_id = ""
        p._eai_xuid = uuid.uuid4()


class EaiChatChannel:
    """天翼云 EAI Chat —— 账号密码登录换 ticket，ticket 换 YL-Token/YL-Ssid Cookie。

    只写认证 / 模型列表 / 聊天 / 会话清理钩子；其余（限流、冻结、代理出口、SSE 封装）
    走框架。ssid/token 缺失或过期时自动 _login()，体检可自愈。
    """

    # ssid/token 缺失或过期时自动 _login()，体检可自愈。
    SUPPORTS_TOKEN_AUTO_REFRESH = True

    # tools-as-prompt：上游 /ai/portal/v3/openai/chat/completions 一旦收到 tools 字段，
    # 就启用**它自己的服务端 function-calling** 去查自家工具注册表；本地工具（如
    # get_weather）在它那边不存在 -> 上游直接回「工具名称不存在: xxx」。所以工具只能
    # 作为文本说明进 system prompt，payload 绝不带 tools。这是字段驱动的，靠提示词
    # 写「不要调用你自己的工具」拦不住。
    # 声明这一行后框架自动负责：payload 取值（tools_for_payload）、system 注入
    # （build_tools_prompt）、历史轮文本化（prepare_provider_messages）。
    TOOLS_AS_PROMPT = True
    # 上游每请求注入超长中文 role prompt，标签易被噪音淹没；```tool_function 围栏边界更硬。
    # 这也是框架默认形态（意图驱动：只有围栏内的 JSON 才算工具调用），写出来是为了明示。
    TOOLS_PROMPT_FORMAT = "tool_function"

    # ==================== 认证 ====================
    @staticmethod
    async def init_auth(p, is_check=False) -> bool:
        _ensure_state(p)
        if p._eai_ssid is None or p._eai_token is None:
            await _login(p)
        if not p._eai_tenant_id:
            p._eai_tenant_id = await _get_tenant_info(p)
        if not is_check or await EaiChatChannel.check_auth(p):
            return True
        # cookie 失效：清内存态重登（login 优先复用 Redis ticket，必要时账密换新 ticket）
        p._eai_token = None
        p._eai_ssid = None
        p._eai_tenant_id = ""
        await _login(p)
        p._eai_tenant_id = await _get_tenant_info(p)
        return await EaiChatChannel.check_auth(p)

    @staticmethod
    async def check_auth(p) -> bool:
        _ensure_state(p)
        if p._eai_token is not None and p._eai_tenant_id is not None:
            return await _check_me(p)
        return False

    # ==================== 模型列表 ====================
    @staticmethod
    async def fetch_models(p) -> list[dict]:
        """上游模型即渠道模型；额外维护 model -> keyModel 映射供聊天用。"""
        resp = await _send_request(
            p, "GET", "/ai/portal/v2/openai/chat/queryModels", {"type": "all"})
        models, seen = [], set()
        _MODEL_KEY_MAP.clear()
        for m in resp.get("data", []):
            raw_model = m.get("model", "")
            if not raw_model:
                continue
            _MODEL_KEY_MAP.setdefault(raw_model, m.get("keyModel", ""))
            if raw_model in seen:
                continue
            seen.add(raw_model)
            try:
                metadata = json.loads(m.get("metadata", "{}"))
            except (json.JSONDecodeError, TypeError):
                metadata = {}
            models.append({
                "id": raw_model,
                "upstream_id": raw_model,
                "key_model": m.get("keyModel", ""),
                "name": m.get("modelName") or m.get("name") or raw_model,
                "owned_by": p.PROVIDER_NAME,
                "created": int(time.time()),
                "object": "model",
                "auto_thinking": metadata.get("hasThinkMode", False),
                "capabilities": {},
                "raw": m,
            })
        logger.info(f"[eaichat] 获取到 {len(models)} 个模型")
        return models

    # ==================== 聊天 ====================
    # 只写 stream_chat：非流式由框架把流式帧聚合成响应体（_collect_stream_chat_result），
    # 上游 tool_calls 的 dict 形态 arguments 也由框架统一序列化成 JSON 字符串。
    @staticmethod
    async def stream_chat(p, model_id, messages, **kwargs):
        send_data, headers = await _build_chat_payload(p, model_id, messages, kwargs)
        url = f"{_base(p)}/ai/portal/v3/openai/chat/completions"
        conversation_id = None
        try:
            first = True
            async for message in p.send_sse_request(
                    "POST", url, headers, data=send_data, **_sse_kwargs(kwargs)):
                if first:
                    yield {}  # 首帧空字典：通知主链路上游已接通
                    first = False
                if not message.strip():
                    continue
                _maybe_json_error(p, message)
                _event_type, event_data = p.parse_sse_type(message)
                if not event_data:
                    continue
                conversation_id = event_data.get("conversation_id") or conversation_id
                choices = event_data.get("choices") or []
                if not choices:
                    # state 事件（begin / generating / complete…）；带 error 的必须抛
                    if event_data.get("error"):
                        p._raise_upstream_error(event_data["error"])
                    continue
                delta = choices[0].get("delta") or {}
                content = delta.get("content", "")
                tool_calls = delta.get("tool_calls") or []
                if delta.get("type") == "thinking":
                    if content:
                        yield {"thinking": content, "content": "", "tool_calls": []}
                elif delta.get("reasoning_content"):
                    yield {"thinking": delta["reasoning_content"], "content": "", "tool_calls": []}
                elif tool_calls:
                    # arguments 若是 dict，框架下发/聚合时会统一序列化，这里原样透传即可
                    yield {"content": "", "thinking": "", "tool_calls": tool_calls}
                elif content:
                    yield {"content": content, "thinking": "", "tool_calls": []}
        except HTTPException as exc:
            raise _remap_busy(exc)
        finally:
            if conversation_id:
                # 上游会话不落库，发完即删；异步执行不阻塞响应收尾
                asyncio.create_task(_delete_conversation(p, conversation_id))

    # ==================== 会话清理 ====================
    @staticmethod
    async def clear_conversations(p, max_age_hours: int = 2) -> int:
        """清空全部历史对话；上游不支持按时间筛选，max_age_hours 忽略。"""
        resp = await _send_request(
            p, "GET", "/ai/portal/v2/openai/chat/removeConversation", {"isClearAll": "true"})
        if resp.get("resultCode") != 0:
            logger.error(f"[eaichat] {p.username} 清除历史对话失败: {resp}")
            return 0
        return 1


# ==================== 模块级登录 / 请求辅助（钩子与辅助互相按名引用，运行期解析）====================
async def _check_me(p) -> bool:
    resp = await _send_request(p, "GET", "/ai/portal/v1/user/queryUserInfo", is_auth=False)
    return resp.get("resultCode") == 0


async def _login(p):
    _ensure_state(p)
    ticket = await JdbcClient.redis.get(f"{p.redis_prefix}:ticket")
    token = await JdbcClient.redis.get(f"{p.redis_prefix}:token")
    ssid = await JdbcClient.redis.get(f"{p.redis_prefix}:ssid")
    if ssid is not None and token is not None:
        p._eai_token, p._eai_ssid = token, ssid
        if await _check_me(p):
            return
        p._eai_token = p._eai_ssid = None
    if ticket is None:
        ticket = await _get_ticket(p)
        token, ssid = await _ticket_authorize(p, ticket)
    else:
        token, ssid = await _ticket_authorize(p, ticket)
        if token is None:  # 缓存 ticket 已过期，用账密换新的
            ticket = await _get_ticket(p)
            token, ssid = await _ticket_authorize(p, ticket)
    if token is None:
        raise TypeError(f"{p.username} 登录失败，获取 token 失败")
    p._eai_token, p._eai_ssid = token, ssid


async def _get_ticket(p) -> str:
    url = LOGIN_URL + "/cloudB/dy/iam/api/auth/iam/login"
    headers = {
        "User-Agent": USER_AGENT,
        "X-Timezone": "Asia/Shanghai",
        # SSO 页面仍在 LOGIN_URL；returnUrl / Origin 指向实际配置的聊天渠道地址。
        "Referer": LOGIN_URL + "/cloudB/dy/iam/",
        "cookie": f"ssoClient-returnUrl={_base(p)}/chat/#/aichat",
        "Origin": _base(p),
    }
    code = "".join(secrets.choice(string.ascii_letters + string.digits) for _ in range(32))
    data = {
        "deviceCode": f"iam:{code}",
        "deviceName": "iam:web",
        "password": hashlib.sha256(p.password.encode("utf-8")).hexdigest(),
        "userAccount": p.username,
    }
    async with p._make_session() as session:
        async with session.post(url, headers=headers, json=data, proxy=p.proxy) as response:
            resp = json.loads(await response.text())
    if resp.get("code") != 0:
        raise TypeError(f'登录错误：{resp.get("msg", "未知原因")}')
    ticket = _extract_ticket(resp["data"]["returnUrl"])
    await JdbcClient.redis.set(f"{p.redis_prefix}:ticket", ticket, ex=30 * 24 * 3600)
    return ticket


def _extract_ticket(url: str) -> str | None:
    """returnUrl 形如 https://.../chat/#/aichat?ticket=ST-xxx，ticket 在 fragment 里。"""
    fragment = urlparse(url).fragment
    if "?" not in fragment:
        return None
    return parse_qs(fragment.split("?", 1)[1]).get("ticket", [None])[0]


async def _ticket_authorize(p, ticket: str):
    data = {
        "loginType": "iamTicket",
        "clientId": "eaiapp",
        "iamTicket": ticket,
        "redirectUri": f"{_base(p)}/chat/#/aichat",
    }
    headers = _build_chat_headers(p)
    headers["Content-Type"] = "application/x-www-form-urlencoded;charset=UTF-8"
    url = _base(p) + "/sso/login/v2/iam/ticketAuthorize"
    async with p._make_session() as session:
        async with session.post(url, headers=headers, proxy=p.proxy, data=data) as response:
            resp = json.loads(await response.text())
            if resp.get("resultCode") != 0:
                return None, None
            token = response.cookies.get("YL-Token").value
            ssid_cookie = response.cookies.get("YL-Ssid")
            ssid = ssid_cookie.value if ssid_cookie else None
    await JdbcClient.redis.set(f"{p.redis_prefix}:token", token, ex=7 * 24 * 3600)
    if ssid:
        await JdbcClient.redis.set(f"{p.redis_prefix}:ssid", ssid, ex=7 * 24 * 3600)
    logger.debug(f"{p.username} 账号登录成功")
    return token, ssid


async def _get_tenant_info(p) -> str:
    resp = await _send_request(
        p, "GET", "/ai/portal/wenc/v1/user/queryUserConfig", is_auth=False)
    tenant_id = (resp.get("data") or {}).get("currentTenantIdStr") or ""
    if not tenant_id:
        logger.warning(f"[eaichat] queryUserConfig 未返回 currentTenantIdStr, resp={str(resp)[:200]}")
    return tenant_id


def _build_chat_headers(p) -> dict:
    headers = dict(DEFAULT_HEADERS)
    headers.update(EAI_HEADERS)
    headers["Referer"] = f"{_base(p)}/chat/"
    headers["Content-Type"] = "application/json"
    headers["X-Eai-Tenant-id"] = str(p._eai_tenant_id)
    headers["X-Client-Trace-Id"] = str(uuid.uuid4())
    headers["X-Eai-Xuid"] = f"pubweb_{p._eai_xuid}"
    headers["Web-Random"] = uuid.uuid4().hex[:8]
    headers["Web-Timestamp"] = str(int(time.time() * 1000) + 1)
    headers["Cookie"] = f"YL-Token={p._eai_token};YL-Ssid={p._eai_ssid}; "
    return headers


async def _send_request(p, method, path, params=None, data=None, is_auth=True):
    if is_auth:
        await EaiChatChannel.init_auth(p)
    url = f"{_base(p)}{path}"
    headers = _build_chat_headers(p)
    async with p._make_session() as session:
        async with session.request(method, url, headers=headers, params=params,
                                   proxy=p.proxy, json=data) as response:
            resp_text = await response.text()
    try:
        return json.loads(resp_text)
    except json.JSONDecodeError:
        logger.error(f"[eaichat] {path} 响应非 JSON, 状态码={response.status}, 返回={resp_text[:500]}")
        raise


async def _resolve_key_model(p, model_id: str) -> str:
    key_model = _MODEL_KEY_MAP.get(model_id)
    if not key_model:
        logger.warning(f"[eaichat] model_id={model_id} 无 keyModel 映射，重新拉模型列表")
        await EaiChatChannel.fetch_models(p)
        key_model = _MODEL_KEY_MAP.get(model_id, model_id)
    return key_model


async def _build_chat_payload(p, model_id: str, messages: list[dict], kwargs: dict) -> tuple[str, dict]:
    """返回 (序列化后的 body, headers)。上游只有 SSE 一种形态，非流式也发 stream=True。"""
    await EaiChatChannel.init_auth(p)
    if not p._eai_tenant_id:
        raise HTTPException(status_code=500, detail="EaiChat tenant_id 未初始化，请检查认证")
    key_model = await _resolve_key_model(p, model_id)
    # TOOLS_AS_PROMPT=True 时：工具说明作为文本进 system，历史轮的 tool_calls / tool
    # 结果由框架自动文本化（都在 prepare_provider_messages 里，spec 不用自己写）。
    tools = kwargs.get("tools")
    source_messages = p.prepare_provider_messages(
        messages,
        p.build_tools_prompt(tools) if tools else "",
    )
    data = {
        "key_model": key_model,
        # 上游要求每条消息带 verify_id 与 ref 占位
        "messages": [dict(i, verify_id=str(uuid.uuid4()), ref={"type": "file", "file": []})
                     for i in source_messages],
        "stream": True,
        "client_retry": True,
        "web_search": kwargs.get("auto_search", False),
        "tenantId": p._eai_tenant_id,
        "enable_thinking": kwargs.get("thinking_enabled", False),
    }
    # tools 只在「上游认原生 function calling」时才发。本渠道 TOOLS_AS_PROMPT=True，
    # tools_for_payload 返回 None -> 不写这个字段。原因见类属性处注释。
    payload_tools = p.tools_for_payload(tools)
    if payload_tools:
        data["tools"] = payload_tools
    max_completion_tokens = kwargs.get("max_completion_tokens") or kwargs.get("max_tokens")
    if max_completion_tokens:
        data["max_completion_tokens"] = int(max_completion_tokens)
    send_data = json.dumps(data, separators=(",", ":"), ensure_ascii=False)
    return send_data, _build_chat_headers(p)


def _sse_kwargs(kwargs: dict) -> dict:
    """把主链路的日志回调透传给 send_sse_request（渠道请求逐条记录依赖这些）。"""
    return {k: kwargs.get(k) for k in (
        "response_headers_callback",
        "router_request_headers_callback",
        "router_request_body_callback",
        "router_request_path_callback",
        "router_response_body_callback",
    )}


def _maybe_json_error(p, message: str) -> None:
    """非 SSE 的裸 JSON 错误体（上游偶发直接回 JSON）-> 交框架统一归一成 HTTPException。"""
    text = message.strip()
    if not text.startswith("{"):
        return
    # 某些传输层会把 SSE 终止符转义成字面 \n\n 跟在体后
    if text.endswith(r"\n\n"):
        text = text[:-4].rstrip()
    try:
        error_data = json.loads(text)
    except json.JSONDecodeError:
        return
    logger.warning(f"[eaichat] error response: code={error_data.get('code')}, "
                   f"msg={str(error_data.get('message', ''))[:100]}")
    p._raise_upstream_error(error_data)


def _remap_busy(exc: HTTPException) -> HTTPException:
    """上游「系统繁忙」用 500 返回，语义是限流，改判 429 让重试链路换账号。"""
    if exc.status_code != 500:
        return exc
    try:
        detail = json.loads(exc.detail) if isinstance(exc.detail, str) else exc.detail
        if detail.get("resultCode") == 1000 and "系统繁忙" in str(detail.get("resultMsg", "")):
            return HTTPException(status_code=429, detail=exc.detail)
    except (json.JSONDecodeError, AttributeError):
        pass
    return exc


async def _delete_conversation(p, conversation_id: str):
    try:
        resp = await _send_request(
            p, "GET", "/ai/portal/v2/openai/chat/removeConversation",
            {"conversationId": conversation_id})
        if resp.get("resultCode") != 0:
            logger.warning(f"[eaichat] 删除对话失败: {conversation_id}, resp={resp}")
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[eaichat] 删除对话异常: {conversation_id}, error={exc}")
