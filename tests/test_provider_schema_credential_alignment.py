"""校验 provider 的 account_schema 声明的凭据字段与 __init__ 实际读取的 kwargs 一致。

背景：schema 只是「告诉前端表单显示哪些输入框」的元数据；前端只会把 schema 声明的
字段名写回 DB 账号行。若 schema 声明字段 A、但 __init__/运行时读的是字段 B，就会出现
「前端改了不生效」甚至「界面根本无法录入真凭据」。xiaomi/gemini/puter 曾因继承 base 的
password-only schema、却在 __init__ 读 cookies/secure_1psid/token 而完全无法在界面配置。

这里锁定这三个渠道的 schema 字段集合，防止未来改 __init__ 字段名却漏改 schema 再次错配。
"""
from providers.xiaomi import XiaomiProvider
from providers.gemini import GeminiProvider
from providers.puter import PuterProvider


def _schema_field_keys(provider_cls) -> set[str]:
    return {f["key"] for f in provider_cls.account_schema()["fields"]}


def test_xiaomi_schema_declares_cookies():
    # XiaomiProvider.__init__ 读 cookies（无 password 兜底），schema 必须声明它。
    assert "cookies" in _schema_field_keys(XiaomiProvider)


def test_gemini_schema_declares_secure_psid_fields():
    # GeminiProvider.__init__ 读 secure_1psid / secure_1psidts（无 password 兜底）。
    keys = _schema_field_keys(GeminiProvider)
    assert {"secure_1psid", "secure_1psidts"} <= keys


def test_puter_schema_declares_token():
    # PuterProvider.__init__ 读 token（无 password 兜底）。
    assert "token" in _schema_field_keys(PuterProvider)
