# -*- coding: utf-8 -*-
"""
EaiChat（天翼云 EAI Chat）代码渠道样例 —— spec 类写法 (v2)

【抓包 + 逆向结论（2025）】  本次从 eaichat.ctyun.cn 的 app.37bbce61.js 逐字核对：
------------------------------------------------------------------------
1. 聊天接口是 v3，不是 v2：
     POST https://eaichat.ctyun.cn/ai/portal/wenc/v3/openai/chat/completions
   历史 / 删除仍是 v2：
     GET  .../ai/portal/wenc/v2/openai/chat/history?conversation_type=all&page=0&size=10
     GET  .../ai/portal/wenc/v2/openai/chat/removeConversation?conversationId=xxx

2. 请求体结构（聊天）必须用 EAI 字段，不是标准 OpenAI：
     key_model / messages[].verify_id / messages[].ref
     tenantId / conversation_id / client_retry / web_search / enable_thinking

3. 每个请求必须带 Web-Signature / Web-Random / Web-Timestamp 三个签名头。
   签名串 c 的精确拼法（与前端 function L 完全一致）：

       params = 把 query 参数按 key 排序后拼成 k1=v1&k2=v2
                （只保留 value 非 undefined/null 的项；空则为 ""）
       body   = JSON.stringify(data) 的 MD5（小写 hex）；无 body 则为 ""
       front  = (params ? params : "")
                + (params && body ? "&" : "")
                + (body ? body : "")              # 即 (params ? params+"&" : "") + body，或单独取非空者
       c      = (front ? front+"&" : "") + sk + "&" + timestamp + "&" random
       sign   = SHA256(c).hexdigest()             # 小写 hex 64 位

   - timestamp = Date.now() 13 位毫秒，字符串
   - random    = T(8)：从
       ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789
       取 8 次 (crypto 随机字节 % 62) 拼接

4. sk 的来源（这才是之前代码 403 的根因）：
     sk 不是固定常量，也不是 localStorage["clientKey"]！
     sk = AES-ECB-Decrypt( sessionKey,  clientKey )
          其中：
          - clientKey  = 本端随机生成的 16 位可打印 ASCII（前端 R(16)，
                         落 localStorage["clientKey"]，长期复用）
          - sessionKey = 登录握手时服务端用 clientKey 的 RSA 公钥加密下发的密文
                          （AES 密文 base64），缓存于 localStorage["skcache"]

5. 登录握手（拿到 sessionKey）：
     GET  https://gwyilian.ctyun.cn/server/eaiSysInfo   → 拿 ssopk / ssopkid
     POST https://eaichat.ctyun.cn/sso/login/v2/iam/ticketAuthorize
          FormData:
            ticket        = 天翼云 SSO ticket（你的现有登录流程已经能拿到，存 Redis）
            clientKey     = RSA(clientKey, ssopk).hex()   # PKCS1-V1_5，输出 hex
            clientKeyId   = ssopkid
          返回 data.data.sessionKey → AES-ECB 解出 sk

6. 附加固定头（签名拦截器 S 里硬编码）：
     x-client-trace-id = UUID
     YL-Main-Version    = 202060305
     YL-Product-Id      = 5
------------------------------------------------------------------------
用法：管理端「添加渠道」→ 选「代码渠道」→「源码」Tab 全选替换成本文件内容 → 保存；
     再加账号实例（用户名 = 天翼云账号，密码 = 天翼云密码）。
     ticket / token / ssid / clientKey / sk 自动落 Redis，失效自愈，不需要重启。
"""

import base64
import hashlib
import json
import os
import random
import string
import time
import uuid

from Crypto.Cipher import AES
from Crypto.PublicKey import RSA
from Crypto.Cipher import PKCS1_v1_5

try:
    from .. import logger  # 框架 logger，按你的实际 import 调整
except Exception:  # noqa: BLE001
    import logging
    logger = logging.getLogger("eaichat")

_BASE = "https://eaichat.ctyun.cn"
_SYSINFO = "https://gwyilian.ctyun.cn/server/eaiSysInfo"

# Redis key 前缀，与你的框架保持一致
_RK = "model-api:{cid}:{username}"

# 模型映射：对外模型名 -> 天翼 EAI key_model
_MODEL_MAP = {
    "deepseek-v3": "deepseek-v3",
    "deepseek-r1": "deepseek-r1",
    "doubao-pro": "doubao-pro-32k",
    # 按需补充
}


class EaiChatSpec:
    """spec 类：只写要改的钩子；没写的回落 CustomProvider 配置驱动实现。"""

    # ---------- 工具：本端随机串 ----------
    @staticmethod
    def _rand_ascii(n=16):
        """对应前端 R(n)：可打印 ASCII（32..126），长度 n。用于 clientKey。"""
        return "".join(chr(random.randint(32, 126)) for _ in range(n))

    @staticmethod
    def _rand_token(n=8):
        """对应前端 T(n)：从 62 字符表取 n 位，crypto 等价随机。用于 Web-Random。"""
        table = string.ascii_uppercase + string.ascii_lowercase + string.digits
        return "".join(random.choice(table) for _ in range(n))

    # ---------- 工具：MD5 / SHA256 ----------
    @staticmethod
    def _md5_hex(s: str) -> str:
        return hashlib.md5(s.encode("utf-8")).hexdigest()

    @staticmethod
    def _sha256_hex(s: str) -> str:
        return hashlib.sha256(s.encode("utf-8")).hexdigest()

    @staticmethod
    def _dumps(obj) -> str:
        """
        等价 JS 原生 JSON.stringify：紧凑（逗号/冒号后无空格）、不转义非 ASCII。
        关键：签名 MD5 的输入与实际发送的 body 必须字节一致，否则服务端校验失败。
        """
        return json.dumps(obj, separators=(",", ":"), ensure_ascii=False)

    # ---------- 工具：AES-ECB 解密（拿 sk）----------
    @staticmethod
    def _aes_ecb_decrypt(cipher_b64: str, key_str: str) -> str:
        """对应前端 Sr(e,t)：AES-ECB，key = UTF8(clientKey)，密文 base64。"""
        key = key_str.encode("utf-8")          # 16 字节（clientKey 长度 16）
        ct = base64.b64decode(cipher_b64)
        # forge 的 AES-ECB 默认带 PKCS7 padding；先尝试标准去 padding，
        # 失败（padding 不规范）则退回 forge 的 toString('utf8') 语义：
        # 直接按 utf8 解，忽略尾部非法字节。
        try:
            cipher = AES.new(key, AES.MODE_ECB)
            pt = cipher.decrypt(ct)
            # 标准 PKCS7 unpad
            pad_len = pt[-1]
            if 1 <= pad_len <= 16 and pt[-pad_len:] == bytes([pad_len]) * pad_len:
                pt = pt[:-pad_len]
            return pt.decode("utf-8")
        except Exception:  # noqa: BLE001
            # 回退：与 forge toString('utf8') 一致，忽略非法字节
            cipher = AES.new(key, AES.MODE_ECB)
            pt = cipher.decrypt(ct)
            return pt.rstrip(b"\x00").decode("utf-8", "ignore")

    # ---------- 工具：RSA 加密 clientKey（登录握手）----------
    @staticmethod
    def _rsa_encrypt_hex(plain: str, pub_pem_body: str) -> str:
        """对应前端 Gt(e,t)：RSAES-PKCS1-V1_5，公钥是裸 base64 体，输出 hex。"""
        pem = "-----BEGIN PUBLIC KEY-----\n{}\n-----END PUBLIC KEY-----".format(pub_pem_body)
        pub = RSA.import_key(pem)
        cipher = PKCS1_v1_5.new(pub)
        enc = cipher.encrypt(plain.encode("utf-8"))
        return enc.hex()

    # ---------- 签名（与前端 function L 逐字一致）----------
    @staticmethod
    def _sign(params: dict, sk: str, data) -> dict:
        """
        params: query 参数 dict（可为空）
        data  : 请求体（dict/None）
        sk    : 解密得到的真实 sk
        返回 {sign, random, timestamp}
        """
        # 1) params 串
        items = []
        for k, v in (params or {}).items():
            if v is None:
                continue
            items.append((str(k), "" if v is None else str(v)))
        items.sort(key=lambda kv: kv[0])
        params_str = "&".join(f"{k}={v}" for k, v in items)

        # 2) body 的 md5
        body_md5 = ""
        if data is not None:
            if isinstance(data, str):
                s = data
            else:
                s = EaiChatSpec._dumps(data)
            body_md5 = EaiChatSpec._md5_hex(s)

        # 3) front = params (& body_md5)，空者单独取
        if params_str and body_md5:
            front = params_str + "&" + body_md5
        elif params_str:
            front = params_str
        else:
            front = body_md5  # 可能为 ""

        # 4) 拼最终签名串
        timestamp = str(int(time.time() * 1000))
        rand = EaiChatSpec._rand_token(8)
        c = ("{}&".format(front) if front else "") + "{}&{}&{}".format(sk, timestamp, rand)
        sign = EaiChatSpec._sha256_hex(c)
        return {"sign": sign, "random": rand, "timestamp": timestamp}

    # ---------- 组装带签名的请求头 ----------
    @staticmethod
    def _build_headers(p, method, path, params, data, sk):
        headers = {
            "x-client-trace-id": str(uuid.uuid4()),
            "YL-Main-Version": "202060305",
            "YL-Product-Id": "5",
        }
        if data is not None:
            headers["Content-Type"] = "application/json"
        if sk:
            s = EaiChatSpec._sign(params, sk, data)
            headers["Web-Signature"] = s["sign"]
            headers["Web-Random"] = s["random"]
            headers["Web-Timestamp"] = s["timestamp"]
        return headers

    # ---------- Redis 读写小封装（按你的框架调整 p.kv / p.redis）----------
    @staticmethod
    def _rk(p, suffix):
        username = getattr(p, "username", "") or ""
        cid = getattr(p, "channel_id", "") or getattr(p, "id", "") or ""
        return _RK.format(cid=cid, username=username) + f":{suffix}"

    # ---------- sk 获取 / 自愈 ----------
    @staticmethod
    def _get_sk(p):
        """返回真实 sk；没有则触发一次握手。"""
        kv = getattr(p, "kv", None) or getattr(p, "redis", None)
        sk = kv.get(EaiChatSpec._rk(p, "sk")) if kv else None
        if sk:
            return sk
        return EaiChatSpec._handshake(p)

    @staticmethod
    def _get_client_key(p):
        kv = getattr(p, "kv", None) or getattr(p, "redis", None)
        ck = kv.get(EaiChatSpec._rk(p, "clientKey")) if kv else None
        if not ck:
            ck = EaiChatSpec._rand_ascii(16)
            if kv:
                kv.set(EaiChatSpec._rk(p, "clientKey"), ck)
        return ck

    @staticmethod
    def _handshake(p):
        """
        用已有的 ticket（你现有登录流程拿到、存 Redis）去换 sessionKey，再解出 sk。
        ticket 拿不到时，调你现有的登录方法刷新一次。
        """
        kv = getattr(p, "kv", None) or getattr(p, "redis", None)
        client_key = EaiChatSpec._get_client_key(p)

        # 1) 取 ssopk / ssopkid
        sysinfo = p.request("GET", _SYSINFO, params={}, headers={}, timeout=15)
        # 兼容 p.request 返回 dict 或对象
        si = sysinfo.get("data", sysinfo) if isinstance(sysinfo, dict) else getattr(sysinfo, "data", None)
        ssopk = (si or {}).get("ssopk")
        ssopkid = (si or {}).get("ssopkid")

        # 2) 取 ticket（你现有的登录流程已经写入 Redis）
        ticket = kv.get(EaiChatSpec._rk(p, "ticket")) if kv else None
        if not ticket:
            # 调你自己的登录方法把 ticket 刷进来（按你的实现改名）
            EaiChatSpec._login_for_ticket(p)
            ticket = kv.get(EaiChatSpec._rk(p, "ticket"))

        rsa_client_key = EaiChatSpec._rsa_encrypt_hex(client_key, ssopk)

        # 3) ticketAuthorize：FormData 形态提交
        form = {"ticket": ticket, "clientKey": rsa_client_key, "clientKeyId": ssopkid}
        # 注意：前端用 FormData（multipart）；也可试 application/x-www-form-urlencoded
        headers = {
            "x-client-trace-id": str(uuid.uuid4()),
            "YL-Main-Version": "202060305",
            "YL-Product-Id": "5",
        }
        resp = p.request("POST", f"{_BASE}/sso/login/v2/iam/ticketAuthorize",
                         data=form, headers=headers, timeout=20)
        rd = resp.get("data", resp) if isinstance(resp, dict) else getattr(resp, "data", {})
        session_key = (rd or {}).get("data", {}).get("sessionKey") \
            or (rd or {}).get("sessionKey")
        if not session_key:
            logger.warning("[eaichat] handshake 无 sessionKey, resp=%s", resp)
            raise RuntimeError("eaichat handshake: no sessionKey")

        # 4) AES-ECB 解出 sk，缓存
        sk = EaiChatSpec._aes_ecb_decrypt(session_key, client_key)
        if kv:
            kv.set(EaiChatSpec._rk(p, "sk"), sk)
            kv.set(EaiChatSpec._rk(p, "skcache"), session_key)
        return sk

    @staticmethod
    def _login_for_ticket(p):
        """占位：你现有的天翼云账号/密码 → ticket 流程。框架里通常已有实现，按实际调用。"""
        # 例如：return p.provider_login() 或 yourexisting_login(p.username, p.password)
        raise NotImplementedError("请接入你现有的账号密码→ticket 登录方法")

    # ---------- 通用请求（带签名 + 自愈）----------
    @staticmethod
    def _call(p, method, path, params=None, data=None, retry=0):
        sk = EaiChatSpec._get_sk(p)
        headers = EaiChatSpec._build_headers(p, method, path, params, data, sk)
        url = path if path.startswith("http") else f"{_BASE}{path}"
        resp = p.request(method, url, params=params, data=data, headers=headers, timeout=60)

        # 失效自愈：签名/会话失效时清 sk 重握手，重试一次
        code = resp.get("resultCode") if isinstance(resp, dict) else getattr(resp, "resultCode", None)
        if code not in (0, None) and retry < 2:
            kv = getattr(p, "kv", None) or getattr(p, "redis", None)
            if kv:
                kv.delete(EaiChatSpec._rk(p, "sk"))
            return EaiChatSpec._call(p, method, path, params, data, retry + 1)
        return resp

    # ---------- 聊天（v3，SSE）----------
    @staticmethod
    def chat_completions(p, messages, model, stream=True, **kw):
        """
        OpenAI 兼容入口。messages 是 [{"role","content"}, ...]。
        """
        key_model = _MODEL_MAP.get(model, model)
        tenant_id = int(getattr(p, "tenant_id", 250432) or 250432)
        conversation_id = kw.get("conversation_id") or str(uuid.uuid4())

        msgs = []
        for m in messages:
            msgs.append({
                "role": m["role"],
                "content": m["content"],
                "verify_id": str(uuid.uuid4()),
                "ref": str(uuid.uuid4()),
            })

        body = {
            "key_model": key_model,
            "messages": msgs,
            "tenantId": tenant_id,
            "conversation_id": conversation_id,
            "client_retry": False,
            "web_search": False,
            "enable_thinking": False,
            "stream": stream,
        }
        # 预序列化为字符串：签名 MD5 与实际发送 body 必须字节一致
        body_str = EaiChatSpec._dumps(body)

        if stream:
            # 流式：签名用同一个 body_str，发送也用 body_str（raw body）
            sk = EaiChatSpec._get_sk(p)
            headers = EaiChatSpec._build_headers(
                p, "POST",
                "/ai/portal/wenc/v3/openai/chat/completions", None, body_str, sk)
            headers["Accept"] = "text/event-stream"
            return p.request_sse(
                "POST", f"{_BASE}/ai/portal/wenc/v3/openai/chat/completions",
                data=body_str, headers=headers, timeout=120)
        # 非流式
        return EaiChatSpec._call(
            p, "POST", "/ai/portal/wenc/v3/openai/chat/completions",
            params=None, data=body_str)

    # ---------- 历史（v2）----------
    @staticmethod
    def list_history(p, conversation_type="all", page=0, size=10):
        params = {"conversation_type": conversation_type, "page": page, "size": size}
        return EaiChatSpec._call(
            p, "GET", "/ai/portal/wenc/v2/openai/chat/history", params=params)

    # ---------- 删除对话（v2）----------
    @staticmethod
    def remove_conversation(p, conversation_id):
        params = {"conversationId": conversation_id}
        resp = EaiChatSpec._call(
            p, "GET", "/ai/portal/wenc/v2/openai/chat/removeConversation", params=params)
        code = resp.get("resultCode") if isinstance(resp, dict) else getattr(resp, "resultCode", None)
        if code != 0:
            logger.warning("[eaichat] 删除对话失败: %s, resp=%s", conversation_id, resp)
        return resp
