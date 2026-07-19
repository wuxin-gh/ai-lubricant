---
name: verify
summary: Run the model API on an isolated port and verify startup/lifecycle behavior through HTTP and captured server logs.
---

# Model API runtime verification

1. Check whether ports 8001 and 8003 are already occupied. Avoid disrupting existing processes.
2. Launch the main API on an isolated port:
   ```bash
   python -m uvicorn main:app --host 127.0.0.1 --port 18081
   ```
3. Wait for `Application startup complete`, then drive the public surfaces:
   ```bash
   curl -sS -o /dev/null -w 'health_status=%{http_code} total=%{time_total}s\n' http://127.0.0.1:18081/health
   curl -sS -o /dev/null -w 'models_status=%{http_code} total=%{time_total}s\n' http://127.0.0.1:18081/v1/models
   ```
4. Capture startup logs around `Application startup complete` to verify which background operations continue afterward.
5. Stop the process gracefully when possible and inspect shutdown output for pending-task or unclosed-session warnings.

## Gotchas

- `python main.py` binds port 8001 and can fail after lifespan startup if another instance is running; prefer an isolated uvicorn port.
- MCP Runtime autostart may independently contend for port 8003 and enter its supervisor retry loop. This is environmental and separate from main API readiness; disable its autostart for a clean verification when permitted.
- Windows terminal output may render Chinese log text with mojibake, but logger names, timestamps, HTTP status, and traceback structure remain usable evidence.
