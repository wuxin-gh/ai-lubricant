"""Reproduce the Go connect-go client's h2c frame sequence against Hypercorn.

connect-go's http2.Transport (AllowHTTP) does, on a fresh h2c connection:
  1. send client connection preface ("PRI * ...\r\n\r\nSM\r\n\r\n") + client SETTINGS
  2. wait for server's SETTINGS
  3. send request HEADERS
The stall is between (2) and the server's NodeConnect response. We replay that
exact sequence and log every frame, to see where ServerHello stops.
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

SERVER = ("127.0.0.1", 8001)
PATH = "/agentcompose.v2.NodeService/NodeConnect"
AUTHORITY = "127.0.0.1:8001"


def log_frames(label, evs):
    out = []
    for ev in evs:
        name = type(ev).__name__
        if isinstance(ev, h2.events.RemoteSettingsChanged):
            out.append(f"{name}({dict(ev.changed_settings)})")
        elif isinstance(ev, h2.events.SettingsAcknowledged):
            out.append(name)
        elif isinstance(ev, h2.events.RequestReceived):
            out.append(f"{name}(stream={ev.stream_id})")
        elif isinstance(ev, h2.events.ResponseReceived):
            out.append(f"{name}(stream={ev.stream_id}, headers={ev.headers})")
        elif isinstance(ev, h2.events.DataReceived):
            out.append(f"{name}(stream={ev.stream_id}, len={len(ev.data)}, flow={ev.flow_controlled_length})")
        elif isinstance(ev, h2.events.StreamEnded):
            out.append(f"{name}(stream={ev.stream_id})")
        elif isinstance(ev, h2.events.StreamReset):
            out.append(f"{name}(stream={ev.stream_id}, err={ev.error_code})")
        elif isinstance(ev, h2.events.ConnectionTerminated):
            out.append(f"{name}(err={ev.error_code}, last={ev.last_stream_id})")
        else:
            out.append(name)
    print(f"[{label}] {', '.join(out) if out else '(none)'}")


def drain(conn, sock, timeout=3.0):
    deadline = time.time() + timeout
    all_evs = []
    while time.time() < deadline:
        try:
            data = sock.recv(65536)
        except socket.timeout:
            data = b""
        if not data:
            out = conn.data_to_send()
            if out:
                sock.sendall(out)
            continue
        evs = conn.receive_data(data)
        all_evs.extend(evs)
        out = conn.data_to_send()
        if out:
            sock.sendall(out)
    return all_evs


def main() -> int:
    sock = socket.create_connection(SERVER, timeout=10)
    sock.settimeout(2.0)

    config = h2.config.H2Configuration(client_side=True, header_encoding="ascii")
    conn = h2.connection.H2Connection(config=config)
    conn.initiate_connection()

    # Step 1: send preface + SETTINGS (what connect-go does immediately)
    preface = conn.data_to_send()
    print("sending preface+settings bytes:", len(preface))
    sock.sendall(preface)

    # Step 2: read server's SETTINGS (mirror connect-go: wait for it)
    print("waiting for server SETTINGS...")
    evs = drain(conn, sock, timeout=4.0)
    log_frames("after preface", evs)

    has_settings_ack = any(isinstance(e, h2.events.SettingsAcknowledged) for e in evs)
    print("got SETTINGS_ACK?", has_settings_ack)

    # Step 3: send request HEADERS (the moment connect-go opens NodeConnect)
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
    print("sent request HEADERS on stream", stream_id)

    # Step 4: read until we see response headers / data / stream end, or timeout
    deadline = time.time() + 8.0
    pending = b""
    saw_response = False
    while time.time() < deadline:
        try:
            data = sock.recv(65536)
        except socket.timeout:
            data = b""
        if data:
            evs = conn.receive_data(data)
            log_frames("recv", evs)
            for ev in evs:
                if isinstance(ev, h2.events.ResponseReceived) and ev.stream_id == stream_id:
                    saw_response = True
                if isinstance(ev, h2.events.DataReceived) and ev.stream_id == stream_id:
                    pending += ev.data
                    conn.acknowledge_received_data(ev.flow_controlled_length, ev.stream_id)
                if isinstance(ev, (h2.events.StreamEnded, h2.events.StreamReset)) and ev.stream_id == stream_id:
                    break
        out = conn.data_to_send()
        if out:
            sock.sendall(out)
        if saw_response and pending:
            break

    print("saw response headers?", saw_response, "pending bytes:", len(pending))
    # Decode every envelope in pending.
    while len(pending) >= 5:
        flag, length = struct.unpack(">BI", pending[:5])
        if len(pending) < 5 + length:
            break
        payload = pending[5 : 5 + length]
        pending = pending[5 + length :]
        if flag & envelope.FLAG_END_STREAM:
            print(f"  trailer envelope flag={flag} payload={payload!r}")
            continue
        msg = pb.NodeDownstreamFrame()
        msg.ParseFromString(payload)
        print(f"  downstream frame: {msg.WhichOneof('frame')}  raw_len={length}")
        if msg.HasField("server_hello"):
            print("    server_time:", msg.server_hello.server_time)
        if msg.HasField("error"):
            print("    error:", msg.error.code, msg.error.message)
    sock.close()
    return 0 if saw_response else 1


if __name__ == "__main__":
    raise SystemExit(main())
