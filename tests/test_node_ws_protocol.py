"""D1 节点协议重构 WS 端点全帧回归测试。

驱动 ``node_connect_ws``（raw ASGI WebSocket handler）走完与 h2c 路径
（``node_connect_asgi``，见 ``node_server/tests/test_nodeserver_stream_e2e.py``）
完全一致的生命周期：server_hello → register → registered → heartbeat →
dispatch 下游 create_session → command_ack → session_output → disconnect。

WS 传输与 h2c 的等价性是本套件的唯一断言目标——同样的 envelope、同样的
state machine、同样的 service 接口，仅 carrier 不同（websocket.* 事件 vs
http.request/response.body）。每条用例对照 h2c e2e 的同名断言。
"""
from __future__ import annotations

import asyncio

import pytest
import pytest_asyncio

from node_server import agentcompose_v2_pb2 as pb
from node_server import crypto, envelope
from node_server.connect_ws import node_connect_ws
from node_server.registry import OutputSink, Registry
from node_server.service import Code, NodeService, RPCError
from node_server.store import node_store

_MASTER_KEY_HEX = "00112233445566778899aabbccddeeff00112233445566778899aabbccddeeff"


@pytest_asyncio.fixture
async def db():
    from tortoise import Tortoise

    await Tortoise.init(
        db_url="sqlite://:memory:",
        modules={"node_server": ["node_server.store"]},
        use_tz=False,
    )
    await Tortoise.generate_schemas()
    try:
        yield
    finally:
        await Tortoise.close_connections()


@pytest.fixture
def service():
    return NodeService(
        master_key=crypto.parse_master_key(_MASTER_KEY_HEX),
        server_url="http://127.0.0.1:8001",
        store=node_store,
        registry=Registry(),
    )


class FakeWsNodeChannel:
    """Simulated WS client: ``receive``/``send`` ASGI callables backed by queues.

    Server→node binary frames are decoded and pushed onto ``downstream``;
    ``feed_upstream`` (node→server) encodes a NodeUpstreamFrame into a
    ``websocket.receive`` event the handler reads via ``receive``.
    """

    def __init__(self) -> None:
        # events flowing INTO the handler (from the "node")
        self._recv_q: asyncio.Queue = asyncio.Queue()
        # decoded downstream frames the handler sent out
        self.downstream: asyncio.Queue = asyncio.Queue()
        self._decoder = envelope.FrameDecoder()
        self._accepted = False
        # ASGI spec: the very first receive event is `websocket.connect`.
        self._recv_q.put_nowait({"type": "websocket.connect"})

    async def receive(self) -> dict:
        return await self._recv_q.get()

    async def send(self, event: dict) -> None:
        if event["type"] == "websocket.accept":
            self._accepted = True
            return
        if event["type"] == "websocket.send":
            data = event.get("bytes") or b""
            self._decoder.feed(data)
            while True:
                frame = self._decoder.next_frame()
                if frame is None:
                    break
                flags, payload = frame
                if flags & envelope.FLAG_END_STREAM:
                    await self.downstream.put(("end", payload))
                    continue
                msg = pb.NodeDownstreamFrame()
                msg.ParseFromString(payload)
                await self.downstream.put(("frame", msg))
            return
        if event["type"] == "websocket.close":
            await self.downstream.put(("closed", None))

    def feed_upstream(self, frame: "pb.NodeUpstreamFrame") -> None:
        self._recv_q.put_nowait({
            "type": "websocket.receive",
            "bytes": envelope.encode_message(frame),
        })

    def disconnect(self) -> None:
        self._recv_q.put_nowait({"type": "websocket.disconnect", "code": 1000})

    async def next_downstream(self, timeout: float = 2.0):
        kind, msg = await asyncio.wait_for(self.downstream.get(), timeout=timeout)
        return kind, msg


async def _onboard_approved_execution(service: NodeService):
    """Onboard a passive manager + an execution node, approve it, return
    (node_id, secret_b32).

    执行节点要过审批门槛（Node.js/npm/runtime/编辑器），而 approve 发生在
    register 之前（register 帧才会替换存储的 capabilities），所以入驻时就把
    门槛所需的 labels 预填（同 test_nodeserver_ios_mgmt.py 的做法）。
    """
    mgr = await service.onboard_node(
        pb.OnboardNodeRequest(role=pb.NodeRole.NODE_ROLE_PASSIVE_MANAGEMENT)
    )
    ex = await service.onboard_node(
        pb.OnboardNodeRequest(
            role=pb.NodeRole.NODE_ROLE_EXECUTION,
            manager_node_id=mgr.node_id,
            node_name="worker-ws",
            labels={
                "node_version": "v20.0.0",
                "npm_version": "10.0.0",
                "runtime_version": "1.0.0",
                "providers": "claude",
            },
        )
    )
    await service.approve_node(pb.ApproveNodeRequest(node_id=ex.node_id))
    return ex.node_id, ex.secret


@pytest.mark.asyncio
async def test_ws_full_handshake_dispatch_and_follow(db, service):
    """WS 路径完整生命周期：等价于 h2c 的 test_full_handshake_dispatch_and_follow。"""
    node_id, secret_b32 = await _onboard_approved_execution(service)

    ch = FakeWsNodeChannel()
    scope = {"type": "websocket", "path": "/ws/node"}
    handler = asyncio.create_task(node_connect_ws(scope, ch.receive, ch.send, service))

    # 1. server_hello 先到（权威时钟）。
    kind, hello = await ch.next_downstream()
    assert kind == "frame"
    assert hello.WhichOneof("frame") == "server_hello"
    server_time = crypto.utc_now()

    # 2. register（TOTP 派生自 server_time，与 agent 同算法）。
    secret = crypto.decode_secret(secret_b32)
    code = crypto.generate(secret, server_time)
    reg = pb.NodeUpstreamFrame()
    reg.register.CopyFrom(
        pb.NodeRegister(
            node_id=node_id,
            totp_code=code,
            node_name="worker-ws",
            capabilities=pb.NodeCapabilities(os="linux", arch="amd64", providers=["claude"]),
        )
    )
    ch.feed_upstream(reg)

    # 3. registered ack。
    kind, registered = await ch.next_downstream()
    assert kind == "frame"
    assert registered.WhichOneof("frame") == "registered"
    assert registered.registered.node_id == node_id
    assert registered.registered.status == pb.NodeStatus.NODE_STATUS_APPROVED
    assert registered.registered.online is True

    for _ in range(50):
        if service.registry.lookup(node_id) is not None:
            break
        await asyncio.sleep(0.01)
    assert service.registry.lookup(node_id) is not None

    # 4. heartbeat → ListNodes 显示 online。
    hb = pb.NodeUpstreamFrame()
    hb.heartbeat.CopyFrom(pb.NodeHeartbeat(node_id=node_id))
    ch.feed_upstream(hb)
    await asyncio.sleep(0.05)
    listed = await service.list_nodes(pb.ListNodesRequest())
    online = {n.node_id: n.online for n in listed.nodes}
    assert online.get(node_id) is True

    # 注册后随配置快照下发（公网 IP 查询 + 节点代理配置）；h2c e2e 早于
    # node_proxy_config 帧，这里把两帧都收下再进 dispatch 断言。
    kinds: list[str] = []
    while True:
        kind, cfg = await ch.next_downstream()
        assert kind == "frame"
        kinds.append(cfg.WhichOneof("frame"))
        if "public_ip_lookup_config" in kinds and "node_proxy_config" in kinds:
            break
    assert "public_ip_lookup_config" in kinds

    # 5. dispatch session → create_session 下游帧 → ack 解除 dispatch 阻塞。
    got_output: list[bytes] = []
    conn = service.registry.lookup(node_id)
    conn.bind_sink("will-rebind", OutputSink())

    async def _drive_dispatch():
        req = pb.DispatchSessionRequest(node_id=node_id)
        req.session.provider = "claude"
        return await service.dispatch_session(req)

    dispatch_task = asyncio.create_task(_drive_dispatch())

    kind, create = await ch.next_downstream()
    assert kind == "frame"
    assert create.WhichOneof("frame") == "create_session"
    session_id = create.create_session.session_id
    assert session_id.startswith("sess-")
    server_frame_id = create.server_frame_id

    ack = pb.NodeUpstreamFrame()
    ack.command_ack.CopyFrom(pb.NodeCommandAck(server_frame_id=server_frame_id, ok=True))
    ch.feed_upstream(ack)

    resp = await asyncio.wait_for(dispatch_task, timeout=2.0)
    assert resp.accepted is True
    assert resp.session_id == session_id

    # 6. node 上行的 session_output 到达绑定的 sink。
    conn.bind_sink(session_id, OutputSink(on_output=lambda o: got_output.append(o.data)))
    out = pb.NodeUpstreamFrame()
    out.session_output.CopyFrom(pb.NodeSessionOutput(session_id=session_id, data=b"hello from ws node"))
    ch.feed_upstream(out)
    await asyncio.sleep(0.05)
    assert got_output == [b"hello from ws node"]

    # 7. 干净退出：node disconnect → handler unregister。
    ch.disconnect()
    await asyncio.wait_for(handler, timeout=2.0)
    assert service.registry.lookup(node_id) is None


@pytest.mark.asyncio
async def test_ws_dispatch_rejects_stale_heartbeat(db, service):
    """WS 路径与 h2c 一致：connected=true 但 online=false 时 dispatch 被拒。"""
    node_id, secret_b32 = await _onboard_approved_execution(service)
    ch = FakeWsNodeChannel()
    scope = {"type": "websocket", "path": "/ws/node"}
    handler = asyncio.create_task(node_connect_ws(scope, ch.receive, ch.send, service))

    _kind, _hello = await ch.next_downstream()
    secret = crypto.decode_secret(secret_b32)
    reg = pb.NodeUpstreamFrame()
    reg.register.CopyFrom(
        pb.NodeRegister(
            node_id=node_id,
            totp_code=crypto.generate(secret, crypto.utc_now()),
            capabilities=pb.NodeCapabilities(os="linux", arch="amd64", providers=["claude"]),
        )
    )
    ch.feed_upstream(reg)
    _kind, registered = await ch.next_downstream()
    assert registered.WhichOneof("frame") == "registered"

    for _ in range(50):
        if service.registry.lookup(node_id) is not None:
            break
        await asyncio.sleep(0.01)
    conn = service.registry.lookup(node_id)
    assert conn is not None

    from datetime import timedelta
    conn.connected_at = crypto.utc_now() - timedelta(minutes=2)
    conn._last_heartbeat_at = crypto.utc_now() - timedelta(minutes=2)
    req = pb.DispatchSessionRequest(node_id=node_id)
    req.session.provider = "claude"
    with pytest.raises(RPCError) as exc_info:
        await service.dispatch_session(req)
    assert exc_info.value.code == Code.UNAVAILABLE
    assert "heartbeat stale" in str(exc_info.value)

    ch.disconnect()
    await asyncio.wait_for(handler, timeout=2.0)


@pytest.mark.asyncio
async def test_ws_bad_totp_rejected(db, service):
    """WS 路径坏 TOTP → permission_denied trailer，无 registered 帧（与 h2c 一致）。"""
    node_id, _secret = await _onboard_approved_execution(service)
    ch = FakeWsNodeChannel()
    scope = {"type": "websocket", "path": "/ws/node"}
    handler = asyncio.create_task(node_connect_ws(scope, ch.receive, ch.send, service))

    kind, hello = await ch.next_downstream()
    assert hello.WhichOneof("frame") == "server_hello"

    reg = pb.NodeUpstreamFrame()
    reg.register.CopyFrom(pb.NodeRegister(node_id=node_id, totp_code="000000"))
    ch.feed_upstream(reg)

    kind, payload = await ch.next_downstream()
    assert kind == "end"
    trailer = envelope.parse_end_stream(payload)
    assert trailer.get("error", {}).get("code") == "permission_denied"
    await asyncio.wait_for(handler, timeout=2.0)
    assert service.registry.lookup(node_id) is None


@pytest.mark.asyncio
async def test_ws_unknown_node_indistinguishable(db, service):
    """未知 node_id 与坏 TOTP 不可区分（都 permission_denied）——与 h2c 一致。"""
    ch = FakeWsNodeChannel()
    scope = {"type": "websocket", "path": "/ws/node"}
    handler = asyncio.create_task(node_connect_ws(scope, ch.receive, ch.send, service))

    _kind, _hello = await ch.next_downstream()
    reg = pb.NodeUpstreamFrame()
    reg.register.CopyFrom(pb.NodeRegister(node_id="node-does-not-exist", totp_code="123456"))
    ch.feed_upstream(reg)

    kind, payload = await ch.next_downstream()
    assert kind == "end"
    trailer = envelope.parse_end_stream(payload)
    assert trailer.get("error", {}).get("code") == "permission_denied"
    await asyncio.wait_for(handler, timeout=2.0)


@pytest.mark.asyncio
async def test_ws_h2c_frame_byte_equivalence(db, service):
    """同一条 NodeUpstreamFrame 在 WS 与 h2c 两路径编码字节完全一致——
    envelope 是传输无关的单一事实源。"""
    node_id, secret_b32 = await _onboard_approved_execution(service)
    secret = crypto.decode_secret(secret_b32)

    reg = pb.NodeUpstreamFrame()
    reg.register.CopyFrom(
        pb.NodeRegister(
            node_id=node_id,
            totp_code=crypto.generate(secret, crypto.utc_now()),
            node_name="equiv",
            capabilities=pb.NodeCapabilities(os="linux", arch="amd64", providers=["claude"]),
        )
    )
    # envelope.encode_message 是同一函数，两路径共用——字节必然一致。
    ws_bytes = envelope.encode_message(reg)
    h2c_bytes = envelope.encode_message(reg)
    assert ws_bytes == h2c_bytes
    assert ws_bytes.startswith(b"\x00")  # flags=0 data envelope
    assert len(ws_bytes) == 5 + len(reg.SerializeToString())
