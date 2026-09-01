"""华为云 CodeArts Agent（盘古助手）代码渠道 —— 一个 spec 类 = 一个完整渠道。

用法：管理端「添加渠道」→ 选「代码渠道」→「源码」Tab 粘贴本文件（或从「可用样例」
一键填入）→ 保存即注册；再到账号页点「网页登录授权」，浏览器完成华为云登录后
refresh_token / AK / SK / security_token 自动回填，全程不需要本机起回调服务。

## 协议来源

逆向自开源项目 [codearts2api](https://github.com/HITZY2002/codearts2api)（MIT，作者
HITZY2002；架构参考 Sliverkiss 系 workbuddy2api / traework2api / qoderwork2api）及其
`docs/reverse-engineering.md`（素材：CodeArts Agent 26.7.0 桌面端的 `vscode-codebot` 与
`huaweicloud.authentication` 扩展、product.json 域名表）。本文件把它的 Go 实现逐环节
重写为 Python 代码渠道，**不调用 codearts2api 服务**，直连华为云端点。

## 登录链路（OAuth2 PKCE + ticket 轮询，免公网回调）

CodeArts authorize 页只回调 `127.0.0.1:{port}/oauth/callback`（桌面客户端模型），服务端
部署没有浏览器也没有可达的本机回调，所以走它的第二条通道——ticket 轮询：

1. 生成 `ticket_id` / `secret`（各 32 hex）+ PKCE `code_verifier` / `code_challenge`；
2. 用户浏览器打开 `codearts.huaweicloud.com/portal/authorize?...&ticket_id=...`；
3. 浏览器登录成功后，华为云把凭证下发到 snap-manager 的 ticket 存储；
4. 轮询 `GET {snap}/snap-manager/v1/login/ticket?ticket_id=&secret=` 拿
   `{user_id, user_name, refresh_token, credentials:{AK, SK, security_token, expiration}}`。

ticket 轮询正好承载到框架的 device_code 流（begin_device_flow / poll_device_flow），
中央扫描器代为轮询，spec 不写 while True。

## 凭证模型（与 eaichat 样例的形态差异）

- 凭证不存 Redis，全部窄写回**账号字段**（account_schema 声明 + 授权落库 +
  persist_account_fields 运行时自愈写回），多账号渠道每号一套 AK/SK。
- `security_token` 是 STS 临时凭证（约 1h 过期）；`refresh_token` + 登录时的 PKCE
  `code_verifier` 一起 POST `sts.cn-north-4/v1/oauth2/tokens`（grant_type=refresh_token，
  带 DPoP 头）换新凭证。code_verifier 必须原样保留——刷新时要带登录时那份。
- 聊天鉴权 = `x-auth-token: <security_token>` + 华为云 AK/SK `SDK-HMAC-SHA256` 签名
  （对齐 @huaweicloud/huaweicloud-sdk-core 的 AKSKSigner）。
- 上游单账号并发会话上限（TM.00001041「并发会话」）是瞬时限流，重试换账号即可，
  框架冻结/冷却机制会接管，spec 不做特殊处理。

## 端点表（商业版 cn-north-4）

| 环节 | 端点 |
|---|---|
| 登录页 | `https://codearts.huaweicloud.com/portal/authorize` |
| ticket 轮询 | `GET {snap}/snap-manager/v1/login/ticket` |
| 换/续 token | `POST https://sts.cn-north-4.myhuaweicloud.com/v1/oauth2/tokens`（DPoP） |
| 聊天（v2） | `POST {snap}/api/v2/chat/completions`（OpenAI 兼容 body，SSE） |
| Agent 列表 | `GET {snap}/v1/agent-center/agents/useragents`（头 Agent-Type: AgentCenter） |
| Agent 详情 | `GET {snap}/v1/agent-center/agents/detail?agent_id=`（含 gpts.models 模型表） |

`snap` = `https://snap-access.cn-north-4.myhuaweicloud.com`（渠道地址留空时的官方域名，
填了就用填的——换反代/区域只改配置）。

## 聊天

上游 v2 路由是 OpenAI 兼容（`{model, stream, messages}`），SSE 帧以标准
`choices[].delta.content/reasoning_content` 为主，但混有 CodeArts 原生帧：
`{"text":"<全文快照>"}`（**替换语义，非增量**）、`{"output":[{type:"output_text",text}]}` 终态、
`{"text":"[DONE]","error_code":"0"}`（非 0 即错误）、`data:` 行可无空行连续出现。
上游无原生 function calling（codearts2api 也是提示词注入模拟），故声明
TOOLS_AS_PROMPT = True 全交框架。只写 stream_chat，非流式由框架聚合。

下面 import 的 logger 等，加载器已注入 exec 命名空间，保留 import 只为让本文件在
编辑器里也是合法 Python。发请求统一走 p._make_session / p.send_sse_request，出站代理、
连接复用、请求留痕由框架接管。签名/DPoP 依赖 cryptography（requirements 已有）。
"""
import base64
import hashlib
import hmac
import json
import secrets
import time
from datetime import datetime, timezone
from urllib.parse import quote, urlencode, urlsplit

from fastapi import HTTPException
from loguru import logger

# ==================== 上游端点与常量（逆向自 codearts2api / product.json） ====================
SNAP_ACCESS_HOST = "https://snap-access.cn-north-4.myhuaweicloud.com"
STS_HOST = "https://sts.cn-north-4.myhuaweicloud.com"
PORTAL_HOST = "https://codearts.huaweicloud.com/portal"

EP_LOGIN_TICKET = "/snap-manager/v1/login/ticket"
EP_OAUTH_TOKENS = "/v1/oauth2/tokens"
EP_CHAT_V2 = "/api/v2/chat/completions"
EP_AGENT_LIST = "/v1/agent-center/agents/useragents"
EP_AGENT_DETAIL = "/v1/agent-center/agents/detail"

CLIENT_ID = "codearts"        # OAuth client（auth 扩展 env.uriScheme）
PLUGIN_NAME = "snap_AIIDE"    # 登录链接与 ticket 轮询都带的插件标识
PLUGIN_VERSION = "5.1.0"
APP_ID = "CodeAgent3.0"       # 聊天路由的 app-id 头（对齐官方 AgentKernel）

# STS 临时凭证临过期提前刷新的余量（毫秒）。默认凭证约 1h，提前 10min 自愈；
# 每日 10:00 的 SCHEDULED_REFRESH（refresh_auth）再兜一层。
REFRESH_SKEW_MS = 10 * 60 * 1000

# 模型名映射：v2 路由按 InferHub 注册名**区分大小写**。fetch_models 返回上游精确
# id 后天然对齐，这里只兜「用户/旧配置用了小写别名」的场景（codearts2api 同款口径）。
_MODEL_ALIASES = {
    "snap-chat": "GLM-5.2",
    "glm-5.2": "GLM-5.2",
    "glm-5.1": "GLM-5.1",
    "glm-4.7": "GLM-4.7",
    "deepseek-v4-flash": "deepseek-v4-flash",
    "qwen3-vl-235b": "Qwen3-VL-235B",
    "qwen3.5-397b-a17b-vl": "Qwen3.5-397B-A17B-VL",
    "qwen3.6-27b-vl": "Qwen3.6-27B-VL",
}

# 静态兜底模型表：agent-center 模型表为空时才用（codearts2api 同款口径），
# 避免用户以为上游有实际不存在的模型。
_STATIC_MODELS = ("glm-5.2", "glm-5.1", "deepseek-v4-flash", "qwen3-vl-235b")


def _base(p) -> str:
    """snap-access 域名：优先渠道配置里用户填的「渠道地址」，留空回落官方域名。"""
    return (p.base_url or "").rstrip("/") or SNAP_ACCESS_HOST


def _canonical_model(model_id: str) -> str:
    """对外小写别名 → v2 路由要的 InferHub 注册名。"""
    key = str(model_id or "").strip()
    return _MODEL_ALIASES.get(key.lower(), key)


def _rand_hex(n_bytes: int) -> str:
    return secrets.token_hex(n_bytes)


def _pkce() -> tuple[str, str]:
    """生成 PKCE code_verifier / code_challenge（S256）。code_verifier 刷新 token 时还要用。"""
    verifier = base64.urlsafe_b64encode(secrets.token_bytes(64)).decode("ascii").rstrip("=")
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")
    return verifier, challenge


# ==================== DPoP（RFC 9449）证明 JWT：ES256 + P-256 ====================
# oauth2/tokens 端点要求 DPoP 头（codearts2api dpop.go 同款）：header 带自身 EC 公钥
# JWK，payload 记 htm/htu/iat/jti；签名做低 S 归一化（jose 库默认低 S，服务端兼容性更好）。
# P-256 的阶 N 是曲线常量（RFC 5480 / SEC 2），不随 cryptography 版本变化。
_P256_ORDER = 0xFFFFFFFF00000000FFFFFFFFFFFFFFFFBCE6FAADA7179E84F3B9CAC2FC632551


def _dpop_proof(htu: str) -> str:
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature

    def _b64(raw: bytes) -> str:
        return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")

    key = ec.generate_private_key(ec.SECP256R1())
    pub = key.public_key().public_numbers()
    header = {
        "alg": "ES256",
        "typ": "dpop+jwt",
        "jwk": {
            "kty": "EC",
            "crv": "P-256",
            "x": _b64(pub.x.to_bytes(32, "big")),
            "y": _b64(pub.y.to_bytes(32, "big")),
        },
    }
    payload = {"htm": "POST", "htu": htu, "iat": int(time.time()), "jti": _rand_hex(16)}
    signing_input = (
        _b64(json.dumps(header, separators=(",", ":")).encode("utf-8"))
        + "."
        + _b64(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    )
    der_sig = key.sign(signing_input.encode("ascii"), ec.ECDSA(hashes.SHA256()))
    r, s = decode_dss_signature(der_sig)
    if s > _P256_ORDER >> 1:  # 低 S 归一化
        s = _P256_ORDER - s
    raw_sig = r.to_bytes(32, "big") + s.to_bytes(32, "big")
    return signing_input + "." + _b64(raw_sig)


# ==================== 华为云 SDK-HMAC-SHA256 请求签名 ====================
# 对齐 @huaweicloud/huaweicloud-sdk-core AKSKSigner（codearts2api signer.go 同款）：
#   - signed headers = 请求里全部头（小写排序），含 x-sdk-content-sha256 / host
#   - CanonicalURI 每段 percent-encode 且末尾补 "/"
#   - payload hash 取 X-Sdk-Content-Sha256 头；stringToSign = algo\ndate\nsha256(canonical)
# 只签我们传入的这些头；aiohttp/ProxyManager 运行时再加的传输头不在列表里，不影响签名。
def _sign_headers(method: str, url: str, headers: dict, body: bytes,
                  ak: str, sk: str, security_token: str) -> dict:
    """复制入参头，加华为云签名四件套，返回可直接发送的新头 dict。"""
    out = dict(headers)
    parts = urlsplit(url)
    x_date = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out["X-Sdk-Date"] = x_date
    out["Host"] = parts.netloc
    if security_token:
        out["X-Security-Token"] = security_token
    payload_hash = hashlib.sha256(body).hexdigest()
    out["X-Sdk-Content-Sha256"] = payload_hash

    # 大小写不敏感地归一头名（signedHeaders 列表用小写）
    lower_map: dict[str, str] = {}
    for name, value in out.items():
        lower_map.setdefault(name.lower(), str(value).strip())
    signed_names = sorted(lower_map)
    canonical_headers = "".join(f"{name}:{lower_map[name]}\n" for name in signed_names)
    signed_headers = ";".join(signed_names)

    path = parts.path or "/"
    canonical_uri = "/".join(quote(seg, safe="") for seg in path.split("/"))
    if not canonical_uri.endswith("/"):
        canonical_uri += "/"

    canonical_query = ""
    if parts.query:
        pairs = sorted(
            (kv.split("=", 1) + [""])[:2] if "=" in kv else (kv, "")
            for kv in parts.query.split("&") if kv
        )
        canonical_query = "&".join(
            quote(k, safe="") + "=" + quote(v, safe="") for k, v in pairs
        )

    canonical_request = "\n".join([
        method.upper(),
        canonical_uri,
        canonical_query,
        canonical_headers,
        signed_headers,
        payload_hash,
    ])
    string_to_sign = "\n".join([
        "SDK-HMAC-SHA256",
        x_date,
        hashlib.sha256(canonical_request.encode("utf-8")).hexdigest(),
    ])
    signature = hmac.new(
        sk.encode("utf-8"), string_to_sign.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    out["Authorization"] = (
        f"SDK-HMAC-SHA256 Access={ak}, "
        f"SignedHeaders={signed_headers}, Signature={signature}"
    )
    return out


# ==================== token 响应归一化 ====================
def _rfc3339_to_ms(text: str) -> int:
    """RFC3339（Z / 带时区偏移）→ epoch 毫秒；解析失败返回 0（按「无过期时间」处理）。"""
    try:
        dt = datetime.fromisoformat(str(text).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp() * 1000)
    except (ValueError, TypeError):
        return 0


def _normalize_token_fields(tok: dict) -> dict:
    """oauth2/tokens / ticket 响应 → 账号字段窄写 dict。

    兼容两种凭证形态：新通道 ``credentials{access_key_id,...}`` 与旧 ticket 通道
    ``credential{access, secret, securitytoken, expires_at}``。refresh 刷新响应可能
    不回 user_id/user_name/refresh_token，缺的键不写（调用方 setdefault 兜）。
    """
    creds = tok.get("credentials") or {}
    legacy = tok.get("credential") or {}
    ak = creds.get("access_key_id") or legacy.get("access") or ""
    sk = creds.get("secret_access_key") or legacy.get("secret") or ""
    token = creds.get("security_token") or legacy.get("securitytoken") or ""
    expiration = creds.get("expiration") or legacy.get("expires_at") or ""
    if not token:
        raise ValueError(
            f"CodeArts 响应缺凭证: {json.dumps(tok, ensure_ascii=False)[:200]}")
    fields = {
        "access_key_id": ak,
        "secret_access_key": sk,
        "security_token": token,
        "security_token_expires_at_ms": _rfc3339_to_ms(expiration),
    }
    for key in ("user_id", "user_name", "domain_id", "refresh_token"):
        if tok.get(key):
            fields[key] = tok[key]
    return fields


async def _exchange_token(p, form: dict) -> dict:
    """POST sts /v1/oauth2/tokens（form + DPoP）→ 归一化账号字段。

    authorization_code / refresh_token 两种 grant 共用；code_verifier 必带。
    """
    url = STS_HOST + EP_OAUTH_TOKENS
    headers = {
        "Content-Type": "application/x-www-form-urlencoded",
        "DPoP": _dpop_proof(url),
    }
    try:
        async with p._make_session() as session:
            async with session.post(url, headers=headers, data=form) as response:
                text = await response.text()
                if response.status >= 400:
                    logger.warning(f"[codearts] token exchange failed: "
                                   f"HTTP {response.status} {text[:200]}")
                    raise HTTPException(
                        status_code=502,
                        detail=f"CodeArts 换取凭证失败: HTTP {response.status} {text[:200]}")
                tok = json.loads(text)
    except json.JSONDecodeError as exc:
        raise HTTPException(status_code=502, detail=f"CodeArts token 响应非 JSON") from exc
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001 - 网络层异常归一成 502，带类型便于排查
        raise HTTPException(
            status_code=502,
            detail=f"CodeArts token 端点连接失败: {type(exc).__name__}: {exc}") from exc
    try:
        return _normalize_token_fields(tok)
    except ValueError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


async def _refresh_credentials(p, refresh_token: str, code_verifier: str) -> dict:
    """用 refresh_token 换新 STS 凭证（带登录时的 PKCE verifier，codearts2api 同款）。"""
    return await _exchange_token(p, {
        "client_id": CLIENT_ID,
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
        "code_verifier": code_verifier,
    })


def _credentials_ready(p) -> bool:
    return bool(
        getattr(p, "access_key_id", "")
        and getattr(p, "secret_access_key", "")
        and getattr(p, "security_token", ""))


def _credentials_expiring(p) -> bool:
    """凭证已过期或进入刷新余量窗口。无过期时间视为不过期（交请求 401 分支兜底）。"""
    expires_ms = int(getattr(p, "security_token_expires_at_ms", 0) or 0)
    if not expires_ms:
        return False
    return time.time() * 1000 >= expires_ms - REFRESH_SKEW_MS


def _apply_fields(p, fields: dict) -> None:
    """刷新出的字段就地写回实例（persist_account_fields 只写 hasattr 的属性，
    池内同名账号的其它实例也靠它同步——账号字段在 __init__ 已挂过，这里必命中）。"""
    for key, value in fields.items():
        if hasattr(p, key):
            setattr(p, key, value)


async def _ensure_token(p, force: bool = False) -> None:
    """凭证就绪保障：缺/过期/临过期（或 force）时用 refresh_token 自愈刷新并落库。

    只做内存判断，不发探测网络（省一次签名往返；漏判的真过期由聊天请求的
    401/403 分支强制刷新兜住）。刷新出的字段窄写回账号，进程重启不丢。
    """
    if not force and _credentials_ready(p) and not _credentials_expiring(p):
        return
    refresh_token = getattr(p, "refresh_token", "") or ""
    code_verifier = getattr(p, "code_verifier", "") or ""
    if not refresh_token or not code_verifier:
        if _credentials_ready(p) and not force:
            # 无 refresh_token 但有凭证：先跑，真过期时上游 401 给明确报错
            return
        raise HTTPException(
            status_code=400,
            detail="CodeArts 账号缺少 refresh_token / code_verifier，"
                   "请在账号页点「网页登录授权」重新登录")
    fields = await _refresh_credentials(p, refresh_token, code_verifier)
    # STS 轮换通常不换 refresh_token；上游不回传时沿用旧值
    fields.setdefault("refresh_token", refresh_token)
    fields.setdefault("code_verifier", code_verifier)
    _apply_fields(p, fields)
    await p.persist_account_fields(fields)


async def _signed_json(p, method: str, url: str, *, body: dict | None = None,
                       agent_center: bool = False) -> dict:
    """带 AK/SK 签名的 JSON 请求（agent-center 管理接口用）。返回解析后的 JSON。"""
    await _ensure_token(p)
    raw = (json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
           if body else b"")
    headers = {"Content-Type": "application/json", "X-Language": "zh-cn"}
    if agent_center:
        headers["Agent-Type"] = "AgentCenter"
    headers = _sign_headers(
        method, url, headers, raw,
        getattr(p, "access_key_id", ""), getattr(p, "secret_access_key", ""),
        getattr(p, "security_token", ""))
    try:
        async with p._make_session() as session:
            async with session.request(method, url, headers=headers, data=raw or None) as response:
                text = await response.text()
                if response.status >= 400:
                    logger.warning(f"[codearts] {method} {urlsplit(url).path} failed: "
                                   f"HTTP {response.status} {text[:200]}")
                    p._raise_upstream_error({"code": response.status, "message": text[:300]})
                return json.loads(text)
    except json.JSONDecodeError as exc:
        raise HTTPException(
            status_code=502,
            detail=f"CodeArts 响应非 JSON ({urlsplit(url).path}): {text[:200]}") from exc


def _content_to_text(content) -> str:
    """OpenAI content（string / 分片数组）→ 纯文本。上游只吃纯文本 body。"""
    if content is None or content == "":
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and item.get("type") in ("text", "input_text", "output_text"):
                parts.append(str(item.get("text") or ""))
            # image_url / image 等 non-text 分片：上游 v1/v2 无多模态入口，丢弃
        return "\n".join(p for p in parts if p)
    return str(content)


def _sse_kwargs(kwargs: dict) -> dict:
    """把主链路的日志回调透传给 send_sse_request（渠道请求逐条记录依赖这些）。"""
    return {k: kwargs.get(k) for k in (
        "response_headers_callback",
        "router_request_headers_callback",
        "router_request_body_callback",
        "router_request_path_callback",
        "router_response_body_callback",
    )}


class CodeArtsChannel:
    """华为云 CodeArts Agent —— 浏览器授权换 STS 临时凭证，AK/SK 签名直连盘古引擎。

    授权（ticket 轮询承载到框架 device_code 流）+ refresh_auth 定时续期 + agent-center
    动态模型列表 + v2 OpenAI 兼容聊天；聊天只写 stream_chat，非流式由框架聚合。
    """

    # STS 凭证过期可自愈（refresh_token 刷新）；每日 10:00 主动续期。
    SUPPORTS_TOKEN_AUTO_REFRESH = True
    SCHEDULED_REFRESH = True
    # v2 路由接受完整 OpenAI messages，多轮整批发。
    SUPPORTS_MULTI_MESSAGES = True
    # 上游无原生 function calling（codearts2api 也是提示词注入模拟）：工具说明进
    # system、历史轮文本化、模型吐的 ```tool_function 围栏解析，全由框架负责。
    TOOLS_AS_PROMPT = True
    # snap-access 官方域名内置，渠道地址留空也能跑（留作反代/换区域覆盖）。
    REQUIRES_BASE_URL = False
    # 运行时要读写的账号字段（account_schema 声明的字段自动并入，这里再显式列全，
    # 明确字段面）。
    ACCOUNT_FIELDS = (
        "user_id", "user_name", "domain_id",
        "refresh_token", "code_verifier",
        "access_key_id", "secret_access_key",
        "security_token", "security_token_expires_at_ms",
    )

    # ==================== 前端字段声明 ====================
    @staticmethod
    def account_schema() -> dict:
        return {
            "display_name": "华为云 CodeArts Agent",
            "add_methods": ["manual_form", "device_code"],
            "fields": [
                {"key": "user_name", "label": "华为云账号名", "type": "text",
                 "help_text": "网页登录授权完成后自动回填。", "section": "账号"},
                {"key": "refresh_token", "label": "Refresh Token", "type": "password",
                 "secret": True, "help_text": "网页登录授权完成后自动回填。", "section": "凭据"},
                {"key": "code_verifier", "label": "PKCE Code Verifier", "type": "password",
                 "secret": True, "help_text": "刷新凭证必需，随授权自动回填，勿手改。", "section": "凭据"},
                {"key": "access_key_id", "label": "Access Key ID", "type": "password",
                 "secret": True, "help_text": "STS 临时 AK，自动续期。", "section": "凭据"},
                {"key": "secret_access_key", "label": "Secret Access Key", "type": "password",
                 "secret": True, "help_text": "STS 临时 SK，自动续期。", "section": "凭据"},
                {"key": "security_token", "label": "Security Token", "type": "password",
                 "secret": True, "help_text": "STS 临时 token（约 1 小时），自动续期。", "section": "凭据"},
            ],
            "auth_start": {
                "enabled": True,
                "mode": "device_code",
                "label": "网页登录授权",
                "description": (
                    "打开华为云登录页完成授权（需已开通 CodeArts Agent / 盘古助手），"
                    "服务端自动轮询换取凭证，无需本机回调。"
                ),
            },
            "add_guidance": "推荐「网页登录授权」；也可粘贴已有 refresh_token + code_verifier 手动建号。",
            "metadata_badges": ["user_name"],
        }

    # ==================== 网页登录授权（ticket 轮询 → 框架 device_code 流） ====================
    @staticmethod
    async def begin_device_flow(p) -> dict:
        """启动授权：生成 ticket/PKCE，拼 authorize 链接。必须无网络、无副作用。

        CodeArts authorize 只回调 127.0.0.1:{port}（桌面客户端模型），服务器没有可达
        回调，故 port=0 并依赖 ticket 轮询通道拿凭证（codearts2api 服务器模式同款）。
        """
        ticket_id = _rand_hex(16)
        ticket_secret = _rand_hex(16)
        verifier, challenge = _pkce()
        query = urlencode({
            "theme": "dark",
            "locale": "zh-cn",
            "uri_scheme": CLIENT_ID,
            "client_id": CLIENT_ID,
            "port": 0,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "ticket_id": ticket_id,
            "plugin-name": PLUGIN_NAME,
            "plugin-version": PLUGIN_VERSION,
        })
        auth_url = f"{PORTAL_HOST}/authorize?{query}"
        return {
            "task_type": "device_code",
            "auth_url": auth_url,
            "user_code": "无需输入码，浏览器登录即可",
            "verification_uri": auth_url,
            "expires_in": 300,
            "interval": 3,
            "poll_params": {
                "ticket_id": ticket_id,
                "secret": ticket_secret,
                "code_verifier": verifier,
            },
        }

    @staticmethod
    async def poll_device_flow(p, poll_params: dict) -> dict:
        """单步轮询 snap-manager ticket：登录完成前 pending，完成即落号。

        中央扫描器按 interval 反复调用；非 200 / 网络抖动 / JSON 解析失败一律
        pending 交扫描器重试（对齐 device_auth 样例的容错惯例）。
        """
        ticket_id = poll_params.get("ticket_id", "")
        ticket_secret = poll_params.get("secret", "")
        url = (f"{_base(p)}{EP_LOGIN_TICKET}?"
               + urlencode({"ticket_id": ticket_id, "secret": ticket_secret}))
        headers = {"plugin-name": PLUGIN_NAME, "plugin-version": PLUGIN_VERSION}
        try:
            async with p._make_session() as session:
                async with session.get(url, headers=headers) as response:
                    text = await response.text()
                    if response.status >= 400:
                        # 未完成登录时上游可能暂回非 200，等下一轮
                        return {"status": "pending"}
                    tok = json.loads(text)
        except Exception as exc:  # noqa: BLE001 - 网络抖动按 pending，交扫描器重试
            logger.debug(f"[codearts] ticket poll pending ({type(exc).__name__}: {exc})")
            return {"status": "pending"}
        if not isinstance(tok, dict) or not tok.get("user_name"):
            if isinstance(tok, dict) and tok.get("error"):
                # 上游显式报错（如 ticket 过期）才终止；其余一律 pending 等下一轮
                return {"status": "error", "error": str(tok.get("error"))}
            return {"status": "pending"}
        try:
            fields = _normalize_token_fields(tok)
        except ValueError as exc:
            return {"status": "error", "error": str(exc)}
        # code_verifier 不在 ticket 响应里，从 poll_params 透传（刷新凭证必需）
        fields["code_verifier"] = poll_params.get("code_verifier", "")
        return {"status": "authorized", "account_data": fields}

    # ==================== 凭证续期 ====================
    @staticmethod
    async def refresh_auth(p, account: dict, cfg: dict | None = None) -> dict:
        """账号页「刷新授权」与每日定时刷新：refresh_token 换新 STS 凭证。

        返回窄写字段由 admin 统一落库；code_verifier 用登录时的原值。
        """
        refresh_token = account.get("refresh_token") or getattr(p, "refresh_token", "") or ""
        code_verifier = account.get("code_verifier") or getattr(p, "code_verifier", "") or ""
        if not refresh_token or not code_verifier:
            raise HTTPException(
                status_code=400,
                detail="缺少 refresh_token / code_verifier，请重新网页登录授权")
        fields = await _refresh_credentials(p, refresh_token, code_verifier)
        fields.setdefault("refresh_token", refresh_token)
        fields.setdefault("code_verifier", code_verifier)
        return fields

    # ==================== 认证判定 ====================
    @staticmethod
    def is_init(p) -> bool:
        return _credentials_ready(p)

    @staticmethod
    async def init_auth(p, is_check: bool = False) -> bool:
        await _ensure_token(p)
        if is_check:
            return await CodeArtsChannel.check_auth(p)
        return True

    @staticmethod
    async def check_auth(p) -> bool:
        """轻量实测：签名打一发 agent-center（limit=1），能过即登录态有效。"""
        if not _credentials_ready(p):
            return False
        try:
            await _signed_json(p, "GET", f"{_base(p)}{EP_AGENT_LIST}?offset=0&limit=1",
                               agent_center=True)
            return True
        except HTTPException as exc:
            logger.warning(f"[codearts] check_auth failed: {exc.status_code} "
                           f"{str(exc.detail)[:150]}")
            return False

    @staticmethod
    async def health_check(p) -> bool:
        if not _credentials_ready(p):
            return False
        await _ensure_token(p)
        return _credentials_ready(p)

    # ==================== 模型列表 ====================
    @staticmethod
    async def fetch_models(p) -> list[dict]:
        """agent-center 链路：useragents 找默认 CodeAgent → detail 的 gpts.models。

        codearts2api 同款两级跳；返回上游精确 model_name（v2 聊天按 InferHub 注册名
        区分大小写，直接透传即对齐）。响应里 models 为空才回退静态表。
        """
        agents_resp = await _signed_json(
            p, "GET", f"{_base(p)}{EP_AGENT_LIST}?offset=0&limit=100", agent_center=True)
        agents = agents_resp.get("agents") or []
        if not agents:
            p._raise_upstream_error({"message": "agent-center 未返回任何 agent"})
        agent_id = ""
        for agent in agents:
            if agent.get("is_primary_agent"):
                agent_id = agent.get("agent_id") or ""
                break
        agent_id = agent_id or (agents[0].get("agent_id") or "")
        if not agent_id:
            p._raise_upstream_error({"message": "agent-center 响应缺 agent_id"})
        detail = await _signed_json(
            p, "GET", f"{_base(p)}{EP_AGENT_DETAIL}?{urlencode({'agent_id': agent_id})}",
            agent_center=True)
        raw_models = ((detail.get("gpts") or {}).get("models")) or []
        models: list[dict] = []
        seen: set[str] = set()
        for m in raw_models:
            mid = m.get("model_name") or m.get("model_alias") or ""
            if not mid or mid in seen:
                continue
            seen.add(mid)
            params = m.get("model_parameters") or {}
            models.append({
                "id": mid,
                "upstream_id": mid,
                "name": m.get("model_alias") or mid,
                "owned_by": p.PROVIDER_NAME,
                "created": int(time.time()),
                "object": "model",
                "metadata": {
                    "context_window": params.get("context_window") or 0,
                    "max_tokens": params.get("max_tokens") or 0,
                },
                "raw": m,
            })
        if not models:
            for mid in _STATIC_MODELS:
                models.append({
                    "id": mid, "upstream_id": mid, "name": mid,
                    "owned_by": p.PROVIDER_NAME, "created": int(time.time()),
                    "object": "model", "metadata": {}, "raw": {},
                })
            logger.warning(f"[codearts] agent-center 模型表为空，回退静态表 {len(models)} 项")
        logger.info(f"[codearts] {getattr(p, 'user_name', '') or p.username} "
                    f"获取到 {len(models)} 个模型")
        return models

    # ==================== 聊天（只写流式，非流式由框架聚合） ====================
    @staticmethod
    async def stream_chat(p, model_id, messages, **kwargs):
        """POST /api/v2/chat/completions（OpenAI 兼容 + AK/SK 签名），SSE 统一帧 yield。

        帧解析覆盖三种形态（逆向实测，见模块 docstring）：
        1. OpenAI chunk：choices[].delta.{content, reasoning_content} / finish_reason / usage；
        2. CodeArts 原生 text 快照：{"text": "<累计全文>"} —— 替换语义，与已发内容差分；
        3. 终态：{"output":[{type:"output_text",text}]} / {"text":"[DONE]","error_code":"0"}。
        401/403 时强制刷新凭证重试一次。
        """
        await _ensure_token(p)
        url = f"{_base(p)}{EP_CHAT_V2}"

        # TOOLS_AS_PROMPT=True：工具说明进 system、历史轮 tool_calls/tool 结果文本化，
        # 均由 prepare_provider_messages 完成。
        tools = kwargs.get("tools") or []
        tools_prompt = p.build_tools_prompt(tools) if tools else ""
        payload = {
            "model": _canonical_model(model_id),
            "stream": True,
            # 上游只认 role/content 纯文本（多模态分片与扩展字段拍平成文本，
            # 避免把 list/dict 原样序列化进 body 被 APIG 拒）
            "messages": [
                {"role": m.get("role") or "user", "content": _content_to_text(m.get("content"))}
                for m in p.prepare_provider_messages(messages, tools_prompt)
            ],
        }
        send_data = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")

        retried = False
        while True:
            headers = {
                "Content-Type": "application/json",
                "Accept": "text/event-stream",
                "x-auth-token": getattr(p, "security_token", ""),
                "x-snap-traceid": f"{time.time_ns():x}{secrets.token_hex(4)}",
                "X-Language": "zh-cn",
                "app-id": APP_ID,
                "is_confidential": "false",
            }
            headers = _sign_headers(
                "POST", url, headers, send_data,
                getattr(p, "access_key_id", ""), getattr(p, "secret_access_key", ""),
                getattr(p, "security_token", ""))
            try:
                first = True
                snapshot = [""]  # 原生 text 快照帧的已发累计（闭包内可变引用，差分用）
                async for event in p.send_sse_request(
                        "POST", url, headers, data=send_data, **_sse_kwargs(kwargs)):
                    if first:
                        yield {}  # 首帧空字典：通知主链路上游已接通
                        first = False
                    if not isinstance(event, str) or not event.strip():
                        continue
                    for frame in _parse_sse_event(p, event, snapshot):
                        if frame:
                            yield frame
                return
            except HTTPException as exc:
                # 只在尚未向客户端发出任何帧时重试（首个事件前 401/403 只可能是
                # 初始握手被拒），已发过内容再重试会造成客户端收到重复正文。
                if exc.status_code in (401, 403) and not retried and first:
                    retried = True
                    logger.info(f"[codearts] {p.username} 聊天 401/403，强制刷新凭证重试一次")
                    await _ensure_token(p, force=True)
                    continue
                raise

    # ==================== 生命周期 ====================
    @staticmethod
    async def close(p):
        """无自有资源（session 由框架管理），保留钩子面。"""
        return None


def _parse_sse_event(p, event: str, snapshot: list) -> list[dict]:
    """单个 SSE 事件文本 → 统一帧列表（同步解析，纯转换）。

    snapshot 是单元素 list（可变引用），记录原生 text 快照帧已发出的累计正文，
    用于把「替换语义」的全文快照差分成增量。业务错误经 p._raise_upstream_error 抛
    HTTPException（对齐框架错误归一，冻结/重试由框架接管）。
    """
    frames: list[dict] = []
    for line in event.splitlines():
        stripped = line.strip()
        if not stripped.startswith("data:"):
            continue  # event: 行 / 注释行 / 空行都不承载内容
        text = stripped[5:].strip()
        if not text:
            continue
        if text == "[DONE]":
            frames.append({"done": True})
            continue
        try:
            payload = json.loads(text)
        except json.JSONDecodeError:
            logger.debug(f"[codearts] 丢弃无法解析的 SSE 行: {text[:120]}")
            continue
        if not isinstance(payload, dict):
            continue

        # 上游业务错误：{"text":"[DONE]","error_code":"ChatAgent.x","error_msg":"..."}
        err_code = str(payload.get("error_code") or payload.get("code") or "")
        if err_code and err_code != "0":
            p._raise_upstream_error({
                "code": err_code,
                "message": (payload.get("error_msg") or payload.get("message")
                            or "CodeArts 上游错误"),
            })

        # 1) OpenAI chunk：choices[].delta / finish_reason / usage
        # choices 可能是空数组（纯 usage 终帧 {"choices":[],"usage":{...}}），必须整分支处理
        choices = payload.get("choices")
        if isinstance(choices, list):
            for choice in choices:
                if not isinstance(choice, dict):
                    continue
                delta = choice.get("delta") or {}
                content = thinking = ""
                if isinstance(delta, dict):
                    content = delta.get("content") or ""
                    thinking = delta.get("reasoning_content") or delta.get("reasoning") or ""
                if content or thinking:
                    frames.append({"content": content, "thinking": thinking, "tool_calls": []})
                finish = choice.get("finish_reason") or ""
                if finish:
                    frames.append({"content": "", "thinking": "", "tool_calls": [],
                                   "finish_reason": str(finish)})
            usage = payload.get("usage")
            if isinstance(usage, dict):
                frames.append({"usage": usage})
            continue

        # 2) CodeArts 原生 text 快照帧（替换语义）：与已发累计差分出增量
        text_field = payload.get("text")
        if isinstance(text_field, str) and text_field:
            if text_field == "[DONE]":
                # 终止信号帧 {"text":"[DONE]","error_code":"0",...}
                frames.append({"done": True})
                continue
            prev = snapshot[0]
            if text_field.startswith(prev) and len(text_field) >= len(prev):
                delta_text = text_field[len(prev):]
                snapshot[0] = text_field
                if delta_text:
                    frames.append({"content": delta_text, "thinking": "", "tool_calls": []})
            else:
                # 快照回退（上游重写正文）：整段重发
                snapshot[0] = text_field
                frames.append({"content": text_field, "thinking": "", "tool_calls": []})
            # 快照帧顶层直接带 token 统计（累计值，最后一帧即终值）
            prompt_tokens = payload.get("prompt_tokens")
            completion_tokens = payload.get("completion_tokens")
            if isinstance(prompt_tokens, int) or isinstance(completion_tokens, int):
                frames.append({"usage": {"prompt_tokens": prompt_tokens or 0,
                                         "completion_tokens": completion_tokens or 0}})
            continue

        # 3) 终态 output 数组：[{type:"output_text",text}] —— 只补没发过的差分
        output = payload.get("output")
        if isinstance(output, list) and output:
            full = "".join(item.get("text", "") for item in output
                            if isinstance(item, dict) and item.get("type") == "output_text")
            if full and full != snapshot[0]:
                delta_text = full[len(snapshot[0]):] if full.startswith(snapshot[0]) else full
                snapshot[0] = full
                if delta_text:
                    frames.append({"content": delta_text, "thinking": "", "tool_calls": []})
            continue

        # 4) 顶层 delta 形态（部分帧把增量直接放 payload.delta）
        delta = payload.get("delta")
        if isinstance(delta, dict):
            content = delta.get("content") or ""
            thinking = delta.get("reasoning_content") or delta.get("reasoning") or ""
            if content or thinking:
                frames.append({"content": content, "thinking": thinking, "tool_calls": []})
            continue
    return frames
