"""Tests for the node control service's public binary mirror.

Self-upgrade URLs and the docker one-click install scripts use the control
service's own public origin, so these routes must be mounted there rather than
only on the data service.
"""
from __future__ import annotations

from fastapi import FastAPI
from starlette.testclient import TestClient

from node_server import binaries


def _client() -> TestClient:
    app = FastAPI()
    app.include_router(binaries.build_public_binaries_router())
    return TestClient(app)


def test_node_binary_is_served_from_control_plane(tmp_path, monkeypatch):
    binary = tmp_path / "node-execution-windows-amd64.exe"
    binary.write_bytes(b"windows-node-binary")
    monkeypatch.setattr(binaries, "resolve_node_bin_dir", lambda: tmp_path)

    response = _client().get(
        "/api/v1/public/nodes/binaries/node-execution-windows-amd64.exe"
    )

    assert response.status_code == 200
    assert response.content == b"windows-node-binary"
    assert "node-execution-windows-amd64.exe" in response.headers["content-disposition"]


def test_missing_or_non_whitelisted_binary_is_rejected(tmp_path, monkeypatch):
    monkeypatch.setattr(binaries, "resolve_node_bin_dir", lambda: tmp_path)
    client = _client()

    missing = client.get(
        "/api/v1/public/nodes/binaries/node-execution-linux-amd64"
    )
    disallowed = client.get("/api/v1/public/nodes/binaries/config.json")

    assert missing.status_code == 404
    assert disallowed.status_code == 404


def test_binary_path_traversal_is_rejected(tmp_path, monkeypatch):
    outside = tmp_path.parent / "env.ini"
    outside.write_text("NODE_CONTROL_TOKEN=must-not-leak", encoding="utf-8")
    monkeypatch.setattr(binaries, "resolve_node_bin_dir", lambda: tmp_path)
    client = _client()

    for name in ("../../env.ini", "%2e%2e%2f%2e%2e%2fenv.ini", "sub/config.json"):
        response = client.get(f"/api/v1/public/nodes/binaries/{name}")
        assert response.status_code == 404, name
        assert "must-not-leak" not in response.text


def test_docker_artifacts_are_served_from_control_plane():
    client = _client()

    dockerfile = client.get("/api/v1/public/nodes/docker/Dockerfile")
    assert dockerfile.status_code == 200
    assert "node-execution" in dockerfile.text
    assert "agent-compose-node-management" in dockerfile.text

    entrypoint = client.get("/api/v1/public/nodes/docker/entrypoint.sh")
    assert entrypoint.status_code == 200
    assert "AGENT_COMPOSE_NODE_ROLE" in entrypoint.text


def test_non_whitelisted_docker_artifact_is_rejected():
    client = _client()

    response = client.get("/api/v1/public/nodes/docker/config.json")

    assert response.status_code == 404
    assert "not found" in response.text.lower()
