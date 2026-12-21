"""Probe which control plane (8001 in-process vs 8003 standalone) accepts the .env token.

Read-only: performs two ListNodes unary calls per port, one with the .env Bearer
token and one without, printing only status codes / node counts — never the token.
"""
import json
import os
import sys
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.chdir(os.path.dirname(os.path.abspath(__file__)))

try:
    from server import dotenv_loader

    for name in ("load_dotenv", "load", "main"):
        fn = getattr(dotenv_loader, name, None)
        if callable(fn):
            try:
                fn()
                break
            except TypeError:
                continue
except Exception as exc:  # noqa: BLE001
    print("dotenv loader:", type(exc).__name__, exc)

if not os.getenv("NODE_CONTROL_TOKEN"):
    # minimal fallback: parse .env for the two keys we need (values never printed)
    try:
        with open(".env", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if line.startswith("NODE_CONTROL_TOKEN=") and not os.getenv("NODE_CONTROL_TOKEN"):
                    os.environ["NODE_CONTROL_TOKEN"] = line.split("=", 1)[1].strip().strip('"')
                elif line.startswith("AGENT_COMPOSE_BASE_URL="):
                    os.environ["AGENT_COMPOSE_BASE_URL"] = line.split("=", 1)[1].strip().strip('"')
    except OSError:
        pass

tok = (os.getenv("NODE_CONTROL_TOKEN") or "").strip()
base = (os.getenv("AGENT_COMPOSE_BASE_URL") or "http://127.0.0.1:8003").strip()
print("token present:", bool(tok), "| len:", len(tok), "| AGENT_COMPOSE_BASE_URL:", base)

for url in ("http://127.0.0.1:8001", "http://127.0.0.1:8003", base):
    endpoint = url.rstrip("/") + "/agentcompose.v2.NodeService/ListNodes"
    for mode in ("with", "without"):
        headers = {"Content-Type": "application/json", "Connect-Protocol-Version": "1"}
        if mode == "with" and tok:
            headers["Authorization"] = "Bearer " + tok
        req = urllib.request.Request(endpoint, data=b"{}", method="POST", headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=6) as resp:
                body = json.loads(resp.read() or b"{}")
                print(f"{endpoint:60s} {mode:7s} -> {resp.status} nodes={len(body.get('nodes', []))}")
        except Exception as exc:  # noqa: BLE001
            payload = b""
            try:
                payload = exc.read()[:160]  # type: ignore[union-attr]
            except Exception:  # noqa: BLE001
                pass
            print(f"{endpoint:60s} {mode:7s} -> ERR {type(exc).__name__} {getattr(exc, 'code', '')} {payload!r}")
