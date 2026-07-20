"""Regression tests for the built-in mail MCP client and adapter."""
import asyncio
import os
import sys

import pytest

_proj = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _proj not in sys.path:
    sys.path.insert(0, _proj)

from mcp_builtin.mail.client import normalize_mail, parse_mail_body
from mcp_runtime.builtin_plugins import mail_plugin
from mcp_runtime.plugin_loader import PluginContext, PluginRegistrar


MIME_SAMPLE = """From: sender@example.com
To: target@example.com
Subject: hello
MIME-Version: 1.0
Content-Type: multipart/alternative; boundary=mail-boundary

--mail-boundary
Content-Type: text/plain; charset=utf-8

Plain body
--mail-boundary
Content-Type: text/html; charset=utf-8

<b>HTML body</b>
--mail-boundary--
"""


def test_parse_mail_body_extracts_text_and_html():
    text, html = parse_mail_body(MIME_SAMPLE)
    assert text.strip() == "Plain body"
    assert html.strip() == "<b>HTML body</b>"


def test_normalize_mail_preserves_original_message_source():
    normalized = normalize_mail({"raw": MIME_SAMPLE, "address": "source@example.com", "subject": "hello"})
    assert normalized["raw"] == MIME_SAMPLE
    assert normalized["raw_content"] == MIME_SAMPLE
    assert normalized["text_content"].strip() == "Plain body"
    assert normalized["html_content"].strip() == "<b>HTML body</b>"


def test_normalize_mail_uses_direct_content_without_raw():
    normalized = normalize_mail({"content": "验证码：123456", "title": "登录验证码"})
    assert normalized["text_content"] == "验证码：123456"
    assert normalized["subject"] == "登录验证码"


def test_normalize_mail_received_address_from_to_header():
    normalized = normalize_mail({"raw": MIME_SAMPLE, "address": "login@example.com"})
    assert normalized["received_address"] == "target@example.com"


def test_normalize_mail_received_address_falls_back_to_upstream_address():
    normalized = normalize_mail({"content": "验证码", "address": "login@example.com"})
    assert normalized["received_address"] == "login@example.com"


def test_normalize_mail_repairs_mojibake_and_derives_text_from_html():
    normalized = normalize_mail({
        "subject": "ä¸­æ–‡ä¸»é¢˜",
        "html": "<div>ä¸­æ–‡æ­£æ–‡<br>123456</div>",
    })
    assert normalized["subject"] == "中文主题"
    assert "中文正文" in normalized["html_content"]
    assert "中文正文" in normalized["text_content"]
    assert "123456" in normalized["text_content"]


def test_normalize_mail_decodes_encoded_subject_and_gb18030_body():
    body = "中文正文".encode("gb18030")
    import base64
    raw = (
        "Subject: =?UTF-8?B?5Lit5paH5Li76aKY?=\n"
        "Content-Type: text/plain; charset=gb18030\n"
        "Content-Transfer-Encoding: base64\n\n"
        + base64.b64encode(body).decode("ascii")
    )
    normalized = normalize_mail({"raw": raw})
    assert normalized["subject"] == "中文主题"
    assert normalized["text_content"].strip() == "中文正文"



def test_mail_plugin_registers_dynamic_address_schema():
    reg = PluginRegistrar("mail")
    mail_plugin.register(reg)
    assert [tool.name for tool in reg.tools] == ["mail_list"]
    assert [action.name for action in reg.actions] == ["query_messages"]
    schema = reg.tools[0].params
    assert schema["required"] == ["address"]
    assert "enum" not in schema["properties"]["address"]


def test_mail_plugin_maps_alias_to_source_and_keeps_received_address_from_to_header(monkeypatch):
    class FakeSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

    # 上游按映射后的源邮箱查询；normalize_mail 会从 To 头解出实际收件邮箱。
    async def fake_list_mail(self, session, **kwargs):
        assert kwargs["address"] == "source@qq.com"
        return [normalize_mail({"raw": (
            "From: sender@example.com\n"
            "To: box+auto=810344058=xx.xin@qq.com\n"
            "Subject: code\n\n"
            "1234"
        )})]

    monkeypatch.setattr(mail_plugin.MailClient, "list_mail", fake_list_mail)
    ctx = PluginContext(plugin_name="mail", resources={"upstream_accounts": [{
        "enabled": True,
        "username": "login@example.com",
        "password": "secret",
        "base_url": "https://mail.example.com",
        "secret_key": "key",
        "addresses": [{"address": "target@cc.com", "source_address": "source@qq.com"}],
    }]})
    ctx.http_session = lambda: FakeSession()  # type: ignore[method-assign]

    result = asyncio.run(mail_plugin._mail_list({"address": "target@cc.com"}, ctx))
    # received_address 来自邮件 To 头（实际收件邮箱），而非映射的源邮箱。
    assert result["messages"][0]["received_address"] == "box+auto=810344058=xx.xin@qq.com"
    assert result["messages"][0]["requested_address"] == "target@cc.com"


def test_mail_plugin_received_address_falls_back_to_query_address_without_to_header(monkeypatch):
    class FakeSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

    async def fake_list_mail(self, session, **kwargs):
        assert kwargs["address"] == "source@qq.com"
        return [normalize_mail({"subject": "code", "content": "1234"})]

    monkeypatch.setattr(mail_plugin.MailClient, "list_mail", fake_list_mail)
    ctx = PluginContext(plugin_name="mail", resources={"upstream_accounts": [{
        "enabled": True,
        "username": "login@example.com",
        "password": "secret",
        "base_url": "https://mail.example.com",
        "secret_key": "key",
        "addresses": [{"address": "target@cc.com", "source_address": "source@qq.com"}],
    }]})
    ctx.http_session = lambda: FakeSession()  # type: ignore[method-assign]

    result = asyncio.run(mail_plugin._mail_list({"address": "target@cc.com"}, ctx))
    # 邮件缺少 To 头时，received_address 回退到本次查询替换后的源邮箱。
    assert result["messages"][0]["received_address"] == "source@qq.com"


def test_mail_action_allows_empty_address_for_selected_config(monkeypatch):
    class FakeSession:
        async def __aenter__(self): return self
        async def __aexit__(self, *_args): return False

    async def fake_list_mail(self, session, **kwargs):
        assert kwargs["address"] is None
        return []

    monkeypatch.setattr(mail_plugin.MailClient, "list_mail", fake_list_mail)
    ctx = PluginContext(plugin_name="mail", resources={"upstream_accounts": [{
        "id": 7, "enabled": True, "username": "u", "password": "p",
        "base_url": "https://mail.example.com", "secret_key": "s", "addresses": [],
    }]})
    ctx.http_session = lambda: FakeSession()  # type: ignore[method-assign]
    result = asyncio.run(mail_plugin._query_messages_action({"config_id": 7, "address": ""}, ctx))
    assert result["messages"] == []
    assert result["received_address"] == ""


def test_registrar_allows_same_name_across_capability_kinds():
    reg = PluginRegistrar("test")

    async def handler(args, ctx): return args

    reg.tool("shared")(handler)
    reg.action("shared")(handler)
    reg.view("shared")(handler)
    with pytest.raises(Exception, match="duplicate action name"):
        reg.action("shared")(handler)



    ctx = PluginContext(plugin_name="mail", resources={"upstream_accounts": []})
    with pytest.raises(ValueError, match="未找到已启用的邮箱配置"):
        asyncio.run(mail_plugin._mail_list({"address": "missing@example.com"}, ctx))
