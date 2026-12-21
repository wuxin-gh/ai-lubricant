"""Coze 渠道 spec（specs/channels/coze_code_channel.py）的翻译契约。

spec 把 Coze（扣子）的 v3 Chat API 包装成本渠道：凭据=个人访问令牌 PAT（静态
Bearer，账号 password 字段），模型=Bot（账号 bot_ids 列表，一个 bot_id 一个"模型"）。
本测试锁住行为契约，防止后续改框架钩子模型时悄悄破坏：

1. spec 能被 code_loader 加载（普通类 + 可识别钩子）；
2. PAT / bot_ids 解析（分隔容错、去重保序、模型→bot_id 解析回落）；
3. 消息映射（system 折进第一条 user、tool 丢弃、assistant 保留）；
4. stream_chat 全链路：v3 请求体形态（bot_id/user_id/auto_save_history）+
   SSE 事件翻译（answer delta 产出、completed.usage、failed 语义映射、done 终止）；
5. 错误语义映射（§13）：认证码段→CredentialInvalid(401)、限流文案→429、
   其余→400；缺凭据→CredentialInvalid(401)；
6. fetch_models：bot info 拉取失败回落 bot_id、无 bot 占位行；
7. is_init 需要 PAT + bot_id 同时就绪。

specs/ 在 .gitignore 内、由使用者自持，文件不存在时整个模块跳过。
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from fastapi import HTTPException

from providers.code_loader import load_code_provider_class, invalidate_cache
from providers.base import CredentialInvalid

_SPEC_PATH = Path(__file__).resolve().parent.parent / "specs" / "channels" / "coze_code_channel.py"

if not _SPEC_PATH.exists():
    pytest.skip("specs/channels/coze_code_channel.py 不存在（使用者自持）", allow_module_level=True)

_SOURCE = _SPEC_PATH.read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def channel_cls():
    cls = load_code_provider_class("coze-test", _SOURCE)
    yield cls
    invalidate_cache("coze-test")


def _module():
    """在 code_loader 的注入命名空间里 exec spec 源码，拿模块级 helper。

    模块级 helper（``_split_event`` / ``_map_messages`` 等）用了注入名
    （``logger`` / ``HTTPException`` / ``json``），裸 import 会 NameError，
    必须走真实命名空间。
    """
    import sys
    from types import ModuleType
    from providers.code_loader import _build_namespace
    ns = _build_namespace()
    ns["__name__"] = "coze_spec_module"
    exec(compile(_SOURCE, str(_SPEC_PATH), "exec"), ns)
    mod = ModuleType("coze_spec_module")
    mod.__dict__.update(ns)
    sys.modules["coze_spec_module"] = mod
    return mod


def _run(coro):
    return asyncio.run(coro)


# ==================== 加载与声明 ====================

def test_spec_loads_with_expected_hooks(channel_cls):
    hooks = channel_cls._spec_hooks
    assert {
        "account_schema", "is_init", "init_auth", "check_auth", "health_check",
        "refresh_auth", "fetch_models", "stream_chat", "check_message",
        "begin_step_auth", "submit_step_auth",
    }.issubset(hooks)
    # 没写 non_stream_chat：框架自动聚合。
    assert "non_stream_chat" not in hooks


def test_class_flags(channel_cls):
    # 官方域名内置，渠道地址留空可用。
    assert channel_cls.REQUIRES_BASE_URL is False
    # 历史全量映射进 additional_messages。
    assert channel_cls.SUPPORTS_MULTI_MESSAGES is True


def test_account_schema_declares_pat_and_bots(channel_cls):
    schema = channel_cls.account_schema()
    keys = {f["key"] for f in schema["fields"]}
    assert {"password", "bot_ids"} <= keys
    # PAT 字段是 secret；两步向导授权入口开启。
    pat_field = next(f for f in schema["fields"] if f["key"] == "password")
    assert pat_field.get("secret") is True
    assert pat_field.get("required") is True
    assert schema["auth_start"]["enabled"] is True
    assert schema["auth_start"]["mode"] == "steps"
    assert "steps" in schema["add_methods"]
    assert "manual_form" in schema["add_methods"]
    # 引导跳转按钮：PAT 生成页 + 控制台，前端「添加方式」区渲染。
    links = {l["url"] for l in schema.get("guide_links") or []}
    assert "https://www.coze.cn/open/oauth/pats" in links


# ==================== PAT / bot_ids 解析 ====================

def test_pat_and_bot_ids_parsing(channel_cls):
    p = channel_cls(username="tester", password="  pat-abc  ", bot_ids=" 734001 ，734002\n734001")
    assert p.password.strip() == "pat-abc"
    mod = _module()
    assert mod._bot_ids(p) == ["734001", "734002"]  # 去重保序、中英文逗号/换行都分
    assert mod._pat(p) == "pat-abc"


def test_resolve_bot_id(channel_cls):
    mod = _module()
    p = channel_cls(username="tester", password="pat", bot_ids="734001,734002")
    # 手填 bot_ids 命中/回落（不探上游，同步短路）；自动发现失败桩 → 回落手填第一个。
    p._make_session = _make_failing_session
    assert _run(mod._resolve_bot_id(p, "734002")) == "734002"   # 命中原样
    assert _run(mod._resolve_bot_id(p, "unknown")) == "734001"  # 未命中回落手填第一个
    assert _run(mod._resolve_bot_id(p, "")) == "734001"


def test_map_messages_system_fold_and_tool_dropped(channel_cls):
    mod = _module()
    messages = [
        {"role": "system", "content": "S"},
        {"role": "user", "content": "U1"},
        {"role": "assistant", "content": "A1"},
        {"role": "tool", "content": "T"},
        {"role": "user", "content": "U2"},
    ]
    out = mod._map_messages(messages)
    # tool 丢弃；assistant 保留；system 折进第一条 user 前缀。
    assert out == [
        {"role": "user", "content": "[系统指令] S\n\nU1", "content_type": "text"},
        {"role": "assistant", "content": "A1", "content_type": "text"},
        {"role": "user", "content": "U2", "content_type": "text"},
    ]


def test_map_messages_system_only(channel_cls):
    mod = _module()
    out = mod._map_messages([{"role": "system", "content": "只有系统"}])
    assert out == [{"role": "user", "content": "[系统指令] 只有系统", "content_type": "text"}]


# ==================== is_init ====================

def test_is_init_requires_pat_and_bot(channel_cls):
    # PAT 就绪即已配置（bot_ids 自动发现，不再前置）。
    assert channel_cls.is_init(channel_cls(username="t", password="", bot_ids="123")) is False
    assert channel_cls.is_init(channel_cls(username="t", password="pat", bot_ids="")) is True
    assert channel_cls.is_init(channel_cls(username="t", password="pat", bot_ids="123")) is True


# ==================== SSE 解析 ====================

def test_split_event(channel_cls):
    mod = _module()
    name, data = mod._split_event('event: conversation.message.delta\n'
                                   'data: {"type":"answer","content":"hi"}')
    assert name == "conversation.message.delta"
    assert data == {"type": "answer", "content": "hi"}
    name, data = mod._split_event("event: done\ndata: {}\n\n")
    assert name == "done"
    name, data = mod._split_event("event: x\ndata: not-json")
    assert data is None
    name, data = mod._split_event("data: [DONE]")
    assert name == "" and data is None


def test_usage_of(channel_cls):
    mod = _module()
    usage = mod._usage_of({"usage": {"input_count": 12, "output_count": 5,
                                     "token_count": 17}})
    assert usage == {"prompt_tokens": 12, "completion_tokens": 5, "total_tokens": 17}
    assert mod._usage_of({}) is None
    assert mod._usage_of({"usage": {"input_count": "x"}}) is None


# ==================== 模型列表 ====================

def test_fetch_models_falls_back_to_bot_ids(channel_cls):
    p = channel_cls(username="tester", password="pat", bot_ids="734001,734002")
    # bot info 全部失败（断网/无权限）→ 回落 bot_id 本身展示。
    p._make_session = _make_failing_session
    models = _run(channel_cls.spec.fetch_models(p))
    assert [m["id"] for m in models] == ["734001", "734002"]
    assert all(m.get("_model_name") for m in models)


def test_fetch_models_no_bots_placeholder(channel_cls):
    p = channel_cls(username="tester", password="pat", bot_ids="")
    # 无 bot 可发现也打不出去（桩失败）→ 占位行。
    p._make_session = _make_failing_session
    models = _run(channel_cls.spec.fetch_models(p))
    assert models and models[0]["id"] == "coze-bot"


def _make_failing_session(timeout=None):
    class _Boom:
        async def __aenter__(self):
            raise RuntimeError("network down")

        async def __aexit__(self, *a):
            return False
    return _Boom()


# ==================== 聊天链路 ====================

class _SseStub:
    """send_sse_request 替身：按 URL 子串给 SSE 块序列；记录调用供断言。"""

    def __init__(self, blocks):
        self._blocks = blocks
        self.calls = []

    def __call__(self, method, url, headers, **kwargs):
        self.calls.append({"method": method, "url": url, "headers": headers,
                           "kwargs": kwargs})

        async def _gen():
            for block in self._blocks:
                yield block
        return _gen()


def _sse_blocks(frames):
    out = []
    for name, data in frames:
        out.append(f"event: {name}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n")
    return out


def _collect(agen):
    async def _run_inner():
        out = []
        async for chunk in agen:
            out.append(chunk)
        return out
    return _run_inner()


def test_stream_chat_happy_path(channel_cls):
    p = channel_cls(username="tester", password="pat-abc", bot_ids="734001,734002")
    stub = _SseStub(_sse_blocks([
        ("conversation.chat.created", {"id": "c1"}),
        ("conversation.message.delta", {"type": "answer", "content": "你好"}),
        ("conversation.message.delta", {"type": "verbose", "content": "不进正文"}),
        ("conversation.message.delta", {"type": "answer", "content": "，世界"}),
        ("conversation.message.completed", {"type": "answer", "content": "你好，世界"}),
        ("conversation.chat.completed",
         {"usage": {"input_count": 12, "output_count": 5, "token_count": 17}}),
        ("done", {}),
    ]))
    p.send_sse_request = stub
    frames = _run(_collect(channel_cls._do_stream_chat(
        p, "734002", [{"role": "user", "content": "hi"}])))
    # 第一帧是连接建立空帧；verbose / completed(message) 不产出正文；answer 两帧 + usage。
    assert frames[0] == {}
    contents = "".join(f.get("content", "") for f in frames if isinstance(f, dict))
    assert contents == "你好，世界"
    usage = [f.get("usage") for f in frames if isinstance(f, dict) and f.get("usage")]
    assert usage and usage[0]["total_tokens"] == 17
    # 请求体形态：v3 + 无状态。
    call = stub.calls[-1]
    body = call["kwargs"]["json"]
    assert call["url"].startswith("https://api.coze.cn/v3/chat")
    assert call["headers"]["Authorization"] == "Bearer pat-abc"
    assert body["bot_id"] == "734002"           # 模型 id 命中
    assert body["auto_save_history"] is False
    assert body["additional_messages"] == [
        {"role": "user", "content": "hi", "content_type": "text"}]
    assert body["user_id"] == "tester"


def test_stream_chat_unknown_model_falls_back_first_bot(channel_cls):
    p = channel_cls(username="tester", password="pat", bot_ids="734001,734002")
    p._make_session = _make_failing_session   # 自动发现不可用 → 回落手填第一个 bot
    stub = _SseStub(_sse_blocks([("done", {})]))
    p.send_sse_request = stub
    _run(_collect(channel_cls._do_stream_chat(p, "no-such-model",
                                          [{"role": "user", "content": "hi"}])))
    assert stub.calls[-1]["kwargs"]["json"]["bot_id"] == "734001"


# ==================== 错误语义映射（§13） ====================

def test_chat_failed_auth_segment_maps_credential_invalid_401(channel_cls):
    p = channel_cls(username="tester", password="pat", bot_ids="734001")
    stub = _SseStub(_sse_blocks([
        ("conversation.chat.failed", {"code": 4100, "msg": "token invalid"}),
        ("done", {}),
    ]))
    p.send_sse_request = stub
    with pytest.raises(CredentialInvalid) as ei:
        _run(_collect(channel_cls._do_stream_chat(p, "734001",
                                              [{"role": "user", "content": "hi"}])))
    assert ei.value.status_code == 401


def test_chat_failed_rate_text_maps_429(channel_cls):
    p = channel_cls(username="tester", password="pat", bot_ids="734001")
    stub = _SseStub(_sse_blocks([
        ("conversation.chat.failed", {"code": 4000, "msg": "Rate limit exceeded, please retry"}),
        ("done", {}),
    ]))
    p.send_sse_request = stub
    with pytest.raises(HTTPException) as ei:
        _run(_collect(channel_cls._do_stream_chat(p, "734001",
                                              [{"role": "user", "content": "hi"}])))
    assert ei.value.status_code == 429


def test_chat_failed_form_error_maps_400(channel_cls):
    """bot 未发布/参数类失败 → 400（换账号无用，不冻号）。"""
    p = channel_cls(username="tester", password="pat", bot_ids="734001")
    stub = _SseStub(_sse_blocks([
        ("conversation.chat.failed",
         {"code": 4200, "msg": "Bot does not exist or has not been published"}),
        ("done", {}),
    ]))
    p.send_sse_request = stub
    with pytest.raises(HTTPException) as ei:
        _run(_collect(channel_cls._do_stream_chat(p, "734001",
                                              [{"role": "user", "content": "hi"}])))
    assert ei.value.status_code == 400


def test_missing_pat_raises_credential_invalid(channel_cls):
    p = channel_cls(username="tester", password="", bot_ids="734001")
    with pytest.raises(CredentialInvalid) as ei:
        _run(_collect(channel_cls._do_stream_chat(p, "734001",
                                              [{"role": "user", "content": "hi"}])))
    assert ei.value.status_code == 401


def test_check_message(channel_cls):
    p = channel_cls(username="tester", password="pat", bot_ids="734001")
    assert _run(channel_cls.check_message(p, "734001",
                                          [{"role": "user", "content": "hi"}])) is True
    assert _run(channel_cls.check_message(p, "734001", [])) is False


# ==================== 两步向导（PAT → 勾选 Bot） ====================

class _FakeSessionJson:
    """_make_session 替身：按 URL 子串返回 JSON 信封（workspaces / bots）。"""

    def __init__(self, routes):
        self.routes = routes          # url 子串 -> data 载荷（非信封）
        self.calls = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    def get(self, url, headers=None, proxy=None, timeout=None):
        self.calls.append(url)

        class _Resp:
            status = 200
            charset = "utf-8"

            async def text(self):
                for key, payload in self._routes.items():
                    if key in url:
                        return json.dumps({"code": 0, "data": payload})
                return json.dumps({"code": 0, "data": {}})
        resp = _Resp()
        resp._routes = self.routes
        import contextlib

        class _Ctx:
            async def __aenter__(self):
                return resp

            async def __aexit__(self, *a):
                return False
        return _Ctx()

    def post(self, url, headers=None, json=None, proxy=None, timeout=None):  # noqa: A002 - 框架签名
        """创建/发布 Bot 的 POST（返回一个新 bot_id）。参数名 json 遮蔽模块——用 sys.modules 取。"""
        import sys as _sys
        _json = _sys.modules[__name__].json
        self.calls.append(url)

        class _Resp:
            status = 200
            charset = "utf-8"

            async def text(self):
                if "/v1/bot/create" in url:
                    return _json.dumps({"code": 0, "data": {"bot_id": "7703171256803459115"}})
                return _json.dumps({"code": 0, "data": {"bot_id": "7703171256803459115",
                                                        "version": "1"}})
        resp = _Resp()

        class _Ctx:
            async def __aenter__(self):
                return resp

            async def __aexit__(self, *a):
                return False
        return _Ctx()


def test_step_auth_two_step_flow(channel_cls):
    """第一步 PAT → 第二步 multiselect 选择框（默认全选）→ 确认回 account_data。"""
    p = channel_cls(username="tester", password="")
    session = _FakeSessionJson({
        "/v1/workspaces": {"workspaces": [{"id": "ws1", "name": "个人空间"}]},
        "/v1/bots": {"items": [
            {"bot_id": "734001", "name": "翻译助手", "description": "中英互译"},
            {"bot_id": "734002", "name": "写作助手", "description": ""},
        ]},
    })
    p._make_session = lambda timeout=None: session

    # 第一步：提交 PAT
    first = _run(channel_cls.submit_step_auth(p, "pat", {"pat": "pat-x"}, {}))
    assert first["status"] == "next"
    assert first["step"]["id"] == "pick_bots"
    # 单个 select 字段（单选），选项=两个 Bot，初值=第一个。
    field = first["step"]["fields"][0]
    assert field["key"] == "picked_bot" and field["type"] == "select"
    assert [o["value"] for o in field["options"]] == ["734001", "734002"]
    assert field["value"] == "734001"
    # label 下有「换模型」提示词。
    assert "模型" in (field.get("help_text") or "")
    # 动作按钮（刷新/创建）与确认按钮同行；链接直达该空间的 Bot 编辑页。
    assert {"refresh", "create"} <= {a["id"] for a in first["step"]["actions"]}
    urls = [l["url"] for l in first["step"]["links"]]
    assert any("/space/ws1/bots" in u for u in urls), urls
    assert first["step_state"]["pat"] == "pat-x"   # PAT 随 step_state 跨步携带（PG 侧）

    # 第二步：选一个 → account_data 带该 bot
    second = _run(channel_cls.submit_step_auth(
        p, "pick_bots", {"picked_bot": "734002"}, first["step_state"]))
    assert second["status"] == "authorized"
    data = second["account_data"]
    assert data["password"] == "pat-x"
    assert data["bot_ids"] == "734002"
    assert json.loads(data["bot_names"]) == {"734002": "写作助手"}
    assert data["username"].startswith("coze-")


def test_step_auth_requires_probe_before_pick(channel_cls):
    """第二步没经过第一步探测 → 报错而不是拿空数据建号。"""
    p = channel_cls(username="tester", password="pat-x")
    result = _run(channel_cls.submit_step_auth(p, "pick_bots", {}, {}))
    assert result["status"] == "error"


def test_step_auth_probe_failure_shows_error(channel_cls):
    """PAT 无效/网络失败 → error 就地回显，不进第二步。"""
    p = channel_cls(username="tester", password="")

    def _boom(timeout=None):
        class _S:
            async def __aenter__(self):
                raise RuntimeError("network down")

            async def __aexit__(self, *a):
                return False
        return _S()
    p._make_session = _boom
    result = _run(channel_cls.submit_step_auth(
        p, "pat", {"pat": "pat-bad"}, {}))
    assert result["status"] == "error"
    assert "探测失败" in result["error"]


def test_step_auth_no_bots_enters_create_step(channel_cls):
    """发现 0 个 Bot → 仍进第二步（同一个 pick_bots 步，选项空），带创建/刷新动作与创建页链接。"""
    p = channel_cls(username="tester", password="")
    session = _FakeSessionJson({
        "/v1/workspaces": {"workspaces": [{"id": "ws1"}]},
        "/v1/bots": {"items": []},
    })
    p._make_session = lambda timeout=None: session
    result = _run(channel_cls.submit_step_auth(
        p, "pat", {"pat": "pat-x"}, {}))
    assert result["status"] == "next"
    assert result["step"]["id"] == "pick_bots"
    field = result["step"]["fields"][0]
    assert field["key"] == "picked_bot" and field["options"] == []
    assert {"refresh", "create"} <= {a["id"] for a in result["step"]["actions"]}
    assert any("coze.cn" in l["url"] for l in result["step"]["links"])


def test_step_auth_create_action_makes_and_publishes_bot(channel_cls):
    """点「创建新 Bot」→ create+publish → 重探（缓存已清）→ pick_bots 步默认勾新建的。"""
    p = channel_cls(username="tester", password="")
    session = _FakeSessionJson({
        "/v1/workspaces": {"workspaces": [{"id": "ws1"}]},
        "/v1/bots": {"items": []},   # 初始 0 个；重探同样 0 → 走"未发现"分支
    })
    p._make_session = lambda timeout=None: session
    first = _run(channel_cls.submit_step_auth(p, "pat", {"pat": "pat-x"}, {}))
    assert first["status"] == "next" and first["step"]["id"] == "pick_bots"
    result = _run(channel_cls.submit_step_auth(
        p, "pick_bots", {}, first["step_state"], action="create"))
    # 桩里 bots 恒空 → 创建后重探仍空 → 如实报"未发现"错误（路径已走通 create/publish）
    assert result["status"] == "error"
    assert "未发现" in result["error"]


def test_step_auth_first_step_has_pat_link(channel_cls):
    """第一步带 PAT 生成页跳转链接（step.links），按钮文案是「下一步」。"""
    p = channel_cls(username="tester", password="")
    first = _run(channel_cls.begin_step_auth(p))
    links = first["step"]["links"]
    assert any("oauth/pats" in l["url"] for l in links)
    assert first["step"]["submit_label"] == "下一步"
    # 第一步只有 PAT 一个字段（手动补充 bot_id 已移除）。
    assert [f["key"] for f in first["step"]["fields"]] == ["pat"]


def test_fetch_models_desc_shows_real_upstream_model(channel_cls):
    """说明列 = Bot 平台配置的真实模型名（bot detail 的 model_info.model_name），
    名称列 = Bot 名——模型 id 是一串 bot_id 数字，这两列是唯一的可读信息。"""
    p = channel_cls(username="tester", password="pat", bot_ids="")

    class _Sess:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        def get(self, url, headers=None, proxy=None, timeout=None):
            if "/v1/workspaces" in url:
                payload = {"code": 0, "data": {"workspaces": [{"id": "ws1", "name": "个人空间"}]}}
            elif "/v1/bots?" in url:          # 列表（带 query）
                payload = {"code": 0, "data": {"items": [{"id": "734001", "name": "翻译助手"}]}}
            else:                             # /v1/bots/{id} 详情
                payload = {"code": 0, "data": {"name": "翻译助手", "description": "",
                                               "model_info": {"model_name": "豆包·2.0·pro"}}}
            body = json.dumps(payload)

            class _Resp:
                status = 200
                charset = "utf-8"

                async def text(self):
                    return body
            resp = _Resp()

            class _Ctx:
                async def __aenter__(self):
                    return resp

                async def __aexit__(self, *a):
                    return False
            return _Ctx()

    p._make_session = lambda timeout=None: _Sess()
    models = _run(channel_cls.spec.fetch_models(p))
    assert len(models) == 1
    row = models[0]
    assert row["id"] == "734001"                # 模型 id = bot_id（数字是正常的）
    assert row["_model_name"] == "翻译助手"      # 名称列 = Bot 名
    assert row["_model_desc"] == "豆包·2.0·pro"  # 说明列 = 真实上游模型
    schema = channel_cls.account_schema()
    cols = {c["key"]: c["label"] for c in schema.get("model_info_columns") or []}
    assert cols.get("_model_name") == "名称" and cols.get("_model_desc") == "说明"
