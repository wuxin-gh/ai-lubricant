"""出站请求采集层（供应商请求体兜底）回归测试。

背景：框架只在 providers/custom.py 的标准出站路径里调 record_router_request_body，
代码渠道（spec）自己出站时不调，请求日志详情里「供应商请求体」就是空的。采集层在
ProxyManager.request 收口处记录本次 attempt 的所有出站请求，日志构造时用它补洞。
"""
import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from providers import outbound_log
from llm.gateway import endpoints as gateway


def _reset():
    outbound_log.reset_outbound_capture()


def test_capture_is_inert_without_reset():
    """没进入 attempt 作用域时（模型列表/签到/OAuth），采集必须是空操作。"""
    outbound_log.clear_outbound_capture()

    assert outbound_log.begin_step("POST", "https://a.test/v1/chat", {"x": "1"}, {"json": {"a": 1}}) is None
    assert outbound_log.compact_steps() == []
    assert outbound_log.step_count() == 0


def test_json_body_and_path_are_captured():
    _reset()
    step = outbound_log.begin_step(
        "POST", "https://up.test/v1/chat/completions?beta=1", {"x-app": "cli"}, {"json": {"model": "m"}}
    )
    outbound_log.finish_step(step, status=200)

    steps = outbound_log.compact_steps()
    assert len(steps) == 1
    assert steps[0]["method"] == "POST"
    assert steps[0]["path"] == "/v1/chat/completions?beta=1"
    assert steps[0]["host"] == "up.test"
    assert steps[0]["status"] == 200
    assert steps[0]["body"] == {"model": "m"}
    assert steps[0]["request_headers"] == {"x-app": "cli"}


def test_headers_are_sanitized_at_capture():
    """认证头在采集时就脱敏，绝不能靠下游再遮。"""
    _reset()
    step = outbound_log.begin_step(
        "POST",
        "https://up.test/v1/chat",
        {"Authorization": "Bearer sk-secret-value", "x-goog-api-key": "AIza-secret"},
        {"json": {}},
    )
    outbound_log.finish_step(step)

    headers = outbound_log.compact_steps()[0]["request_headers"]
    assert "sk-secret-value" not in json.dumps(headers)
    assert "AIza-secret" not in json.dumps(headers)


def test_bytes_body_is_decoded_and_parsed():
    _reset()
    step = outbound_log.begin_step(
        "POST", "https://up.test/v1/chat", {}, {"data": b'{"model":"glm","stream":true}'}
    )
    outbound_log.finish_step(step)

    assert outbound_log.compact_steps()[0]["body"] == {"model": "glm", "stream": True}


def test_non_json_text_body_kept_as_text():
    _reset()
    step = outbound_log.begin_step("POST", "https://up.test/v1/chat", {}, {"data": b"vGc$xQ2lm9"})
    outbound_log.finish_step(step)

    assert outbound_log.compact_steps()[0]["body"] == "vGc$xQ2lm9"


def test_streamed_body_is_reduced_to_its_type():
    """aiohttp 允许 data 传 async 生成器；日志只留类型，不能把生成器塞进 payload。"""
    _reset()

    async def chunks():
        yield b"a"

    gen = chunks()
    step = outbound_log.begin_step("POST", "https://up.test/v1/upload", {}, {"data": gen})
    outbound_log.finish_step(step)

    captured = outbound_log.compact_steps()[0]
    assert captured["body"] == {"_streamed": "async_generator"}
    json.dumps(captured)  # 必须可序列化


def test_oversized_body_is_marked_not_dropped_silently():
    _reset()
    big = {"messages": [{"role": "user", "content": "x" * (outbound_log.SNAPSHOT_BODY_MAX + 100)}]}
    step = outbound_log.begin_step("POST", "https://up.test/v1/chat", {}, {"json": big})
    outbound_log.finish_step(step)

    captured = outbound_log.compact_steps()[0]
    assert "body" not in captured
    assert captured["body_truncated"] is True
    assert captured["body_bytes"] > outbound_log.SNAPSHOT_BODY_MAX


def test_proxy_manager_request_records_step(monkeypatch):
    """真正的收口：所有 provider 出站都经过 ProxyManager.request，必须在这里留痕。"""
    from providers import proxy_manager as pm

    class _Resp:
        status = 200
        headers = {}
        cookies = {}

    async def fake_instance_request(self, **kwargs):
        return _Resp()

    monkeypatch.setattr(pm.RequestInstance, "request", fake_instance_request)
    _reset()

    asyncio.run(
        pm.get_proxy_manager().request(
            url="https://up.test/v1/chat/completions",
            method="POST",
            headers={"Authorization": "Bearer sk-x"},
            json={"model": "m", "messages": []},
        )
    )

    steps = outbound_log.compact_steps()
    assert len(steps) == 1
    assert steps[0]["path"] == "/v1/chat/completions"
    assert steps[0]["status"] == 200
    assert steps[0]["body"] == {"model": "m", "messages": []}
    assert "sk-x" not in json.dumps(steps[0]["request_headers"])


def test_proxy_manager_records_nothing_outside_attempt(monkeypatch):
    """模型列表/签到这类非 attempt 出站不能进日志（否则每条日志都带一堆无关请求）。"""
    from providers import proxy_manager as pm

    class _Resp:
        status = 200
        headers = {}
        cookies = {}

    async def fake_instance_request(self, **kwargs):
        return _Resp()

    monkeypatch.setattr(pm.RequestInstance, "request", fake_instance_request)
    outbound_log.clear_outbound_capture()

    asyncio.run(
        pm.get_proxy_manager().request(
            url="https://up.test/v1/models",
            method="GET",
            headers={},
        )
    )

    assert outbound_log.compact_steps() == []


def test_clear_stops_recording_new_steps():
    _reset()
    outbound_log.begin_step("POST", "https://up.test/a", {}, {"json": {"a": 1}})
    outbound_log.clear_outbound_capture()
    outbound_log.begin_step("POST", "https://up.test/b", {}, {"json": {"b": 2}})

    assert outbound_log.compact_steps() == []


def test_fill_keeps_channel_recorded_body():
    """渠道自己 record 的 body 更可信（可能已签名/编码），必须原样保留。"""
    _reset()
    step = outbound_log.begin_step("POST", "https://up.test/raw", {}, {"json": {"raw": True}})
    outbound_log.finish_step(step)
    route_info = {"router_request_body": {"signed": "payload"}}

    gateway._fill_router_request_from_outbound(route_info)

    assert route_info["router_request_body"] == {"signed": "payload"}
    assert route_info["router_request_source"] == "channel"
    assert len(route_info["router_request_steps"]) == 1


def test_fill_uses_outbound_body_when_channel_recorded_nothing():
    _reset()
    step = outbound_log.begin_step(
        "POST", "https://up.test/v1/messages", {"x-key": "k"}, {"json": {"model": "m", "messages": []}}
    )
    outbound_log.finish_step(step, status=200)
    route_info = {}

    gateway._fill_router_request_from_outbound(route_info)

    assert route_info["router_request_body"] == {"model": "m", "messages": []}
    assert route_info["router_request_path"] == "/v1/messages"
    assert route_info["router_request_headers"] == {"x-key": "k"}
    assert route_info["router_request_source"] == "outbound"


def test_fill_skips_auxiliary_step_without_body():
    """刷新 token 之类的辅助 POST 不能顶替正文请求，否则排查会看错对象。"""
    _reset()
    aux = outbound_log.begin_step("POST", "https://auth.test/oauth/token", {}, {"json": {}})
    outbound_log.finish_step(aux, status=200)
    main = outbound_log.begin_step(
        "POST", "https://up.test/v1/chat/completions", {"x-up": "1"}, {"json": {"model": "m"}}
    )
    outbound_log.finish_step(main, status=200)
    route_info = {}

    gateway._fill_router_request_from_outbound(route_info)

    assert route_info["router_request_body"] == {"model": "m"}
    assert route_info["router_request_path"] == "/v1/chat/completions"
    assert len(route_info["router_request_steps"]) == 2


def test_browser_js_with_fetch_is_recorded():
    """浏览器渠道（CDP）在页面里发请求，ProxyManager 看不到，靠脚本内容补一条。"""
    _reset()
    step = outbound_log.begin_browser_step(
        "return await fetch('/api/chat', {method:'POST', body: JSON.stringify(payload)})",
        client_id="c1",
        tab_id="t1",
    )
    outbound_log.finish_step(step)

    captured = outbound_log.compact_steps()
    assert len(captured) == 1
    assert captured[0]["via"] == "browser"
    assert captured[0]["host"] == "cdp:c1"
    assert "fetch(" in captured[0]["body"]["js"]


def test_browser_js_without_network_is_skipped():
    """读 localStorage 之类的脚本不是出站请求，不能把链路塞满。"""
    _reset()
    assert outbound_log.begin_browser_step('return localStorage.getItem("t")', client_id="c1") is None
    assert outbound_log.compact_steps() == []


def test_fill_is_noop_without_capture():
    outbound_log.clear_outbound_capture()
    route_info = {"provider": "p"}

    gateway._fill_router_request_from_outbound(route_info)

    assert "router_request_body" not in route_info
    assert "router_request_steps" not in route_info


def test_attempt_log_carries_outbound_fallback_and_source():
    """端到端：出站采集 -> attempt 日志三件套 + routing_detail 里的来源标注。"""
    _reset()
    step = outbound_log.begin_step(
        "POST", "https://up.test/v1/chat", {"x-app": "cli"}, {"json": {"model": "m", "messages": []}}
    )
    outbound_log.finish_step(step, status=200)
    route_info = {"provider": "p1", "account": "a1", "attempt_key": "k1", "attempt_no": 1}
    gateway._fill_router_request_from_outbound(route_info)

    log = gateway._build_channel_attempt_log(
        request_id="req",
        route_info=route_info,
        model="m1",
        messages=[],
        stream=False,
        api_key=None,
        api_key_name="",
        request_headers={},
        start_time=100.0,
        duration_ms=1,
        success=True,
        status="ok",
        response_body={},
        error="",
    )

    assert log["router_request_body"] == {"model": "m", "messages": []}
    assert log["router_request_steps"][0]["path"] == "/v1/chat"
    assert log["routing_detail"]["router_request_source"] == "outbound"
    json.dumps(log, ensure_ascii=False)  # 必须可直接进 ClickHouse writer


def test_finalize_log_enqueues_outbound_body(monkeypatch):
    """finalize 路径统一补洞：任何失败分支都不会再丢供应商请求体。"""
    _reset()
    step = outbound_log.begin_step("POST", "https://up.test/v1/chat", {}, {"json": {"model": "m"}})
    outbound_log.finish_step(step, status=429)
    captured = []
    monkeypatch.setattr(
        gateway.request_log_writer,
        "enqueue_finalized",
        lambda **kwargs: captured.append(kwargs["payload"]),
    )
    route_info = {"provider": "p1", "account": "a1", "attempt_key": "k2", "attempt_no": 1, "status": "error"}

    asyncio.run(
        gateway._finalize_channel_attempt_log(
            request_id="req",
            route_info=route_info,
            model="m1",
            messages=[],
            stream=False,
            api_key=None,
            api_key_name="",
            request_headers={},
            attempt_start=100.0,
            success=False,
            status="error",
            response_body=None,
            error="429",
        )
    )

    assert captured[0]["router_request_body"] == {"model": "m"}
    assert captured[0]["router_request_steps"][0]["status"] == 429
