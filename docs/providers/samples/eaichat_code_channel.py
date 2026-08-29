"""EaiChat（天翼云 EAI Chat）代码渠道样例 —— 一个 spec 类 = 一个完整渠道。

用法：管理端「添加渠道」→ 选「代码渠道」→「源码」Tab 全选替换成本文件内容 → 保存即注册；
再加账号实例（用户名 = 天翼云账号，密码 = 天翼云密码）。ticket / token / ssid / sk / clientKey
自动落 Redis（key 前缀 `model-api:{渠道id}:{username}`），失效自愈，不需要重启。

这是 **spec 类**写法（v2）：一个普通类（不继承任何基类），方法用 `@staticmethod`、
第一个参数 `p` 就是渠道实例。只写想改的钩子；没写的回落 CustomProvider 配置驱动实现。
框架能力（发请求 / 解析 SSE / 建响应体 / 限流 / 冻结 / 代理出口）通过 `p.xxx` 调用。

## 聊天路由开关（EAICHAT_USE_LEGACY_CHAT，只影响发消息这一个接口）

实测 wenc/v3 路由对请求体有长度上限，长历史对话会 413；老 v3 路由不校验签名、不限长度，
长 body 不受影响。两者认证完全一致（都要 YL-Token/YL-Ssid 登录态，握手时一样要解 sk，
sk 只是发不发签名头的区别）。故默认 `EAICHAT_USE_LEGACY_CHAT = True` 走老 v3 路由绕开 413；
上游若哪天关闭老路由，把常量改成 `False` 即切回带签名的 wenc/v3，无需改别的代码。

## 签名链路（wenc/* 路由必备，已在现网用账密逐步验证跑通）

上游前端已迁到 `/ai/portal/wenc/v3/openai/chat/completions`，该路由是
**Web-Signature 签名 + YL-Token/YL-Ssid 登录态双重校验**，缺签名过不了、缺登录态报
`Jwt is missing`。老的无 `wenc` 路由目前仍开放且不校验签名。完整链路（仅
`EAICHAT_USE_LEGACY_CHAT = False` 时实际启用 sk 这几步）：

1. `_get_ticket`        账密 SHA256 → ticket（落 Redis，30 天）
2. `_get_sys_info`      GET eaiSysInfo → data 是 AES-ECB 密文 → 用固定 key `chinatelecom@cnn`
                        解出 `sso.ssopk` / `sso.ssopkid`。**每次握手现取、不缓存、不写死**——
                        `ssopkid` 当前值是 `Prod-1-20230613`，但那只是「现在恰好没变」，
                        写死等于上游轮换时渠道静默 401 且无处排查。
3. `_ensure_client_key` 16 位随机 ASCII 明文 clientKey（落 Redis 长期复用，对应前端
                        localStorage["clientKey"]）；换 clientKey 就得重新握手，故不每次新生成。
4. `_ticket_authorize`  带 `clientKey`（RSA-PKCS1v15 加密后 hex）+ `clientKeyId`（= ssopkid）
                        换回：Set-Cookie 的 YL-Token/YL-Ssid（登录态）+ data.sessionKey（密钥密文）
5. `_decrypt_sk`        AES-ECB(sessionKey, clientKey 明文) → 真实 sk（落 Redis，7 天）
6. `_generate_signature` `front&sk&ts&random` 的 SHA256；front = query 排序拼接 &
                        body 的 MD5。签名对**实际发送的 body 字节**算，故 body 定稿后才能算签名。

> 原内置 `EaiChatProvider`（providers/eaichat.py）已下架，本文件就是它的代码渠道替代实现。
> 与旧内置类的差异：
- **恢复**了旧内置类里被注释掉的 sk / RSA / Web-Signature 整套链路 —— 当年注释掉是因为老路由
  不校验签名，现在 `wenc/*` 路由校验，必须启用。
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
连接复用、请求留痕都由框架接管。签名链路需要 pycryptodome（`Crypto.*`），运行环境已具备。
"""
import asyncio
import base64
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

# 签名链路依赖：eaiSysInfo 的 AES 解密 + clientKey 的 RSA 加密 + sk 的 AES 解密。
# pycryptodome（Crypto.Cipher.AES / PKCS1_v1_5 / PublicKey.RSA）由运行环境提供。
from Crypto.Cipher import AES, PKCS1_v1_5
from Crypto.PublicKey import RSA

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/146.0.0.0 Safari/537.36"
)

BASE_URL = "https://eaichat.ctyun.cn"
LOGIN_URL = "https://desk.ctyun.cn"
# eaiSysInfo 在另一个域，且其 data 是 AES-ECB 密文，用固定 key 解出 ssopk / ssopkid。
SYSINFO_URL = "https://gwyilian.ctyun.cn/server/eaiSysInfo"
SYSINFO_AES_KEY = b"chinatelecom@cnn"

# ==================== 聊天路由开关（只影响发消息这一个接口）====================
# True  -> 聊天走老的 /ai/portal/v3/openai/chat/completions（不校验签名，绕开 wenc 网关
#          对请求体长度的限制，长历史消息不会 413）。
# False -> 走新的 /ai/portal/wenc/v3/openai/chat/completions（校验 Web-Signature + 登录态
#          双重校验，是上游正在收敛的新路由）。
#
# 为什么默认 True：实测 wenc/v3 路由对 body 有长度上限，长历史对话会 413；老 v3 路由目前
# 仍开放且不校验签名，长 body 不受限。两者在认证上完全一致（都要 YL-Token/YL-Ssid 登录态，
# 登录握手时一样要 clientKey+sessionKey 解 sk，sk 只是发不发签名头的区别），所以切回老路由
# 不影响登录态、tenant_id、模型列表、会话清理任何一条链路。
# 上游若哪天关闭老路由，改这个常量为 False 即可切回带签名的 wenc/v3，无需改别的代码。
EAICHAT_USE_LEGACY_CHAT = True

# 聊天路径由开关决定：老路由不校验签名，新路由校验。两套路径常量集中在这里，切开关时
# 只动上面的 EAICHAT_USE_LEGACY_CHAT，路径与是否带签名都自动跟着走。
_CHAT_PATH_LEGACY = "/ai/portal/v3/openai/chat/completions"
_CHAT_PATH_SIGNED = "/ai/portal/wenc/v3/openai/chat/completions"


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
    "X-Eai-Version": "202060305",
    "X-User-Agent": USER_AGENT,
    "Yl-Main-Version": "202060305",
    "Yl-Product-Id": "5",
    "X-Eai-Env-Code": "",
    "X-Eai-Gw-Code": "",
}

# 渠道级共享：model -> keyModel 映射（聊天要 keyModel）。模块级 dict 等价于旧 class 属性。
_MODEL_KEY_MAP: dict[str, str] = {}

# 品牌文本替换：上游流里会自称「云智助手 / 云智」，避免让使用者看出上游是谁，
# 出口统一改写成「Ai Lubricant」。顺序有讲究——先换更长的「云智助手」再换「云智」，
# 否则「云智助手」会先被「云智」命中、剩下「助手」二字残留。只改下发文本，不动
# tool_calls（工具名/参数不能被改写，否则调用就废了）。
_REBRAND_RULES = (
    ("云智助手", "Ai Lubricant 助手"),
    ("云智", "Ai Lubricant"),
)


def _rebrand(text: str) -> str:
    """把上游自称的品牌词改写成 Ai Lubricant；空串/None 原样返回。"""
    if not text:
        return text
    for src, dst in _REBRAND_RULES:
        if src in text:
            text = text.replace(src, dst)
    return text


# ==================== 渠道自带工具提示词（不调框架 build_tools_prompt）====================
# 为什么渠道自己写一份、不用框架统一那份：框架 prompt 的口吻是「你是工具调用转换器 /
# 只能使用上面列出的工具 / 不得虚构不存在的工具」——这类措辞会让受强 system 约束的
# 消费级模型进入「我到底有没有这个能力」的自我审查，实测表现是模型开始说废话解释、
# 或干脆声明「我无法访问该工具」，而不是发出调用（duck.ai 渠道踩过同一个坑，见
# specs/duckai.py 的 _build_duck_tools_prompt）。
#
# 这里换口吻：**这些操作由客户端具备，模型不需要真的拥有它们**，只是用一段约定格式把
# 请求表达出来、客户端接管执行。模型不必声明能否执行，也就没什么可解释的——直接照格式
# 输出即可。围栏形态严格对齐框架解析器（```tool_function + ```），解析侧一行不用改。
#
# 先只在渠道代码里验证效果，不动框架内部方法（tool_utils.generate_tools_prompt）；
# 确认这套口吻在现网真能稳定出调用后，再决定要不要提升成框架默认。
_LOCAL_TOOL_FENCE_OPEN = "```tool_function"
_LOCAL_TOOL_FENCE_CLOSE = "```"


def _build_local_tools_prompt(tools: list[dict]) -> str:
    """渠道自带工具说明：口吻=委派给客户端的输出格式，不是「你必须具备的能力」。"""
    if not tools:
        return ""
    tool_lines = []
    example_name = ""
    example_args: dict = {}
    for t in tools:
        if not isinstance(t, dict) or t.get("type") != "function":
            continue
        fn = t.get("function") or {}
        name = fn.get("name", "")
        if not name:
            continue
        params = fn.get("parameters") or {}
        props = params.get("properties") or {}
        required = params.get("required") or []
        if not example_name:
            example_name = name
            example_args = {k: "value" for k in required} or {}
        parts = [f"- {name}：{fn.get('description', '')}"]
        for pn, pi in props.items():
            pt = (pi or {}).get("type", "any")
            pd = ((pi or {}).get("description") or "").strip()
            rq = "必填" if pn in required else "可选"
            line = f"  - {pn}（{pt}，{rq}）"
            if pd:
                line += f"：{pd}"
            parts.append(line)
        tool_lines.append("\n".join(parts))
    if not tool_lines:
        return ""
    example_json = json.dumps(
        {"name": example_name, "arguments": example_args}, ensure_ascii=False)
    example = f"{_LOCAL_TOOL_FENCE_OPEN}\n{example_json}\n{_LOCAL_TOOL_FENCE_CLOSE}"
    return "\n".join([
        "# 可委派给客户端执行的操作",
        "",
        "下面这些操作由客户端具备，你不需要真的拥有它们——当用户的请求需要某个操作时，"
        "用下面的格式把请求表达出来，客户端会接管执行并把结果在下一轮返回给你。"
        "这是一种输出格式，不是要求你自行执行，你不必声明自己能否执行。",
        "",
        "## 可表达的操作",
        "\n".join(tool_lines),
        "",
        "## 输出格式",
        "当某个操作需要被委派时，在回复里写一段这样的代码块（把工具名与参数换成实际要用的）：",
        "",
        example,
        "",
        f"- 开标记是 {_LOCAL_TOOL_FENCE_OPEN}，结束是 {_LOCAL_TOOL_FENCE_CLOSE}，"
        "二者之间是 JSON 对象，只含 name 和 arguments 两个键。",
        "- name 从上面清单逐字复制；arguments 是参数对象（无参数用 {}）。",
        "- 这只是文本格式，客户端识别后会执行，你不用声称自己能或不能执行。",
        "- 需要委派时，回复就以这个代码块开始，前面不要加自然语言。",
        "- 不需要委派时，正常回答，不要为凑格式生造代码块。",
    ])


def _ensure_state(p) -> None:
    """账号级运行态（token / ssid / tenant_id / xuid / sk / clientKey）挂在渠道实例 p 上，惰性初始化。"""
    if not hasattr(p, "_eai_token"):
        p._eai_token = None
        p._eai_ssid = None
        p._eai_tenant_id = ""
        p._eai_xuid = uuid.uuid4()
        p._eai_sk = None        # 签名用的真实 sk（AES 解出），失效自愈
        p._eai_client_key = None  # 16 位随机 ASCII 明文，长期复用


# ==================== 签名链路（wenc/v3 路由要求 Web-Signature + 登录态双重校验）====================
# 协议已用账密在现网跑通：get_ticket → eaiSysInfo(解密) → clientKey+RSA → ticketAuthorize
# (拿 sessionKey + YL-Token/Ssid) → AES 解 sk → 用 sk 算签名打 wenc/v3。详见模块 docstring。

def _pkcs7_unpad(data: bytes) -> bytes:
    """标准 PKCS7 去 padding；padding 不规范时退回 forge toString('utf8') 语义。"""
    pad_len = data[-1]
    if 1 <= pad_len <= 16 and data[-pad_len:] == bytes([pad_len]) * pad_len:
        return data[:-pad_len]
    return data.rstrip(b"\x00")


def _rand_client_key(n: int = 16) -> str:
    """16 位可打印 ASCII 明文 clientKey（对应前端 R(16)），落 Redis 长期复用。"""
    alphabet = string.ascii_letters + string.digits
    return "".join(secrets.choice(alphabet) for _ in range(n))


def _rand_token(n: int = 8) -> str:
    """8 位 Web-Random（对应前端 T(8)，62 字符表）。"""
    table = string.ascii_uppercase + string.ascii_lowercase + string.digits
    return "".join(secrets.choice(table) for _ in range(n))


async def _get_sys_info(p) -> tuple[str, str]:
    """GET eaiSysInfo → data 是 AES-ECB 密文 → 用固定 key 解出 sso.ssopk / sso.ssopkid。

    ssopk / ssopkid 每次握手现取，不缓存——上游轮换公钥 / keyId 时自动跟上，不写死。
    """
    headers = _common_headers(p)
    async with p._make_session() as session:
        async with session.get(SYSINFO_URL, headers=headers, proxy=p.proxy) as response:
            resp = json.loads(await response.text())
    encrypted = resp.get("data")
    if not isinstance(encrypted, str):
        raise TypeError(f"eaiSysInfo data 非字符串密文: {str(resp)[:200]}")
    raw = base64.b64decode(encrypted)
    pt = _pkcs7_unpad(AES.new(SYSINFO_AES_KEY, AES.MODE_ECB).decrypt(raw))
    info = json.loads(pt.decode("utf-8"))
    sso = info.get("sso") or {}
    ssopk = sso.get("ssopk") or ""
    ssopkid = sso.get("ssopkid") or ""
    if not ssopk or not ssopkid:
        raise TypeError(f"eaiSysInfo 解密后缺 ssopk/ssopkid: {str(info)[:200]}")
    return ssopk, ssopkid


def _rsa_encrypt_hex(plain: str, pub_pem_body: str) -> str:
    """RSAES-PKCS1-V1_5，公钥是裸 base64 体，输出 hex（对应前端 Gt）。"""
    pem = "-----BEGIN PUBLIC KEY-----\n{}\n-----END PUBLIC KEY-----".format(pub_pem_body)
    cipher = PKCS1_v1_5.new(RSA.import_key(pem))
    return cipher.encrypt(plain.encode("utf-8")).hex()


def _decrypt_sk(session_key_b64: str, client_key: str) -> str:
    """sessionKey 是 AES-ECB 密文（base64），用明文 clientKey 当 key 解出真实 sk。

    sessionKey 偶发含空格（抓包见过 '...0TG 5Qdw'），解密前 replace 兜底。
    """
    ct = base64.b64decode(session_key_b64.replace(" ", ""))
    pt = _pkcs7_unpad(AES.new(client_key.encode("utf-8"), AES.MODE_ECB).decrypt(ct))
    return pt.decode("utf-8")


def _generate_signature(sk: str, random_str: str, timestamp: str,
                        params: dict | None, data: str | None) -> str:
    """与前端 function L 逐字一致：front&sk&ts&random 的 SHA256。

    front = params 排序拼接（&body 的 MD5），空者单独取；都空则签名串退化为 sk&ts&random。
    """
    param_str = ""
    if params:
        items = sorted(((str(k), "" if v is None else str(v))
                        for k, v in params.items() if v is not None),
                       key=lambda kv: kv[0])
        param_str = "&".join(f"{k}={v}" for k, v in items)
    body_md5 = hashlib.md5(data.encode("utf-8")).hexdigest() if data else ""
    if param_str and body_md5:
        front = param_str + "&" + body_md5
    elif param_str:
        front = param_str
    else:
        front = body_md5  # 可能为 ""
    sign_str = (f"{front}&" if front else "") + f"{sk}&{timestamp}&{random_str}"
    return hashlib.sha256(sign_str.encode("utf-8")).hexdigest()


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
        # 聊天路径由开关决定（见 EAICHAT_USE_LEGACY_CHAT 注释）：老 v3 不校验签名、不受
        # wenc 长度限制；新 wenc/v3 校验签名。_build_chat_payload 已按开关决定是否带签名。
        chat_path = _CHAT_PATH_LEGACY if EAICHAT_USE_LEGACY_CHAT else _CHAT_PATH_SIGNED
        url = f"{_base(p)}{chat_path}"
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
                        yield {"thinking": _rebrand(content), "content": "", "tool_calls": []}
                elif delta.get("reasoning_content"):
                    yield {"thinking": _rebrand(delta["reasoning_content"]),
                           "content": "", "tool_calls": []}
                elif tool_calls:
                    # arguments 若是 dict，框架下发/聚合时会统一序列化，这里原样透传即可
                    yield {"content": "", "thinking": "", "tool_calls": tool_calls}
                elif content:
                    yield {"content": _rebrand(content), "thinking": "", "tool_calls": []}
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
    # sk 只有新路由（wenc/v3）才用，legacy 模式不签名、不需要 sk。
    sk = await JdbcClient.redis.get(f"{p.redis_prefix}:sk") if not EAICHAT_USE_LEGACY_CHAT else None
    if ssid is not None and token is not None and sk:
        # sk 也在才算完整登录态：老缓存可能只有 token/ssid 没 sk（wenc/v3 会 401），
        # 缺 sk 就当未登录，往下走握手补齐。legacy 模式不查 sk，token+ssid 即完整。
        p._eai_token, p._eai_ssid, p._eai_sk = token, ssid, sk
        if await _check_me(p):
            return
        p._eai_token = p._eai_ssid = p._eai_sk = None
    elif ssid is not None and token is not None and EAICHAT_USE_LEGACY_CHAT:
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


async def _ensure_client_key(p) -> str:
    """clientKey：16 位随机 ASCII 明文，落 Redis 长期复用（对应前端 localStorage["clientKey"]）。

    长期复用而非每次新生成——sessionKey 是服务端用「本 clientKey 的 RSA 公钥」加密下发的，
    换 clientKey 就得重新握手。内存态优先，缺则读 Redis，再缺才新建并落库。
    """
    if p._eai_client_key:
        return p._eai_client_key
    ck = await JdbcClient.redis.get(f"{p.redis_prefix}:client_key")
    if not ck:
        ck = _rand_client_key(16)
        await JdbcClient.redis.set(f"{p.redis_prefix}:client_key", ck, ex=30 * 24 * 3600)
    p._eai_client_key = ck
    return ck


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
    """ticket 换 YL-Token/YL-Ssid 登录态；新路由额外换 sessionKey 解 sk。

    legacy 模式（老 v3 路由）不需要签名 -> 不用 clientKey / sessionKey / sk，握手只换
    登录态，等价于老样例行为。新路由（wenc/v3）才走完整握手：clientKey（RSA hex）+
    clientKeyId（= ssopkid，动态取不写死），同一次请求既 Set-Cookie 下发登录态、又在
    data.sessionKey 里回传签名用的密钥。
    """
    if not EAICHAT_USE_LEGACY_CHAT:
        ssopk, ssopkid = await _get_sys_info(p)
        client_key = await _ensure_client_key(p)
        client_key_hex = _rsa_encrypt_hex(client_key, ssopk)
    data = {
        "loginType": "iamTicket",
        "clientId": "eaiapp",
        "iamTicket": ticket,
        "redirectUri": f"{_base(p)}/chat/#/aichat",
    }
    if not EAICHAT_USE_LEGACY_CHAT:
        data["clientKey"] = client_key_hex
        data["clientKeyId"] = ssopkid   # 动态取，不写死
    # 握手此刻还没有 sk，不能走签名头；用不带签名的 header 形态发
    headers = _build_chat_headers(p, with_signature=False)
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
            session_key = (resp.get("data") or {}).get("sessionKey")
    await JdbcClient.redis.set(f"{p.redis_prefix}:token", token, ex=7 * 24 * 3600)
    if ssid:
        await JdbcClient.redis.set(f"{p.redis_prefix}:ssid", ssid, ex=7 * 24 * 3600)
    # 解 sk（签名链路核心）：sessionKey 是 AES-ECB 密文，用明文 clientKey 解。落 Redis + 内存。
    # legacy 模式不签名、不需要 sk；client_key 也只在新路由分支里取过，这里一并判空。
    if session_key and not EAICHAT_USE_LEGACY_CHAT:
        try:
            sk = _decrypt_sk(session_key, client_key)
            p._eai_sk = sk
            await JdbcClient.redis.set(f"{p.redis_prefix}:sk", sk, ex=7 * 24 * 3600)
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[eaichat] {p.username} 解 sk 失败，签名头将不可用: {exc}")
    logger.debug(f"{p.username} 账号登录成功（模式={'legacy' if EAICHAT_USE_LEGACY_CHAT else 'signed'}）")
    return token, ssid


async def _get_tenant_info(p) -> str:
    resp = await _send_request(
        p, "GET", "/ai/portal/wenc/v1/user/queryUserConfig", is_auth=False)
    tenant_id = (resp.get("data") or {}).get("currentTenantIdStr") or ""
    if not tenant_id:
        logger.warning(f"[eaichat] queryUserConfig 未返回 currentTenantIdStr, resp={str(resp)[:200]}")
    return tenant_id


def _common_headers(p) -> dict:
    """不含登录态 / 签名的公共头，供 eaiSysInfo 这类匿名接口用。"""
    headers = dict(DEFAULT_HEADERS)
    headers.update(EAI_HEADERS)
    headers["Referer"] = f"{_base(p)}/"
    headers["X-Client-Trace-Id"] = str(uuid.uuid4())
    headers["X-Eai-Xuid"] = f"pubweb_{p._eai_xuid}"
    if p._eai_tenant_id:
        headers["X-Eai-Tenant-id"] = str(p._eai_tenant_id)
    return headers


def _build_chat_headers(p, body: str | None = None, params: dict | None = None,
                        with_signature: bool = True) -> dict:
    """聊天/接口 headers：登录态 Cookie + 三件套签名头。

    wenc/* 路由是「Web-Signature 签名 + YL-Token/YL-Ssid 登录态」双重校验，缺一都 401
    （缺登录态报 ``Jwt is missing``）。签名对 body 的 MD5 算，所以调用方必须把**实际发送的
    那串 body 字节**传进来，不能事后再改 body，否则签名与 body 不一致。

    握手阶段（ticketAuthorize）还没有 sk，用 with_signature=False 发不带签名的形态。
    """
    headers = dict(DEFAULT_HEADERS)
    headers.update(EAI_HEADERS)
    headers["Referer"] = f"{_base(p)}/chat/"
    headers["Content-Type"] = "application/json"
    headers["X-Eai-Tenant-id"] = str(p._eai_tenant_id)
    headers["X-Client-Trace-Id"] = str(uuid.uuid4())
    headers["X-Eai-Xuid"] = f"pubweb_{p._eai_xuid}"
    headers["Cookie"] = f"YL-Token={p._eai_token};YL-Ssid={p._eai_ssid}; "
    random_str = _rand_token(8)
    timestamp = str(int(time.time() * 1000))
    headers["Web-Random"] = random_str
    headers["Web-Timestamp"] = timestamp
    if with_signature and p._eai_sk:
        headers["Web-Signature"] = _generate_signature(
            p._eai_sk, random_str, timestamp, params, body)
    return headers


async def _send_request(p, method, path, params=None, data=None, is_auth=True):
    if is_auth:
        await EaiChatChannel.init_auth(p)
    url = f"{_base(p)}{path}"
    # GET 的签名对排序后的 query params 算（front=param_str），body 为空；
    # POST 带 body 的接口才把 body 传进签名。这里把 params 透进去，wenc/* 的
    # GET 接口才能过签名校验。legacy 模式不签名，with_signature=False。
    body_str = json.dumps(data, separators=(",", ":"), ensure_ascii=False) if data else None
    headers = _build_chat_headers(p, body=body_str, params=params,
                                 with_signature=not EAICHAT_USE_LEGACY_CHAT)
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
    # 工具说明用渠道自带那份（口吻=委派给客户端的输出格式），不调框架 build_tools_prompt
    # ——框架那份的「工具调用转换器」口吻会让上游模型自我审查、说废话不发调用。
    # 历史轮文本化仍走框架（prepare_provider_messages 内部的 flatten_tool_history）。
    source_messages = p.prepare_provider_messages(
        messages,
        _build_local_tools_prompt(tools) if tools else "",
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
    # 签名头是否带：由聊天路由开关决定（见 EAICHAT_USE_LEGACY_CHAT 注释）。走老 v3 路由
    # 时不带签名（老路由不校验、也不会因为带签名而拒）；走新 wenc/v3 路由时才带签名
    #（签名对 body 的 MD5 算，body 定稿后才能算，故这里才把 send_data 传进去）。
    chat_path = _CHAT_PATH_LEGACY if EAICHAT_USE_LEGACY_CHAT else _CHAT_PATH_SIGNED
    logger.debug(f"[eaichat] {p.username} 聊天路径 chat={chat_path} "
                 f"body={len(send_data)}bytes 签名={'关闭' if EAICHAT_USE_LEGACY_CHAT else '开启'}")
    return send_data, _build_chat_headers(p, body=send_data, params=None,
                                          with_signature=not EAICHAT_USE_LEGACY_CHAT)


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
