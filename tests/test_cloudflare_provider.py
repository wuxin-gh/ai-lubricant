from providers.cloudflare import CloudflareProvider
from rate_limiter import ModelClientPool


def test_cloudflare_builds_account_scoped_urls_from_account_id():
    provider = CloudflareProvider(
        "user@example.com",
        "cf-token",
        account_id="acc123",
        base_url="",
        models_path="",
    )

    assert provider.is_init() is True
    assert provider.base_url == "https://api.cloudflare.com/client/v4/accounts/acc123/ai/v1"
    assert provider._chat_url() == "https://api.cloudflare.com/client/v4/accounts/acc123/ai/v1/chat/completions"
    assert provider.models_path == "https://api.cloudflare.com/client/v4/accounts/acc123/ai/models/search"
    assert provider._url(provider.models_path) == "https://api.cloudflare.com/client/v4/accounts/acc123/ai/models/search"


def test_cloudflare_extracts_nested_models_and_prefers_cf_model_ids():
    raw = CloudflareProvider._extract_raw_models({
        "success": True,
        "result": {
            "models": [
                {"id": "internal-id", "name": "@cf/meta/llama-3.1-8b-instruct"},
                {"id": "@cf/moonshotai/kimi-k2.6", "name": "Kimi K2"},
            ]
        },
    })
    provider = CloudflareProvider("user@example.com", "cf-token", account_id="acc123")

    models = provider._normalize_models(raw)

    assert [m["id"] for m in models] == [
        "@cf/meta/llama-3.1-8b-instruct",
        "@cf/moonshotai/kimi-k2.6",
    ]
    assert models[0]["cloudflare_id"] == "internal-id"


def test_cloudflare_provider_maps_public_model_to_upstream_for_direct_account_tests(monkeypatch):
    # 渠道=内存对象后不再有全局 _model_upstream_map；resolve_upstream_id 现读 Channel.models。
    # 直接 patch 访问器等价覆盖单模型映射。
    monkeypatch.setattr(
        ModelClientPool,
        "resolve_upstream_id",
        classmethod(
            lambda cls, provider, model_id: "@cf/moonshotai/kimi-k2.6"
            if (provider, model_id) == ("cloudflare", "kimi-k2.6")
            else model_id
        ),
    )
    provider = CloudflareProvider("user@example.com", "cf-token", account_id="acc123")

    payload = provider._build_openai_payload("kimi-k2.6", [{"role": "user", "content": "hi"}], False)

    assert payload["model"] == "@cf/moonshotai/kimi-k2.6"
