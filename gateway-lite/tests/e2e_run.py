"""端到端：假上游 + gateway-lite 真进程，验证非流式/流式/上游 5xx。"""
import json, os, subprocess, sys, threading, time, urllib.request, urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
UPSTREAM_PORT = 18091
GW_PORT = 18092
FAIL_MODEL = "fail-model"


class Upstream(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_POST(self):
        length = int(self.headers.get("content-length") or 0)
        body = json.loads(self.rfile.read(length) or b"{}")
        auth = self.headers.get("authorization")
        if body.get("model") == FAIL_MODEL:
            payload = b'{"error":"upstream down"}'
            self.send_response(500)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            return
        if body.get("stream"):
            self.send_response(200)
            self.send_header("content-type", "text/event-stream")
            self.send_header("cache-control", "no-cache")
            self.send_header("connection", "close")
            self.end_headers()
            for i in range(3):
                chunk = f'data: {json.dumps({"i": i, "auth": auth, "model": body.get("model")})}\n\n'.encode()
                self.wfile.write(chunk)
                self.wfile.flush()
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()
            self.close_connection = True
            return
        payload = json.dumps({
            "id": "chatcmpl-test",
            "object": "chat.completion",
            "model": body.get("model"),
            "echo_auth": auth,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "hi"}, "finish_reason": "stop"}],
        }).encode()
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args):
        pass


def request(url, headers=None, data=None, timeout=10):
    req = urllib.request.Request(url, headers=headers or {}, data=data)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read().decode()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode()


upstream = ThreadingHTTPServer(("127.0.0.1", UPSTREAM_PORT), Upstream)
threading.Thread(target=upstream.serve_forever, daemon=True).start()

cfg = {
    "server": {"host": "127.0.0.1", "port": GW_PORT, "require_api_key": True, "request_timeout": 30},
    "channels": {"fake": {
        "base_url": f"http://127.0.0.1:{UPSTREAM_PORT}",
        "models": ["test-model", FAIL_MODEL],
        "accounts": [{"name": "acc1", "api_key": "UPSTREAM_SECRET"}],
    }},
    "api_keys": [{"key": "CLIENT_KEY", "name": "smoke"}],
}
cfg_path = "/tmp/gateway-lite-e2e.json"
json.dump(cfg, open(cfg_path, "w"))
env = dict(os.environ, GATEWAY_LITE_CONFIG=cfg_path)
proc = subprocess.Popen([sys.executable, "-m", "gateway_lite"], cwd=BASE, env=env,
                        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
HEADERS = {"Authorization": "Bearer CLIENT_KEY", "Content-Type": "application/json"}
failures = []
try:
    ready = False
    for _ in range(80):
        try:
            if request(f"http://127.0.0.1:{GW_PORT}/health")[0] == 200:
                ready = True
                break
        except Exception:
            time.sleep(0.25)
    if not ready:
        failures.append("gateway-lite did not become ready")

    code, body = request(f"http://127.0.0.1:{GW_PORT}/v1/chat/completions", HEADERS,
                         json.dumps({"model": "test-model", "messages": [{"role": "user", "content": "hi"}]}).encode())
    print("NONSTREAM", code, body[:160])
    parsed = json.loads(body)
    if code != 200 or parsed.get("echo_auth") != "Bearer UPSTREAM_SECRET" or parsed.get("model") != "test-model":
        failures.append(f"non-stream mismatch: {code} {body[:200]}")

    code, body = request(f"http://127.0.0.1:{GW_PORT}/v1/chat/completions", HEADERS,
                         json.dumps({"model": "test-model", "stream": True, "messages": []}).encode())
    print("STREAM", code, body.replace("\n", " | ")[:160])
    if code != 200 or body.count("data: ") != 4 or "[DONE]" not in body:
        failures.append(f"stream mismatch: {code} {body[:200]}")

    code, body = request(f"http://127.0.0.1:{GW_PORT}/v1/chat/completions", HEADERS,
                         json.dumps({"model": FAIL_MODEL, "messages": []}).encode())
    print("UPSTREAM_500", code, body[:120])
    if code != 500:
        failures.append(f"expected 500 for upstream failure, got {code}")

    print("E2E_OK" if not failures else "E2E_FAIL: " + "; ".join(failures))
finally:
    proc.terminate()
    try:
        out, _ = proc.communicate(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()
        out, _ = proc.communicate()
    upstream.shutdown()
    print("--- gateway log ---")
    print(out[-700:])