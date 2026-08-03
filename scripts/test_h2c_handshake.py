"""Raw h2c (HTTP/2 cleartext prior-knowledge) NodeConnect handshake test.

Reproduces exactly what the Go node client does: open HTTP/2 stream, send the
connect-go request, read ServerHello, send the register frame, then wait for
the registered ack. Uses h2 directly (not httpx) because httpx's h2 client
does not give us the streaming half-duplex control we need.
"""
from __future__ import annotations

import os
import socket
import struct
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import h2.connection
import h2.config
import h2.events

from node_server import agentcompose_v2_pb2 as pb
from node_server import envelope


SERVER_URL = "http://127.0.0.1:8001/agentcompose.v2.NodeService/NodeConnect"
PATH = "/agentcompose.v2.NodeService/NodeConnect"
AUTHORITY = "127.0.0.1:8001"

# Read a node_id + secret pair from argv, env, or a local cred file so we
# don't print live credentials here.
def _load_cred() -> tuple[str, str]:
    if len(sys.argv) >= 3:
        return sys.argv[1], sys.argv[2]
    env_id = os.environ.get("NODE_ID", "")
    env_secret = os.environ.get("NODE_SECRET", "")
    if env_id and env_secret:
        return env_id, env_secret
    cred_file = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".node_cred.txt")
    if os.path.exists(cred_file):
        with open(cred_file) as fh:
            lines = [ln.strip() for ln in fh if ln.strip()]
        if len(lines) >= 2:
            return lines[0], lines[1]
    return "", ""


NODE_ID, SECRET = _load_cred()


def _read_until(conn, sock, predicate, timeout=10.0):
    """Drain sock into conn until predicate(event) is True or timeout."""
    deadline = time.time() + timeout
    events = []
    while time.time() < deadline:
        try:
            raw = sock.recv(65536)
        except socket.timeout:
            raw = b""
        if not raw:
            out = conn.data_to_send()
            if out:
                sock.sendall(out)
            continue
        evs = conn.receive_data(raw)
        events.extend(evs)
        for ev in evs:
            if predicate(ev):
                return events, ev
        # Send any pending data (e.g., window updates, headers ack)
        out = conn.data_to_send()
        if out:
            sock.sendall(out)
    return events, None


def main() -> int:
    if not NODE_ID or not SECRET:
        print("ERR: pass node_id and secret as argv or env", file=sys.stderr)
        return 2

    sock = socket.create_connection(("127.0.0.1", 8001), timeout=10)
    sock.settimeout(2.0)

    config = h2.config.H2Configuration(client_side=True, header_encoding="ascii")
    conn = h2.connection.H2Connection(config=config)
    conn.initiate_connection()
    sock.sendall(conn.data_to_send())

    # Open the request stream.
    stream_id = conn.get_next_available_stream_id()
    headers = [
        (":method", "POST"),
        (":scheme", "http"),
        (":authority", AUTHORITY),
        (":path", PATH),
        ("content-type", "application/connect+proto"),
        ("connect-protocol-version", "1"),
        ("connect-content-encoding", "identity"),
        ("te", "trailers"),
    ]
    conn.send_headers(stream_id, headers, end_stream=False)
    sock.sendall(conn.data_to_send())

    def is_response_headers(ev):
        return isinstance(ev, h2.events.ResponseReceived) and ev.stream_id == stream_id

    events, hdr = _read_until(conn, sock, is_response_headers, timeout=10.0)
    print("response headers:", hdr.headers if hdr else "TIMEOUT")
    if hdr is None:
        return 1

    # Read body until we have at least one envelope (ServerHello).
    def first_data(ev):
        return isinstance(ev, h2.events.DataReceived) and ev.stream_id == stream_id

    server_hello = None
    pending = b""
    deadline = time.time() + 10.0
    while time.time() < deadline and server_hello is None:
        try:
            data = sock.recv(65536)
        except socket.timeout:
            data = b""
        if data:
            evs = conn.receive_data(data)
            for ev in evs:
                if isinstance(ev, h2.events.DataReceived) and ev.stream_id == stream_id:
                    pending += ev.data
                    conn.acknowledge_received_data(ev.flow_controlled_length, ev.stream_id)
        out = conn.data_to_send()
        if out:
            sock.sendall(out)
        # Try to decode an envelope from pending.
        while len(pending) >= 5:
            flag, length = struct.unpack(">BI", pending[:5])
            if len(pending) < 5 + length:
                break
            payload = pending[5 : 5 + length]
            pending = pending[5 + length :]
            msg = pb.NodeDownstreamFrame()
            msg.ParseFromString(payload)
            print("decoded downstream frame:", msg.WhichOneof("frame"))
            if msg.HasField("server_hello"):
                server_hello = msg.server_hello
                break

    if server_hello is None:
        print("TIMEOUT: no server_hello received")
        return 1

    server_time_str = server_hello.server_time
    print("server_time:", server_time_str)
    from datetime import datetime, timezone
    server_time = datetime.fromisoformat(server_time_str.replace("Z", "+00:00"))

    # Build & send the register frame.
    # Compute TOTP the same way the node client does.
    from node_server import crypto

    secret_bytes = crypto.decode_secret(SECRET)
    code = crypto.generate(secret_bytes, server_time)
    print("generated totp code:", code, "len:", len(code))

    reg = pb.NodeUpstreamFrame()
    reg.register.node_id = NODE_ID
    reg.register.totp_code = code
    reg.register.node_name = "h2c-test"
    reg.register.role = pb.NodeRole.NODE_ROLE_EXECUTION
    reg.register.capabilities.os = "windows"
    reg.register.capabilities.arch = "amd64"
    reg.register.capabilities.docker = False
    body = envelope.encode_message(reg)
    conn.send_data(stream_id, body, end_stream=False)
    sock.sendall(conn.data_to_send())
    print("register frame sent, bytes:", len(body))

    # Wait for the registered ack (or any downstream frame / trailer).
    registered = None
    deadline = time.time() + 15.0
    while time.time() < deadline and registered is None:
        try:
            data = sock.recv(65536)
        except socket.timeout:
            data = b""
        if data:
            evs = conn.receive_data(data)
            for ev in evs:
                if isinstance(ev, h2.events.DataReceived) and ev.stream_id == stream_id:
                    pending += ev.data
                    conn.acknowledge_received_data(ev.flow_controlled_length, ev.stream_id)
                elif isinstance(ev, h2.events.TrailersReceived) and ev.stream_id == stream_id:
                    print("trailers:", ev.headers)
                elif isinstance(ev, h2.events.StreamEnded) and ev.stream_id == stream_id:
                    print("stream ended by server")
                elif isinstance(ev, h2.events.StreamReset) and ev.stream_id == stream_id:
                    print("stream reset! error_code:", ev.error_code)
        out = conn.data_to_send()
        if out:
            sock.sendall(out)
        while len(pending) >= 5:
            flag, length = struct.unpack(">BI", pending[:5])
            if len(pending) < 5 + length:
                break
            payload = pending[5 : 5 + length]
            pending = pending[5 + length :]
            if flag & envelope.FLAG_END_STREAM:
                print("end-of-stream trailer envelope, flag:", flag)
                try:
                    obj = envelope.parse_end_stream(payload)
                    print("trailer obj:", obj)
                except Exception as e:
                    print("trailer decode err:", e)
                continue
            msg = pb.NodeDownstreamFrame()
            msg.ParseFromString(payload)
            print("decoded downstream frame:", msg.WhichOneof("frame"))
            if msg.HasField("registered"):
                registered = msg.registered
                break

    if registered is None:
        print("TIMEOUT: no registered ack received")
        return 1

    print("registered! node_id:", registered.node_id, "status:", registered.status, "online:", registered.online)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
