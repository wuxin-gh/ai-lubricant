import json, os, subprocess, sys, time, threading, urllib.request, urllib.error
BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)
cfg = json.load(open(os.path.join(BASE, "tests", "config.json")))
cfg["server"]["port"] = 18090
cfg_path = "/tmp/gateway-lite-smoke.json"
json.dump(cfg, open(cfg_path, "w"))
env = dict(os.environ, GATEWAY_LITE_CONFIG=cfg_path)
proc = subprocess.Popen([sys.executable, "-m", "gateway_lite"], cwd=BASE, env=env,
                        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
def get(url, headers=None, data=None):
    req = urllib.request.Request(url, headers=headers or {}, data=data)
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, r.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()
try:
    ok = False
    for _ in range(60):
        try:
            s, b = get("http://127.0.0.1:18090/health")
            if s == 200:
                ok = True
                print("HEALTH", s, b)
                break
        except Exception:
            time.sleep(0.25)
    if not ok:
        print("SERVER_NOT_READY")
        raise SystemExit(1)
    print("MODELS_NO_KEY", *get("http://127.0.0.1:18090/v1/models"))
    print("MODELS_OK", *get("http://127.0.0.1:18090/v1/models", {"Authorization": "Bearer client-key"}))
    print("MODEL_404", *get("http://127.0.0.1:18090/v1/chat/completions",
          {"Authorization": "Bearer client-key", "Content-Type": "application/json"},
          b'{"model":"missing","messages":[]}'))
finally:
    proc.terminate()
    try:
        out, _ = proc.communicate(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()
        out, _ = proc.communicate()
    print("--- server log ---")
    print(out[-1500:])