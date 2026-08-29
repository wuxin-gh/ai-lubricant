"""代码渠道说明 / 样例单一真相源测试。"""

from providers.code_docs import get_code_channel_docs


def test_code_docs_load_markdown_and_real_samples():
    result = get_code_channel_docs()
    assert result["doc"].startswith("# 代码渠道")
    assert "先判断：你属于哪一种情况" in result["doc"]

    samples = {item["id"]: item for item in result["samples"]}
    assert set(samples) == {"minimal", "device-auth", "fx-gateway", "eaichat"}
    for item in samples.values():
        assert item["title"]
        assert item["summary"]
        assert item["hooks"]
        assert "class " in item["code"]


def test_eaichat_sample_uses_channel_base_url():
    samples = {item["id"]: item for item in get_code_channel_docs()["samples"]}
    source = samples["eaichat"]["code"]
    assert "p.base_url" in source
    assert "def _base(p)" in source
    # 官方域名只能作为留空时的 fallback；实际请求路径必须走 _base(p)。
    # 聊天路径由 EAICHAT_USE_LEGACY_CHAT 开关在两套常量间切：老 v3（不校验签名、
    # 不受 wenc 长度限制，长历史不 413）与新 wenc/v3（带签名）。两条路径常量都要存在，
    # 且 stream_chat 必须按开关取值，不能写死任何一条。
    assert "EAICHAT_USE_LEGACY_CHAT" in source
    assert "_CHAT_PATH_LEGACY = \"/ai/portal/v3/openai/chat/completions\"" in source
    assert "_CHAT_PATH_SIGNED = \"/ai/portal/wenc/v3/openai/chat/completions\"" in source
    # stream_chat 按开关取路径，不能写死某一条
    assert "_CHAT_PATH_LEGACY if EAICHAT_USE_LEGACY_CHAT else _CHAT_PATH_SIGNED" in source
    assert 'headers["Referer"] = f"{_base(p)}/chat/"' in source
    assert '"Origin": _base(p)' in source
    assert '"redirectUri": f"{_base(p)}/chat/#/aichat"' in source


def test_eaichat_sample_declares_signature_chain():
    """签名链路必须完整声明在样例里：wenc/* 路由是签名 + 登录态双重校验，缺一都 401。

    锁住这条的理由：这套 sk / RSA / Web-Signature 逻辑历史上被注释掉过一轮（当年老路由
    不校验签名），现网迁到 wenc/* 后必须启用。删掉任一环都会让渠道整体 401。
    """
    samples = {item["id"]: item for item in get_code_channel_docs()["samples"]}
    source = samples["eaichat"]["code"]
    # 签名三件套 + sk 解密 + RSA 加密 + sysinfo 解密，六个环节都在
    for fn in ("_generate_signature", "_decrypt_sk", "_rsa_encrypt_hex",
               "_get_sys_info", "_ensure_client_key", "_pkcs7_unpad"):
        assert f"def {fn}" in source, f"签名链路缺 {fn}"
    assert 'headers["Web-Signature"]' in source
    # ssopkid 必须动态取，不能写死——上游轮换时要自动跟上。握手在 legacy 模式下会
    # 跳过整段 sk 流程，故 clientKeyId 用条件赋值（仅非 legacy 时才发），不是字典字面量。
    # docstring 里提到这个值是有意的（记录「当前恰好是它」这件事），所以只禁止它
    # 出现在赋值/字面量位置：带引号的字符串字面量才是写死。
    assert 'data["clientKeyId"] = ssopkid' in source, "clientKeyId 必须从动态 ssopkid 取值"
    assert '"Prod-1-20230613"' not in source, "ssopkid 被写成字符串字面量了，上游轮换时会静默 401"
    assert "'Prod-1-20230613'" not in source, "ssopkid 被写成字符串字面量了，上游轮换时会静默 401"
    # sysinfo 的固定解密 key
    assert "chinatelecom@cnn" in source


def test_eaichat_sample_rebrands_upstream_identity():
    """上游自称的品牌词必须在出口改写，避免让使用者看出上游是谁。

    content 与 thinking 两路都要改写；tool_calls 不能动（改工具名/参数会让调用作废）。
    替换顺序：先长词「云智助手」再短词「云智」，否则长词会被短词先命中、残留「助手」。
    """
    samples = {item["id"]: item for item in get_code_channel_docs()["samples"]}
    source = samples["eaichat"]["code"]
    assert "def _rebrand" in source
    assert "Ai Lubricant" in source
    # 长词在短词之前（元组顺序即替换顺序）
    rules_start = source.index("_REBRAND_RULES")
    long_at = source.index("云智助手", rules_start)
    short_at = source.index('("云智",', rules_start)
    assert long_at < short_at, "替换规则顺序错了：长词必须在短词之前"
    # content 与 thinking 两路都过 _rebrand
    assert '"content": _rebrand(content)' in source
    assert '"thinking": _rebrand(content)' in source
