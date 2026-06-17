import platform

from providers.mimocode_free import MimoCodeFreeProvider


def test_provider_has_correct_constants():
    assert MimoCodeFreeProvider.PROVIDER_NAME == "mimocode-free"
    assert MimoCodeFreeProvider.BASE_URL == "https://api.xiaomimimo.com"
    assert MimoCodeFreeProvider.auto_update_models is False
    assert MimoCodeFreeProvider.SUPPORTED_MODELS == ["mimo-auto"]


def test_fingerprint_is_deterministic_for_same_username(monkeypatch):
    monkeypatch.setattr(platform, "node", lambda: "host")
    monkeypatch.setattr(platform, "system", lambda: "Windows")
    monkeypatch.setattr(platform, "machine", lambda: "AMD64")
    monkeypatch.setenv("USERNAME", "alice")

    p1 = MimoCodeFreeProvider("alice", "")
    p2 = MimoCodeFreeProvider("alice", "")
    assert p1._generate_fingerprint() == p2._generate_fingerprint()


def test_fingerprint_changes_with_different_username(monkeypatch):
    monkeypatch.setattr(platform, "node", lambda: "host")
    monkeypatch.setattr(platform, "system", lambda: "Windows")
    monkeypatch.setattr(platform, "machine", lambda: "AMD64")
    monkeypatch.setenv("USERNAME", "alice")
    p1 = MimoCodeFreeProvider("alice", "")
    fp1 = p1._generate_fingerprint()

    monkeypatch.setenv("USERNAME", "bob")
    p2 = MimoCodeFreeProvider("bob", "")
    fp2 = p2._generate_fingerprint()
    assert fp1 != fp2


def test_device_id_overrides_fingerprint():
    provider = MimoCodeFreeProvider("alice", "", device_id="fixed-device")
    assert provider._generate_fingerprint() == "fixed-device"
