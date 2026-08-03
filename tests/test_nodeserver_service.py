

# ── editor mode capability matching -----------------------------------------
def _caps_with_modes(provider="opencode", modes=("plan", "build")):
    caps = pb.NodeCapabilities(os="linux", arch="amd64", providers=[provider])
    editor = caps.editors.add(provider=provider, version="test", probe_status="ok")
    for mode_id in modes:
        editor.modes.add(id=mode_id, label=mode_id, source="probe")
    return caps


@pytest.mark.asyncio
async def test_dispatch_mode_requires_advertised_editor_capability(db, service):
    node_id, conn = await _approved_connected_execution(
        service, caps=_caps_with_modes(modes=("plan", "build"))
    )
    req = pb.DispatchSessionRequest(node_id=node_id)
    req.session.provider = "opencode"
    req.session.mode = "plan"
    resp = await service.dispatch_session(req)
    assert resp.accepted is True
    assert conn.sent[0].create_session.mode == "plan"


@pytest.mark.asyncio
async def test_dispatch_skips_node_without_requested_mode(db, service):
    first, _ = await _approved_connected_execution(
        service, caps=_caps_with_modes(modes=("edit",))
    )
    second, conn = await _approved_connected_execution(
        service, caps=_caps_with_modes(modes=("plan",))
    )
    req = pb.DispatchSessionRequest()
    req.session.provider = "opencode"
    req.session.mode = "plan"
    resp = await service.dispatch_session(req)
    assert resp.accepted is True
    assert resp.node_id == second
    assert conn.sent[0].create_session.mode == "plan"
    assert first != second


@pytest.mark.asyncio
async def test_explicit_node_without_requested_mode_is_precondition_error(db, service):
    node_id, _ = await _approved_connected_execution(
        service, caps=_caps_with_modes(modes=("edit",))
    )
    req = pb.DispatchSessionRequest(node_id=node_id)
    req.session.provider = "opencode"
    req.session.mode = "plan"
    with pytest.raises(RPCError) as exc_info:
        await service.dispatch_session(req)
    assert exc_info.value.code == Code.FAILED_PRECONDITION
    assert "plan" in str(exc_info.value)
    assert "edit" in str(exc_info.value)


@pytest.mark.asyncio
async def test_legacy_node_without_editor_capabilities_allows_default_mode(db, service):
    node_id, _ = await _approved_connected_execution(
        service, caps=pb.NodeCapabilities(os="linux", arch="amd64", providers=["claude"])
    )
    req = pb.DispatchSessionRequest(node_id=node_id)
    req.session.provider = "claude"
    # Empty mode means provider's historical default and remains compatible
    # with nodes registered before structured editor capabilities existed.
    resp = await service.dispatch_session(req)
    assert resp.accepted is True


@pytest.mark.asyncio
async def test_legacy_node_without_editor_capabilities_rejects_explicit_mode(db, service):
    node_id, _ = await _approved_connected_execution(
        service, caps=pb.NodeCapabilities(os="linux", arch="amd64", providers=["claude"])
    )
    req = pb.DispatchSessionRequest(node_id=node_id)
    req.session.provider = "claude"
    req.session.mode = "plan"
    with pytest.raises(RPCError) as exc_info:
        await service.dispatch_session(req)
    assert exc_info.value.code == Code.FAILED_PRECONDITION
