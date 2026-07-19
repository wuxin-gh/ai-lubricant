import asyncio
import time

import admin


def _auth_record(provider="scanner-test"):
    return {
        "provider": provider,
        "task_type": "device_code",
        "status": "pending",
        "poll_params": {"state": "upstream-state"},
        "interval": 7,
        "next_poll_at": 10,
        "expires_at": time.time() + 300,
        "account": {},
    }


def test_poll_one_auth_task_persists_terminal_provider_error(monkeypatch):
    state = "terminal-error-state"
    record = _auth_record()
    instance_key = f"{record['provider']}:{state}"
    persisted = []

    class Provider:
        async def poll_device_flow(self, poll_params):
            return {"status": "error", "error": "无 Copilot 订阅"}

    provider = Provider()
    admin._auth_scanner_instances[instance_key] = provider

    async def read_config(provider_name):
        return {}

    async def set_state(auth_state, data):
        persisted.append((auth_state, dict(data)))

    monkeypatch.setattr(admin, "_read_provider_config", read_config)
    monkeypatch.setattr(admin, "_build_scanner_instance", lambda *args, **kwargs: provider)
    monkeypatch.setattr(admin, "_set_account_auth_state", set_state)

    asyncio.run(admin._poll_one_auth_task(state, record))

    assert record["status"] == "error"
    assert record["error"] == "无 Copilot 订阅"
    assert record["next_poll_at"] == 10
    assert persisted == [(state, record)]
    assert instance_key not in admin._auth_scanner_instances


def test_poll_one_auth_task_keeps_timeout_retryable(monkeypatch):
    state = "timeout-state"
    record = _auth_record()
    instance_key = f"{record['provider']}:{state}"
    persisted = []

    class Provider:
        async def poll_device_flow(self, poll_params):
            raise asyncio.TimeoutError

    provider = Provider()
    admin._auth_scanner_instances[instance_key] = provider

    async def read_config(provider_name):
        return {}

    async def set_state(auth_state, data):
        persisted.append((auth_state, dict(data)))

    monkeypatch.setattr(admin, "_read_provider_config", read_config)
    monkeypatch.setattr(admin, "_build_scanner_instance", lambda *args, **kwargs: provider)
    monkeypatch.setattr(admin, "_set_account_auth_state", set_state)

    before = time.time()
    asyncio.run(admin._poll_one_auth_task(state, record))

    assert record["status"] == "pending"
    assert record["next_poll_at"] >= before + record["interval"] - 0.1
    assert "error" not in record
    assert persisted == [(state, record)]
    assert admin._auth_scanner_instances[instance_key] is provider

    admin._auth_scanner_instances.pop(instance_key, None)
