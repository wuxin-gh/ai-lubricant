"""Local TOTP self-check: does the secret the node uses validate against the
server's own crypto, at the exact server_time the node would use? No DB, no
master key — just proves the code the client generates is what the server
expects given the SAME secret."""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from node_server import crypto


def main() -> int:
    cred_file = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".node_cred.txt")
    with open(cred_file) as fh:
        lines = [ln.strip() for ln in fh if ln.strip()]
    node_id, secret_b32 = lines[0], lines[1]

    secret = crypto.decode_secret(secret_b32)
    print("secret decoded bytes:", len(secret))

    # Use a fixed recent instant to show the code at several step offsets.
    from datetime import datetime, timezone, timedelta
    now = datetime.now(timezone.utc)
    replay = crypto.ReplayCache()
    code = crypto.generate(secret, now)
    ok = crypto.validate(secret, code, now, replay, node_id)
    print("self-validate at", now.isoformat(), "->", ok)
    # Also validate at ±2 steps to show the window accepts.
    for d in (-2, -1, 1, 2):
        t = now + timedelta(seconds=30 * d)
        c = crypto.generate(secret, t)
        print(f"step {d:+d}: validate ->", crypto.validate(secret, c, now, replay, node_id))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
