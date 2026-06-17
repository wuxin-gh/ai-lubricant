from providers.mimocode_free import MimoCodeFreeProvider


def test_provider_has_correct_constants():
    assert MimoCodeFreeProvider.PROVIDER_NAME == "mimocode-free"
    assert MimoCodeFreeProvider.BASE_URL == "https://api.xiaomimimo.com"
    assert MimoCodeFreeProvider.auto_update_models is False
    assert MimoCodeFreeProvider.SUPPORTED_MODELS == ["mimo-auto"]