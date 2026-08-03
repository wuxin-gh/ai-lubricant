"""Mode capability matching tests for node session selection.

Pure tests intentionally exercise the matcher without importing the unrelated
node-service integration test module. That keeps capability scheduling coverage
independent of node onboarding/storage fixtures.
"""
from __future__ import annotations

from types import SimpleNamespace

from node_server import agentcompose_v2_pb2 as pb
from node_server.service import _node_mode_satisfies_spec


def _conn(caps: pb.NodeCapabilities | None):
    return SimpleNamespace(capabilities=caps)


def _spec(provider: str, mode: str = ""):
    return pb.NodeCreateSession(provider=provider, mode=mode)


def _caps_with_modes(provider="opencode", modes=("plan", "build")):
    caps = pb.NodeCapabilities(os="linux", arch="amd64", providers=[provider])
    editor = caps.editors.add(provider=provider, version="test", probe_status="ok")
    for mode in modes:
        editor.modes.add(id=mode, label=mode, source="probe")
    return caps


def test_advertised_mode_matches_provider():
    reason, ok = _node_mode_satisfies_spec(
        _conn(_caps_with_modes()), _spec("opencode", "plan")
    )
    assert ok is True
    assert reason == ""


def test_requested_mode_rejects_unadvertised_mode_with_available_values():
    reason, ok = _node_mode_satisfies_spec(
        _conn(_caps_with_modes(modes=("edit",))), _spec("opencode", "plan")
    )
    assert ok is False
    assert "plan" in reason
    assert "edit" in reason


def test_mode_match_is_provider_scoped_and_case_insensitive_for_provider():
    caps = _caps_with_modes(provider="OpenCode", modes=("build",))
    reason, ok = _node_mode_satisfies_spec(_conn(caps), _spec("opencode", "build"))
    assert ok is True
    assert reason == ""


def test_empty_mode_keeps_legacy_default_behavior():
    # Nodes registered before editors[] existed retain provider-only scheduling
    # when callers ask for the editor's own default mode.
    caps = pb.NodeCapabilities(os="linux", arch="amd64", providers=["claude"])
    reason, ok = _node_mode_satisfies_spec(_conn(caps), _spec("claude"))
    assert ok is True
    assert reason == ""


def test_explicit_mode_rejects_legacy_node_without_editor_capabilities():
    caps = pb.NodeCapabilities(os="linux", arch="amd64", providers=["claude"])
    reason, ok = _node_mode_satisfies_spec(_conn(caps), _spec("claude", "plan"))
    assert ok is False
    assert "did not report editor capabilities" in reason


def test_explicit_mode_rejects_node_with_no_capabilities():
    reason, ok = _node_mode_satisfies_spec(_conn(None), _spec("claude", "plan"))
    assert ok is False
    assert "no capabilities" in reason
