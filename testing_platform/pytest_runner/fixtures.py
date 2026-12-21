"""conftest fixtures：脚本只见 fixture 名，零配置。

runner 通过环境变量注入上下文：

* ``TESTING_BASE_URL``   平台方法面地址（http://127.0.0.1:8001）
* ``TESTING_API_KEY``    Bearer key（方法面鉴权）
* ``TESTING_DEVICE_ID``  设备 id（缺省时用唯一在线设备）
* ``TESTING_ENV_JSON``   平台注入的环境变量 dict

``conftest.py`` 由 runner 物化，内容只有一行 ``from pytest_runner.fixtures import *``。
"""
from __future__ import annotations

import json as _json
import os as _os
import urllib.request as _urlreq
from typing import Any, Optional

import pytest

from .context import StepRecorder  # noqa: F401 — conftest 转发需要
from .device import DeviceClient, HttpTransport, InProcessTransport, register_device, unregister_device

__all__ = ["device", "http", "env", "ai_judge", "pytest_configure"]


def pytest_configure(config: Any) -> None:
    config.addinivalue_line("markers", "case(code): 关联用例编码（TC-xxxx）")


def _base_url() -> str:
    return _os.environ.get("TESTING_BASE_URL", "http://127.0.0.1:8001").rstrip("/")


def _api_key() -> str:
    return _os.environ.get("TESTING_API_KEY", "").strip()


@pytest.fixture(scope="session")
def device():
    """真机客户端（同步门面）。teardown 自动解注册（截图源随之失效）。"""
    in_process = _os.environ.get("TESTING_IN_PROCESS", "").lower() in ("1", "true", "yes")
    transport = InProcessTransport() if in_process else HttpTransport(
        _base_url(), _api_key(),
        api_key_id=_os.environ.get("TESTING_API_KEY_ID", "").strip() or None,
        project_id=_os.environ.get("TESTING_PROJECT_ID", "").strip() or None,
    )
    client = DeviceClient(transport)
    token = register_device(client)
    yield client
    unregister_device(token)


@pytest.fixture(scope="session")
def env() -> dict:
    """平台注入的环境变量（env JSON 字符串）。"""
    raw = _os.environ.get("TESTING_ENV_JSON", "") or "{}"
    try:
        value = _json.loads(raw)
        return value if isinstance(value, dict) else {}
    except ValueError:
        return {}


class HttpFixtureClient:
    """极简 HTTP 客户端：接口用例用（继承 requests 的常用形状，零第三方依赖）。"""

    def __init__(self, base_url: str, api_key: str) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key

    def request(self, method: str, url: str, *, json: Any = None,
                headers: Optional[dict] = None, timeout: float = 30) -> "HttpResponse":
        full = url if url.startswith("http") else f"{self.base_url}/{url.lstrip('/')}"
        data = None
        hdrs = {"Accept": "application/json"}
        if self.api_key:
            hdrs["Authorization"] = f"Bearer {self.api_key}"
        if json is not None:
            data = _json.dumps(json).encode("utf-8")
            hdrs["Content-Type"] = "application/json"
        hdrs.update(headers or {})
        req = _urlreq.Request(full, data=data, method=method.upper(), headers=hdrs)
        try:
            with _urlreq.urlopen(req, timeout=timeout) as resp:
                body = resp.read()
                return HttpResponse(resp.status, dict(resp.headers), body)
        except _urlreq.HTTPError as exc:
            body = exc.read()
            return HttpResponse(exc.code, dict(exc.headers or {}), body)

    def get(self, url: str, **kwargs: Any) -> "HttpResponse":
        return self.request("GET", url, **kwargs)

    def post(self, url: str, **kwargs: Any) -> "HttpResponse":
        return self.request("POST", url, **kwargs)

    def put(self, url: str, **kwargs: Any) -> "HttpResponse":
        return self.request("PUT", url, **kwargs)

    def delete(self, url: str, **kwargs: Any) -> "HttpResponse":
        return self.request("DELETE", url, **kwargs)


class HttpResponse:
    def __init__(self, status_code: int, headers: dict, content: bytes) -> None:
        self.status_code = status_code
        self.headers = headers
        self.content = content

    @property
    def text(self) -> str:
        return self.content.decode("utf-8", errors="replace")

    def json(self) -> Any:
        return _json.loads(self.content.decode("utf-8"))

    def __repr__(self) -> str:  # pragma: no cover
        return f"<HttpResponse {self.status_code} {len(self.content)}B>"


@pytest.fixture(scope="session")
def http() -> HttpFixtureClient:
    """接口传输层客户端（被测系统的 base_url 由平台环境注入）。"""
    return HttpFixtureClient(
        _os.environ.get("TESTING_TARGET_BASE_URL", _base_url()),
        _api_key(),
    )


@pytest.fixture(scope="session")
def ai_judge():
    """AI 判定：经方法面 ``pytest.ai_judge``（平台网关 LLM）。

    返回 ``{verdict, passed, reason, raw}``；断言时用
    ``expect(ai_judge(...)["passed"], ...).true()`` 或直接 assert。
    """

    def judge(prompt: str, expected: Any = None, context: Any = None) -> dict:
        key_id = _os.environ.get("TESTING_API_KEY_ID", "").strip()
        if not key_id:
            pytest.skip("ai_judge 需要 TESTING_API_KEY_ID（平台网关密钥 id，runner 注入）")
        body = _json.dumps({"params": {
            "prompt": prompt, "expected": expected, "context": context,
            "api_key_id": int(key_id),
        }}).encode("utf-8")
        req = _urlreq.Request(
            f"{_base_url()}/api/v1/testing/methods/pytest.ai_judge",
            data=body, method="POST",
            headers={"Content-Type": "application/json",
                     "Authorization": f"Bearer {_api_key()}"},
        )
        with _urlreq.urlopen(req, timeout=120) as resp:
            payload = _json.loads(resp.read().decode("utf-8"))
        return (payload.get("result") or {})

    return judge
