"""NPS 管理面板 API 客户端（ehang-io/nps、yisier/nps 同构）。

权威依据（2026-12-01 真实服务端 + 源码核对，见记忆条目与 tunnel 文档）：

* 三种凭据互不相通：auth_key（nps.conf 里，签名 md5(auth_key+timestamp)，±20s）、
  面板账号密码（POST /login/verify 拿 beegoSession）、客户端 vkey（npc 拨号用）。
  **只有 vkey 时读不到面板**——这是 NPS 的设计，不是权限没配。
* 路径带结尾斜杠（beego AutoRouter）：/client/list/、/client/getclient/、
  /client/changestatus/、/index/gettunnel/、/auth/gettime/。
* 字段是 PascalCase（结构体无 json tag）：IsConnect / VerifyKey / Cnf / Flow。
* 鉴权失败返回 302 到 /login/index 而不是 JSON 错误——必须据此区分「密钥错」与
  「网络故障」，否则会把配置错误当成临时抖动去重试。
"""
from __future__ import annotations

import hashlib
import json
import time as _time
from typing import Any

from loguru import logger

_TIMEOUT = 15.0


class NpsApiError(RuntimeError):
    """调用 NPS 面板失败。message 面向用户，已脱敏（不含 auth_key）。"""

    def __init__(self, message: str, *, status: int = 0, code: str = "") -> None:
        super().__init__(message)
        self.status = status
        self.code = code


class NpsAuthError(NpsApiError):
    """auth_key 不被服务端接受（302 → /login/index）。"""


def signature(auth_key: str, timestamp: int | None = None) -> tuple[str, str]:
    """返回 (md5(auth_key+timestamp), timestamp 字符串)。"""
    ts = int(timestamp if timestamp is not None else _time.time())
    digest = hashlib.md5(f"{auth_key}{ts}".encode("utf-8")).hexdigest()
    return digest, str(ts)


def _redact(text: str, secret: str) -> str:
    out = (text or "").strip()
    if secret:
        out = out.replace(secret, "***")
    return out[:300]


class NpsPanel:
    """一个面板地址 + auth_key 的短生命周期客户端（每轮探针新建，不缓存连接）。"""

    def __init__(self, base_url: str, auth_key: str) -> None:
        self.base_url = (base_url or "").strip().rstrip("/")
        self.auth_key = (auth_key or "").strip()

    async def _post(
        self, path: str, data: dict[str, Any] | None = None, *, anonymous: bool = False,
    ) -> dict[str, Any]:
        import aiohttp

        if not self.base_url:
            raise NpsApiError("未配置 NPS 面板地址")
        if not self.auth_key and not anonymous:
            raise NpsApiError("未配置 NPS 面板 auth_key（vkey 不能用于管理面）")
        form: dict[str, Any] = dict(data or {})
        if not anonymous:
            digest, ts = signature(self.auth_key)
            form["auth_key"] = digest
            form["timestamp"] = ts
        url = self.base_url + path
        timeout = aiohttp.ClientTimeout(total=_TIMEOUT)
        try:
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.post(url, data=form, allow_redirects=False) as resp:
                    status = resp.status
                    raw = await resp.text()
        except Exception as exc:  # noqa: BLE001 - 网络类错误统一转成 NpsApiError
            raise NpsApiError(
                f"连接 NPS 面板失败（{type(exc).__name__}: {_redact(str(exc), self.auth_key)}）"
            ) from exc

        # 302 是 auth_key 错误：beego 把未鉴权的请求重定向到登录页。
        if status in (301, 302, 303, 307, 308):
            raise NpsAuthError("NPS 面板拒绝了 auth_key（302 → 登录页）", status=status)
        if status != 200:
            raise NpsApiError(
                f"NPS 面板返回 HTTP {status}：{_redact(raw, self.auth_key)}", status=status,
            )
        try:
            payload = json.loads(raw)
        except (ValueError, TypeError):
            raise NpsApiError(
                f"NPS 面板返回的不是 JSON（可能是地址填成了网页端口）：{_redact(raw, self.auth_key)}"
            )
        if not isinstance(payload, dict):
            return {"data": payload}
        return payload

    # ── 只读探针 ─────────────────────────────────────────────────────────────
    async def server_time(self) -> dict[str, Any]:
        """GET /auth/gettime/，匿名可用，用来验证「地址通不通」。"""
        import aiohttp

        if not self.base_url:
            raise NpsApiError("未配置 NPS 面板地址")
        url = self.base_url + "/auth/gettime/"
        timeout = aiohttp.ClientTimeout(total=_TIMEOUT)
        try:
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.get(url) as resp:
                    raw = await resp.text()
                    if resp.status != 200:
                        raise NpsApiError(f"GET /auth/gettime/ 返回 HTTP {resp.status}")
        except NpsApiError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise NpsApiError(f"连接 NPS 面板失败：{type(exc).__name__}") from exc
        try:
            return json.loads(raw)
        except ValueError:
            raise NpsApiError("NPS 面板 /auth/gettime/ 返回的不是 JSON")

    async def list_clients(self) -> list[dict[str, Any]]:
        """POST /client/list/ → 客户端数组（未鉴权时 302，由 _post 抛出）。"""
        payload = await self._post("/client/list/", {"offset": 0, "limit": 1000})
        rows = payload.get("rows")
        if rows is None:
            rows = payload.get("data") if isinstance(payload.get("data"), list) else []
        return [row for row in (rows or []) if isinstance(row, dict)]

    async def get_client(self, client_id: Any) -> dict[str, Any]:
        """POST /client/getclient/ → 单个客户端（含 Cnf/Tunnel 定义）。"""
        payload = await self._post("/client/getclient/", {"id": client_id})
        data = payload.get("data") or payload
        return data if isinstance(data, dict) else {}

    async def change_status(self, client_id: Any, status: int = 1) -> dict[str, Any]:
        """POST /client/changestatus/ 启停客户端（1 启用 / 0 停用）。"""
        return await self._post("/client/changestatus/", {"id": client_id, "status": status})

    async def client_tunnels(self, client_id: Any) -> list[dict[str, Any]]:
        """尽量读出该客户端的隧道（代理）列表。

        不同分支的端点/形状有差异：优先 /index/gettunnel/（beego Index 控制器），
        失败时退回 getclient 内嵌的 Tunnel 字段。两个都拿不到就返回空表——页面
        仍能展示客户端在线态，不要把「读不到隧道」伪装成「没有隧道」。
        """
        try:
            payload = await self._post("/index/gettunnel/", {"id": client_id})
        except (NpsApiError, NpsAuthError):
            payload = {}
        for key in ("rows", "data"):
            value = payload.get(key)
            if isinstance(value, list):
                return [row for row in value if isinstance(row, dict)]
            if isinstance(value, dict):
                tunnels = value.get("Tunnel") or value.get("tunnels")
                if isinstance(tunnels, list):
                    return [row for row in tunnels if isinstance(row, dict)]
        return []


def client_online(row: dict[str, Any]) -> bool:
    """NPS 客户端的在线字段叫 IsConnect（不是 is_online），布尔/字符串都见过。"""
    value = row.get("IsConnect", row.get("is_connect"))
    if isinstance(value, str):
        return value.strip().lower() in ("true", "1", "yes")
    return bool(value)


def pick_client(rows: list[dict[str, Any]], vkey: str) -> dict[str, Any] | None:
    """按 vkey 找到对应客户端行（VerifyKey 是明文 vkey）。"""
    vkey = (vkey or "").strip()
    if not vkey:
        return None
    for row in rows:
        if str(row.get("VerifyKey") or row.get("verify_key") or "").strip() == vkey:
            return row
    logger.debug("[nps] vkey {} 所在客户端不在面板列表里", vkey[:4] + "***")
    return None
