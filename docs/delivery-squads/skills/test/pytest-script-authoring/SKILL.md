---
name: pytest-script-authoring
description: Turn one confirmed test case into one runnable pytest script for the platform's pytest_runner — step() boundaries in business language, expect() vs assert discipline, device/http/env/ai_judge fixtures, the AST gate, and the validate-collect-run-fix-verify loop.
---

# Pytest Script Authoring

## Purpose

Make a case executable as pytest, without weakening it. A script is the unit the
runner executes; the assertion is where honesty lives.

The platform runs scripts on a **node**, not on the data service, because scripts
also call the system under test over HTTP. The script body is plain Python against
the `pytest_runner` contract below — no DSL, no step JSON, no method registry.

## What a script is

One `mc_test_script` row = one Python file = one test module. The file may hold
several `test_*` functions; **each `test_*` function is one scenario**. Bind it to
its case with a marker:

```python
pytestmark = pytest.mark.case("TC-0017")
```

The marker is the readable link on the report; the row's `case_id` is the
platform link. Both must agree with the case.

## Contract — the only things a script may use

Imports are whitelisted by the AST gate (`pytest.validate`):

```
pytest, pytest_runner, lubricant_testing, json, re, datetime, time, math,
uuid, random, string, base64, hashlib, itertools, functools, collections
```

Available runtime symbols:

```python
from pytest_runner import step, expect, attach
```

Auto-injected fixtures (zero configuration, request them by name):

| Fixture | Purpose |
|---|---|
| `device` | Real-device facade: `tap`, `type_text`, `open_app`, `wait_visible`, `wait_foreground`, `screen_state`, `dump_tree`, `screenshot`, … |
| `http` | HTTP client for the system under test (base URL from the environment) |
| `env` | Platform-injected environment variables (dict) |
| `ai_judge` | LLM assertion judge: `{verdict, passed, reason, raw}` |

Forbidden (AST gate rejects these): `time.sleep`; `open/eval/exec/compile/__import__`;
`subprocess`, `socket`, `shutil`, `ctypes`, `multiprocessing`, `threading`,
`importlib`, `pathlib`, `os.system/popen/remove/unlink`. Access the outside world only
through `device`, `http`, `ai_judge`.

## Canonical structure

```python
"""TC-0017 我的卡筛选侧栏点击可视区即时跟随（Android 真机）。"""
import pytest
from pytest_runner import expect, step

pytestmark = pytest.mark.case("TC-0017")


@pytest.fixture(scope="module")
def app(device):
    """应用生命周期：冷启动 → 等前台 → 收尾回首页。"""
    device.open_app(package="com.example.app")
    device.wait_foreground("com.example.app", timeout_s=20)
    yield device
    device.press_home()


def test_filter_follow(app, device):
    with step("打开筛选弹层"):
        device.tap(text="筛选")
        device.wait_visible(text="我的卡")
        expect(app.screen_state().app()).equal("com.example.app")
```

## Process

1. Read the case: intent, preconditions, expected, surface, device/dataset
   reference.
2. Decide the surface: API (`http`), device (`device`), or AI-judged (`ai_judge`).
3. Map each expected statement to an assertion. Write every check you want
   **reported** with `expect()`; reserve plain `assert` for preconditions that make
   the rest of the test meaningless.
4. Parameterize from `env` / dataset rows. Never write base URLs, credentials, or
   device ids as literals — `device_id` is injected by the runner.
5. Name steps in **business language**, never technical actions: `打开筛选弹层`,
   never `tap(320,642)`. The step name is the row a QA lead reads first.
6. Keep a module-scoped `app`-style fixture for the lifecycle; keep test
   functions independent of each other.
7. Add `pytestmark = pytest.mark.case("TC-xxxx")` at module level.
8. Gate the script: `pytest.validate` → `pytest.collect` → `run.execute_pytest` →
   fix failures → `pytest.verify` on the green run.

## Assertion discipline

- `expect(x).equal(...)` / `.true()` / `.contains(...)` / `.match(...)` — soft
  assertions. A failure records the check and the step, does **not** stop the step,
  and the test is marked failed at the end. Prefer this: one run reports every
  mismatch instead of stopping at the first.
- Plain `assert` — hard assertion. Use only when the rest of the step is
  meaningless if it fails (e.g. the precondition the step assumes).
- **Never loosen an assertion to make a run pass.** A failing assertion against the
  current system is a product-bug signal; loosening it hides the bug and is a
  finding.

## Evidence

`step()` auto-attaches a screenshot on exit when a `device` fixture is active, and
an a11y tree when the step failed. Use `attach(data, filename, mime)` for extra
evidence. Evidence is stored on the runner and routed by the step result path, so
no manual upload.

## API example

```python
import pytest
from pytest_runner import expect, step

pytestmark = pytest.mark.case("TC-0042")


def test_login_ok(http):
    with step("正确账号密码登录"):
        r = http.post("/api/v1/login", json={"email": "a@b.c", "password": "x"})
        expect(r.status_code).equal(200)
        expect(bool(r.json().get("token"))).true()


def test_login_wrong_password(http):
    with step("错误密码登录被拒"):
        r = http.post("/api/v1/login", json={"email": "a@b.c", "password": "wrong"})
        expect(r.status_code).equal(401)
        expect(bool(r.json().get("error"))).true()
```

## Device example (Android)

```python
import pytest
from pytest_runner import expect, step

pytestmark = pytest.mark.case("TC-0017")


@pytest.fixture(scope="module")
def app(device):
    device.open_app(package="com.example.app")
    device.wait_foreground("com.example.app", timeout_s=20)
    yield device
    device.press_home()


def test_filter_follow(app, device):
    with step("打开筛选弹层"):
        device.tap(text="筛选")
        device.wait_visible(text="我的卡")
    with step("点击「我的卡」"):
        device.tap(text="我的卡")
        expect(app.screen_state().app()).equal("com.example.app")
```

## Gates and the fix loop

1. `pytest.validate(source)` — deterministic AST gate. Fix every error-level issue
   before saving. Warnings (e.g. missing case marker) do not block.
2. `pytest.collect(source)` — collection-level check; no device, no key. Runs
   before the real run.
3. `run.execute_pytest(...)` — real run. Read `result.steps` failures: each step
   carries `error.{type,message,traceback}` and evidence paths.
4. Fix and re-run, at most **3** iterations. On the third failure, stop and report
   the case as blocked with the failure digest — do not keep burning tokens.
5. On a green run, `pytest.verify(script_id, run_id, passed=true)` so the script
   becomes `verified` with `verified_by_run`.

## Don'ts

- No `time.sleep` — wait for the UI with `device.wait_visible` /
  `wait_foreground`.
- No hardcoded `device_id` — the runner injects it.
- No literal base URL or credentials — use `env` / the runner.
- No technical step names (`tap(320,642)`, `find_element_by_id`) — the step name is
  a business-language report row.
- No imports outside the whitelist, no `os`/`subprocess`/`socket` escape hatches.
- No DSL step JSON, no method_ref, no scenario tables — the script is the whole
  artifact.

## Handoff

The script is stored as source in `mc_test_script` and edited in the scripts page.
The runner executes it; failed runs feed the defect triager and the fix loop above.
A verified script becomes the golden example for sibling cases in the same project.
