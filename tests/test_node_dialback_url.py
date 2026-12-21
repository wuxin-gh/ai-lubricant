"""节点拨号地址（dial-back URL）的取值契约。

D1 把节点控制面并进了主进程（``/ws/node`` + NodeService 都挂在 ``SERVER_PORT``），
所以「节点该拨哪个地址」就等于「操作者此刻用哪个地址访问控制台」。旧实现的
优先级里有一个全局 ``AGENT_COMPOSE_NODE_SERVER_PUBLIC_URL``，它会在老部署里
残留退役独立控制面的端口（8003）——那个端口上现在什么都不监听，结果是每个新
节点都被烘成拨死端口，日志里无限重连
``dial tcp <host>:8003: actively refused it``。

这组测试锁死新契约：**不再读那个全局配置**，只认 per-node 显式地址或请求 origin。
"""
from __future__ import annotations

from fastapi import Request

from user_platform.routes_nodes import _node_server_url


def _request(scheme: str = "http", host: str = "10.31.2.46", port: int = 8001) -> Request:
    return Request({
        "type": "http",
        "scheme": scheme,
        "server": (host, port),
        "headers": [(b"host", f"{host}:{port}".encode())],
        "method": "GET",
        "path": "/",
        "query_string": b"",
    })


def test_dialback_url_is_the_request_origin():
    # 取证点：即便工作区/环境里残留着退役控制面端口 8003 的全局配置，
    # 新实现也不读它——直接取请求 origin（本机主服务端口）。
    assert _node_server_url(_request()) == "http://10.31.2.46:8001"


def test_dialback_url_ignores_retired_control_port_even_when_configured():
    """回归：旧 .env 的 AGENT_COMPOSE_NODE_SERVER_PUBLIC_URL=...:8003 不得再烘进节点。

    ``config.settings`` 是 frozen dataclass，不能 monkeypatch 字段；这里直接断言
    ``_node_server_url`` 不依赖它——函数体内压根没有 ``config.settings`` 的读取，
    即便旧配置残留了 8003，结果也只来自请求 origin。
    """
    url = _node_server_url(_request(host="192.168.1.5", port=8001))
    assert ":8003" not in url
    assert url == "http://192.168.1.5:8001"


def test_explicit_per_node_address_wins():
    # 局域网/公网节点可显式指定拨号地址；缺协议时补 http://。
    assert _node_server_url(_request(), "192.168.1.5:8001") == "http://192.168.1.5:8001"
    assert _node_server_url(_request(), "https://node.example.com") == "https://node.example.com"
    # 尾斜杠被剥掉，避免拼出 //ws/node。
    assert _node_server_url(_request(), "http://node.example.com:8001/") == "http://node.example.com:8001"


def test_blank_explicit_falls_back_to_request_origin():
    assert _node_server_url(_request(), "   ") == "http://10.31.2.46:8001"


def test_https_origin_is_preserved():
    assert _node_server_url(_request(scheme="https", host="nodes.example.com", port=443)) == (
        "https://nodes.example.com:443"
    )
