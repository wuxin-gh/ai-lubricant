from pathlib import Path
p=Path('tests/test_builtin_tool_store.py')
s=p.read_text(encoding='utf-8')

# 新模型：resolve_external_cdp_client 直接从 resolved.target 校验，不再查 get_resource。
start=s.index('# ── 外部 MCP token 目标解析')
end=s.index('def _patch_token', start)
new_doc='''# ── 外部 MCP token 目标解析：CDP token 必须绑已启用的客户端资源 ─────────────────
#
# resolve_external_cdp_client / resolve_mail_resource_id 都先 resolve_token 拿到
# (kind=resource, target=资源DTO, token行)，再校验 target 是启用的 cdp_client /
# mail_account。用 monkeypatch 替掉 resolve_token（不触库），只锁「谁能过、谁被拒」。


'''
s=s[:start]+new_doc+s[end:]

start=s.index('def test_external_cdp_resolves_bound_client(')
new_block='''def test_external_cdp_resolves_bound_client(monkeypatch):
    resolved = {
        "kind": "resource",
        "target": {"id": 42, "resource_type": "cdp_client", "enabled": True, "token_hash": "abc"},
        "token": {"target_type": "external", "target_id": "42"},
    }
    _patch_token(monkeypatch, resolved=resolved)
    assert _run(store.resolve_external_cdp_client("tok")) == "42"


def test_external_cdp_rejects_disabled_or_tokenless_client(monkeypatch):
    resolved = {
        "kind": "resource",
        "target": {"id": 42, "resource_type": "cdp_client", "enabled": False, "token_hash": "abc"},
        "token": {"target_type": "external", "target_id": "42"},
    }
    _patch_token(monkeypatch, resolved=resolved)
    assert _run(store.resolve_external_cdp_client("tok")) is None


def test_external_cdp_rejects_non_cdp_resource(monkeypatch):
    resolved = {
        "kind": "resource",
        "target": {"id": 42, "resource_type": "device", "enabled": True, "token_hash": "abc"},
        "token": {"target_type": "external", "target_id": "42"},
    }
    _patch_token(monkeypatch, resolved=resolved)
    assert _run(store.resolve_external_cdp_client("tok")) is None


def test_external_cdp_rejects_non_external_token(monkeypatch):
    resolved = {
        "kind": "resource",
        "target": {"id": 42, "resource_type": "cdp_client", "enabled": True, "token_hash": "abc"},
        "token": {"target_type": "agent", "target_id": "42"},
    }
    _patch_token(monkeypatch, resolved=resolved)
    assert _run(store.resolve_external_cdp_client("tok")) is None


def test_mail_resource_resolves_only_mail_kind(monkeypatch):
    resolved = {
        "kind": "resource",
        "target": {"id": 7, "resource_type": "mail_account", "enabled": True},
        "token": {"target_type": "external", "target_id": None},
    }
    _patch_token(monkeypatch, resolved=resolved)
    assert _run(store.resolve_mail_resource_id("tok")) == 7

    resolved = {
        "kind": "resource",
        "target": {"id": 42, "resource_type": "cdp_client", "enabled": True, "token_hash": "abc"},
        "token": {"target_type": "external", "target_id": "42"},
    }
    _patch_token(monkeypatch, resolved=resolved)
    assert _run(store.resolve_mail_resource_id("tok")) is None
'''
s=s[:start]+new_block
p.write_text(s, encoding='utf-8')
print('external tests rewritten')
