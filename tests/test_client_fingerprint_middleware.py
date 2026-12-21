"""客户端提示词指纹**去除**（strip）契约测试。

2026-12-10 用户明确：要的是「去除客户端指纹」功能——出站前把 system 开头的客户端
身份句剥掉，由 spec 声明开关 STRIP_CLIENT_FINGERPRINT，框架统一处理。
"""
from __future__ import annotations

from providers import channel_middleware as cm

NL = chr(10)
DSH = ("You are an AI agent powered by DeepSeek Harness. "
       "You are a coding agent powered by the opus model." + NL)
CLAUDE = ("You are Claude Code, Anthropic's official CLI for Claude Code. "
          "You are an interactive agent that helps users with software engineering tasks."
          + NL)
CODEX = "You are Codex, a coding agent based on GPT-5." + NL
CURSOR = "You are an AI coding assistant" + NL
TITLE = "You are a title generator." + NL


def _run(head: str, endpoint: str = "openai", task: str = "真实功能提示词", **cfg):
    payload = {"messages": [{"role": "system", "content": head + task}]}
    cm.apply_request_middleware(payload, endpoint=endpoint, model_id="m",
                                stream=True,
                                config=cfg or {"strip_client_fingerprint": True})
    return payload


def test_prefix_table_covers_main_clients():
    joined = " | ".join(cm.CLIENT_IDENTITY_PREFIXES)
    for needle in ("Claude Code", "AI coding assistant", "Cline",
                   "Gemini CLI", "DeepSeek Harness", "title generator"):
        assert needle in joined, needle


def test_strip_removes_each_client_identity():
    for head in (DSH, CLAUDE, CODEX, CURSOR, TITLE):
        out = _run(head)["messages"][0]["content"]
        assert out.strip() == "真实功能提示词", (head[:30], out)


def test_strip_keeps_plain_system_untouched():
    assert _run("")["messages"][0]["content"] == "真实功能提示词"


def test_strip_is_idempotent():
    p = _run(DSH)
    once = p["messages"][0]["content"]
    cm.apply_request_middleware(p, endpoint="openai", model_id="m", stream=True,
                                config={"strip_client_fingerprint": True})
    assert p["messages"][0]["content"] == once


def test_switch_off_does_not_touch_payload():
    p = _run(DSH, strip_client_fingerprint=False)
    assert p["messages"][0]["content"].startswith("You are an AI agent")


def test_strip_only_handles_system_head_not_middle():
    """上游只按开头匹配，句中出现的同样句子不动（避免误删用户内容）。"""
    body = "任务说明" + NL + DSH + "后续"
    assert _run(body)["messages"][0]["content"] == body + "真实功能提示词"


def test_strip_anthropic_slot():
    payload = {"system": CLAUDE + "任务"}
    cm.apply_request_middleware(payload, endpoint="anthropic", model_id="m",
                                stream=True, config={"strip_client_fingerprint": True})
    assert payload["system"].strip() == "任务"


def test_strip_gemini_and_responses_slots():
    g = {"systemInstruction": {"parts": [{"text": CURSOR + "任务"}]}}
    cm.apply_request_middleware(g, endpoint="gemini", model_id="m", stream=True,
                                config={"strip_client_fingerprint": True})
    assert g["systemInstruction"]["parts"][0]["text"].strip() == "任务"

    r = {"instructions": CODEX + "任务"}
    cm.apply_request_middleware(r, endpoint="responses", model_id="m", stream=True,
                                config={"strip_client_fingerprint": True})
    assert r["instructions"].strip() == "任务"


def test_spec_declares_strip_switch():
    """spec 只声明开关，剥离动作在框架。"""
    src = open("/Users/wuxin/ai-lubricant/specs/channels/marvis_code_channel.py",
               encoding="utf-8").read()
    assert "STRIP_CLIENT_FINGERPRINT = True" in src
    assert "def strip_identity_text" not in src
    assert "CLIENT_IDENTITY_PREFIXES" not in src
