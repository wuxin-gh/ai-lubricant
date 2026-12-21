"""脚本生成提示词（pytest 脚本域，25 号文落地链路环节 7——已接线）。

**写作方法论以 skill ``pytest-script-authoring`` 为准**（仓库
``docs/delivery-squads/skills/test/pytest-script-authoring/SKILL.md``）——本模块
只负责把「怎么生成」的提示词拼出来，不发明方法论。生成链：:

    用例确认 → [本环节] 脚本生成 → pytest.validate（回炉≤5）
              → pytest.collect 收集级快校验 → run.execute_pytest 真跑
              → run.steps 读失败（看截图）→ 迭代≤3 → pytest.verify

三个 prompt 构造器（英文正文，按 point_gen 提示词风格）：

* :func:`build_script_prompt` —— 脚本生成 agent（输入=用例切片+黄金样例+设备 API 文档）
* :func:`build_script_fix_prompt` —— 失败修复 agent（输入=失败明细+旧稿，输出=整份新稿）
* :func:`build_script_review_prompt` —— 脚本评审 agent（校验门回炉前的对抗复核）

工具契约（:data:`TOOL_CONTRACT`）与设备 API 文档（:data:`DEVICE_API_TEXT`）是
静态文本——能力面方法签名变更时同步（DEVICE_API_TEXT 从 ``device.py``
introspect 自动生成的路线留给框架发版钩子）。

**接线状态**：已接线。``case.import`` 在 ``gen_run.config.script_gen`` 为真时
后台起 :func:`testing_platform.generation.orchestrator.run_script_generation`
（run 走 scripts_generating → scripts_done → done）。
"""
from __future__ import annotations

import json as _json
from pathlib import Path
from typing import Any, Mapping, Sequence

__all__ = [
    "SCRIPT_DISCIPLINES",
    "TOOL_CONTRACT",
    "DEVICE_API_TEXT",
    "load_authoring_skill",
    "build_script_prompt",
    "build_script_fix_prompt",
    "build_script_review_prompt",
]

#: pytest 脚本写作方法论的唯一来源（skill）。生成链读它注入提示词；缺失时
#: 回落到本模块的 TOOL_CONTRACT / DEVICE_API_TEXT / SCRIPT_DISCIPLINES。
_AUTHORING_SKILL_PATH = (
    Path(__file__).resolve().parents[2]
    / "docs"
    / "delivery-squads"
    / "skills"
    / "test"
    / "pytest-script-authoring"
    / "SKILL.md"
)


def _strip_frontmatter(text: str) -> str:
    """去掉 SKILL.md 的 YAML frontmatter（提示词里不需要 name/description）。"""
    lines = text.replace("\r\n", "\n").split("\n")
    if not lines or lines[0].strip() != "---":
        return text
    try:
        end = next(index for index, line in enumerate(lines[1:], 1) if line.strip() == "---")
    except StopIteration:
        return text
    return "\n".join(lines[end + 1 :]).lstrip("\n")


def load_authoring_skill() -> str:
    """加载 ``pytest-script-authoring`` skill 正文（去 frontmatter）。

    这是脚本写作方法论的权威来源；返回空串表示文件缺失（例如精简发布包），
    此时提示词仍由内置契约/discipline 保持完整。
    """
    try:
        return _strip_frontmatter(_AUTHORING_SKILL_PATH.read_text(encoding="utf-8")).strip()
    except OSError:
        return ""


# ── 纪律清单（机器门按此拒收；与 pytest_runner.validate R1-R7 同口径）──────
SCRIPT_DISCIPLINES: tuple[dict[str, str], ...] = (
    {
        "id": "step_names_are_business_language",
        "text": "step names are BUSINESS language, never technical actions: "
                "『打开筛选弹层』 or \"open the filter sheet\" — never "
                "\"tap(320,642)\" or \"find_element_by_id\". The report is read "
                "by humans; a step name is the row a QA lead reads first.",
    },
    {
        "id": "expect_collects_assert_stops",
        "text": "expect() collects, assert stops: use expect() for assertions that "
                "should all be reported (failed checks do not interrupt — the plugin "
                "marks the test fail at the end); use assert only when the remaining "
                "steps are meaningless without it. Every enabled test function MUST "
                "contain at least one step() — a test with no step() is rejected by "
                "the machine gate (R3).",
    },
    {
        "id": "never_sleep",
        "text": "NEVER time.sleep — waiting for UI changes is wait_visible / "
                "wait_foreground / find(timeout_s=...). The gate rejects time.sleep "
                "(R4) and so do reviewers: sleeps are flaky, slow and hide races.",
    },
    {
        "id": "failure_messages_are_reproduction_notes",
        "text": "failure messages are reproduction notes: assert X != Y, "
                "\"点击品牌后可视区无变化\" — that string goes verbatim into the "
                "report and the bug ticket. Write it for the reader who was not "
                "there: what was expected, what was seen, what to check first.",
    },
    {
        "id": "case_marker_required",
        "text": "every script module MUST carry pytestmark = pytest.mark.case(\"TC-xxxx\") "
                "with the case code from the slice — the report links back to the case "
                "through it. A script without the marker is a warning (R7); a marker "
                "with a nonexistent case code passes the gate but is a REVIEW blocker "
                "(the reviewer flags it; nothing automatic checks case existence yet).",
    },
    {
        "id": "no_invented_device_methods",
        "text": "DeviceClient method names come from the API doc in your input — "
                "never invent one. The static gate does NOT introspect signatures; a "
                "hallucinated device method surfaces as an AttributeError at the real "
                "run (costing a fix round) — check the doc before every call.",
    },
    {
        "id": "no_data_fabrication",
        "text": "NEVER fabricate observations: no invented screen text, no invented "
                "res_ids, no hardcoded expectations copied from other cases. Every "
                "assertion must be derived from the case slice (intent/expected/"
                "preconditions) or from what the device actually returned.",
    },
    {
        "id": "no_side_effects_at_import",
        "text": "no side effects at import time: module body = imports + fixtures + "
                "markers + helper functions only. Real work happens inside test "
                "functions — the collect-only gate imports the module.",
    },
)


def _render_disciplines() -> str:
    return "\n".join(f"- {d['id']}: {d['text']}" for d in SCRIPT_DISCIPLINES)


# ── 工具契约（静态文本——能力面方法签名变更时同步）────────────────────
TOOL_CONTRACT: str = """\
## Tool contract — the five tools you may call, nothing else

Tool names depend on your runtime: as first-class tools they are
`testing_pytest_save` / `testing_pytest_validate` / `testing_pytest_collect` /
`testing_run_execute_pytest` / `testing_pytest_verify` (dots become underscores);
through capability_call they are `testing.pytest.save` etc. Signatures
(abbreviated):
- `pytest.save(script_id?, project_id, source, name?, code?, case_id?, change_reason?)`
  -> `{script:{id, code, version, status}}`. Creates when `script_id` absent
  (code auto TEST-xxxx; pass the case code TC-xxxx as `code` AND `case_id` when
  the dispatcher gave one — the case linkage is `case_id`, the readable code is
  `code`), updates when `script_id` given (update requires `change_reason`;
  version +1).
- `pytest.validate(source)` -> `{valid, issues:[{code, severity, message, line}]}`.
  Deterministic AST gate: import whitelist (pytest / pytest_runner /
  lubricant_testing / json / re / datetime / time / math / uuid / ...), every
  test_* must use step(), time.sleep forbidden, open/eval/exec forbidden.
  Rework loop cap: 5.
- `pytest.collect(source)` -> `{ok, stage, issues, output}`. Collection-level
  quick check (import/collection errors) — NO device, NO key. Run before the
  real run.
- `run.execute_pytest(script_id, run_id?, device_id?, envs?, api_key_id?, timeout_s?)`
  -> `{result:{scenario_id, status, duration_ms, steps:[{step_key, seq, status,
  duration_ms, description, error:{type,message,traceback}, evidence:[...]}]},
  report:{tests:[...], exit_code}}`. Real device run; steps carry error
  traceback + evidence (screenshot paths / a11y tree text). `api_key_id` is
  supplied by the orchestrator from the run config — pass it through verbatim
  when the dispatcher gave one.
- `pytest.verify(script_id, run_id, passed)` -> marks the script verified
  (passed) or back to active (failed). Call after the final green run.

Rework loop cap: 3 fix iterations after a failed real run — read `run.steps`
failures (error message + traceback + evidence paths), fix the script, re-run;
on the third failure STOP and report the case as blocked with the failure
digest, do not keep burning tokens.
"""


def _render_device_api() -> str:
    return DEVICE_API_TEXT


# ── 设备 API 文档（静态文本——框架包发版时同步；从 device.py introspect
#    自动生成的路线留给框架发版钩子）────────────────────────────────────
DEVICE_API_TEXT: str = """\
## Device API — the `device` fixture (synchronous, zero-config)

Injected by the runner via env (TESTING_*). Import nothing for it — the fixture
is the argument of your test/fixture functions:

```python
def test_filter_follow(app, device):   # device = DeviceClient
```

High-level methods (the 90% you need; step() auto-attaches screenshots on exit):
- `device.tap(*, node=|text=|res_id=|x,y)` — locate by reading the screen tree,
  resolve center, tap. `tap(text="我的卡片")` is the 90% case.
- `device.long_press / double_tap / swipe(x1,y1,x2,y2) / scroll(direction)`
- `device.type_text(str) / set_text(node, str) / press_key / press_back /
  press_home / dismiss_keyboard`
- `device.open_app(package) / get_foreground_app() -> str / open_url(url)`
- `device.screen_state(include_screenshot=True) -> ScreenState` — parsed tree
  (`state.nodes`), screen size, foreground package (`state.app()`), screenshot b64
- `device.screenshot() -> bytes` / `device.dump_tree() -> str`
- `device.find(text=|res_id=|desc=, contains=False, timeout_s=0) -> Node|None`
  (polls when timeout_s>0); `device.require_node(...)` raises with a candidate
  list when not found — prefer it over silent None
- `device.wait_visible(text=|res_id=, timeout_s=10) -> Node`
- `device.wait_foreground(package, timeout_s=15)`
- `device.visible_nodes() -> list[Node]` (onscreen only)

Low-level passthrough: `device.call(cmd, args, timeout_ms)` — cmd must be in the
28-command vocabulary (get_screen_state / tap / long_press / double_tap / swipe /
scroll / scroll_to_node / type_text / set_text / press_key / dismiss_keyboard /
press_back / press_home / press_recents / open_app / list_apps /
get_foreground_app / open_url / install_apk / install_status / uninstall_app /
shell / set_device_setting / grant_permission / push_file / screen_record_*).

Other fixtures: `http` (sync client for the system under test; base_url from
env), `ai_judge` (LLM assertion judge -> {verdict, passed, reason, raw}), `env`
(platform-injected env vars dict).

A `device` fixture argument is required for any test that uses it — the runner
injects device_id via env; never hardcode a device_id.
"""


def _render_json_example() -> str:
    example = {
        "module_docstring": "TC-0017 我的卡筛选侧栏点击可视区即时跟随（Android 真机）",
        "pytestmark": "pytest.mark.case('TC-0017')",
        "module_fixture": (
            "app fixture opens the app, waits foreground, yields, press_home teardown"
        ),
        "test_function": (
            "test_filter_follow(app, device): with step('打开筛选弹层'): ..."
        ),
    }
    return _json.dumps(example, ensure_ascii=False, indent=2)


def build_script_prompt(
    case_slice: Mapping[str, Any],
    golden_examples: Sequence[Mapping[str, Any]],
    device_api_text: str = "",
    authoring_skill: str = "",
) -> str:
    """脚本生成 agent 提示词（英文正文，按 point_gen 风格）。

    :param case_slice: 用例切片——``case.get`` 的结果（code/title/steps/expected/
        preconditions/surfaces/device_id）+ 可选 ``requirement``；**传路径不传正文**
        （dispatch-by-reference）时由调度器替换成引用。
    :param golden_examples: 2 个黄金样例脚本（``pytest.list(status="verified")`` 后人选，仿写锚）。
    :param device_api_text: 设备 API 文档（缺省用 :data:`DEVICE_API_TEXT`）。
    :param authoring_skill: 写作方法论正文（缺省从 ``pytest-script-authoring`` skill 读取；
        文件缺失时为空，提示词仍完整）。
    """
    slice_dict = dict(case_slice or {})
    goldens = list(golden_examples or [])
    api_text = device_api_text or _render_device_api()
    # 显式空串/空白 → 视为未提供，回落到 skill 文件；仍为空则整段不注入。
    skill_text = (authoring_skill or load_authoring_skill()).strip()

    sections = [
        (
            "You are a pytest script generation agent in the QA test-platform "
            "generation pipeline. You turn ONE confirmed test case into ONE runnable "
            "pytest script (a `test_*.py` file) for the pytest_runner framework. "
            "You write nothing else: no scenarios, no DSL JSON, no prose — your only "
            "output is the Python file, delivered through pytest.save."
        ),
        (
            "## Your assignment\n"
            f"- case: {json_or_see(slice_dict, 'case')}\n"
            "- Turn the case's steps/expected into test functions with step() "
            "boundaries. The script is the case's executable form — the report, the "
            "bug ticket and the rerun all read it."
        ),
        (
            "## Input — case slice (already confirmed at gate 2)\n"
            f"{json_or_see(slice_dict, 'case slice', indent=2)}\n"
            "- Write assertions derived from the case slice (intent / expected / "
            "preconditions) or from what the device actually returned — never "
            "fabricated observations."
        ),
        (
            "## Golden examples — match their shape, not their content\n"
            f"{json_or_see(list(goldens), 'golden examples', indent=2)}\n"
            "- Two golden scripts as style anchors: module docstring = case code, "
            "module fixture for app lifecycle, one test function per test point, "
            "step() per business action."
        ),
        (
            f"{api_text}"
        ),
        (
            "## Authoring methodology — the authoritative skill (pytest-script-authoring)\n"
            "Follow this method; the machine gate enforces the parts of it that are "
            "deterministic."
            f"\n{skill_text}"
        ),
        (
            "## Writing conventions — the machine gate rejects violations\n"
            f"{_render_disciplines()}"
        ),
        (
            "## Script skeleton — follow this shape\n"
            f"{_render_json_example()}\n"
            "- module docstring = case code + title\n"
            "- `pytestmark = pytest.mark.case(\"TC-xxxx\")` — required (R7)\n"
            "- module-scope `app` fixture: open_app → wait_foreground → yield → "
            "press_home teardown\n"
            "- one test function per test point of the case; step() per business "
            "action; expect() for collected assertions, assert for hard stops\n"
            "- data-driven test points → pytest.mark.parametrize (no DSL dataset_row)\n"
            "- imports: pytest + pytest_runner (step/expect) only — the gate "
            "enforces the whitelist (R2)"
        ),
        (
            "## Output contract — ONE Python file via pytest.save\n"
            "- `pytest.save(project_id=<case.project_id>, source=<the file>, "
            "code=<case.code>, case_id=<case.id>, name=<case.title>)`\n"
            "- then `pytest.validate(source)` — rework loop cap 5: fix issues and "
            "re-validate; on the 5th failure STOP and report the case as blocked "
            "with the issue digest\n"
            "- then `pytest.collect(source)` — collection-level quick check, NO "
            "device needed\n"
            "- then `run.execute_pytest(script_id, device_id=<case.device_id>, "
            "api_key_id=<given>)` — real device run\n"
            "- read `result.steps` failures (error message + traceback + evidence "
            "paths), fix, re-run — fix loop cap 3; on the third failure STOP and "
            "report blocked with the failure digest\n"
            "- final green run → `pytest.verify(script_id, run_id, passed=True)` → "
            "the case is verified (verified_by_run=executed)"
        ),
        (
            "## Hard limits\n"
            "- Do NOT invent device methods, selectors, screen text or endpoints "
            "not implied by the case slice — hallucinated references fail the gate.\n"
            "- Do NOT fabricate observations; every assertion derives from the case "
            "slice or from what the device returned.\n"
            "- Do NOT open rework loops beyond the caps (validate 5, fix 3) — STOP "
            "and report blocked with the digest instead of burning tokens.\n"
            "- Do NOT touch other cases' scripts; your assignment is ONE case."
        ),
    ]
    if not skill_text:
        # 方法论缺失（精简发布包）时不注入空标题段，提示词仍由内置契约保持完整。
        sections = [s for s in sections if "Authoring methodology" not in s]
    return "\n\n".join(sections)


def build_script_fix_prompt(
    case_slice: Mapping[str, Any],
    failures: Sequence[Mapping[str, Any]],
    previous_source: str,
    round_no: int,
) -> str:
    """失败修复 agent 提示词（读失败明细 + 旧稿 → 整份新稿）。

    :param failures: ``run.steps`` 的失败行（step 名/错误消息/traceback/证据路径）。
    :param round_no: 第几轮修复（1 起；上限 3）。
    """
    slice_dict = dict(case_slice or {})
    fail_list = list(failures or [])
    sections = [
        (
            "You are the pytest script FIX agent in the QA test-platform generation "
            "pipeline. A generated script failed its real-device run; you produce "
            "the corrected FULL script — the complete file, not a diff, not a "
            "fragment. Round "
            f"{round_no} of 3: on the third failure STOP and report the case as "
            "blocked with the failure digest."
        ),
        (
            "## The case\n"
            f"{json_or_see(slice_dict, 'case')}"
        ),
        (
            "## Failures — from run.steps (error message + traceback + evidence)\n"
            f"{json_or_see(list(fail_list), 'failures', indent=2)}\n"
            "- Diagnose each failure: selector wrong (fix the locator — require_node "
            "raises with a candidate list), environment (wait_visible / "
            "wait_foreground instead of sleep), or a real bug (do NOT paper over it: "
            "keep the assertion failing and note the bug in the failure message)."
        ),
        (
            "## Previous script\n"
            f"```python\n{previous_source}\n```\n"
            "- Fix the failures; change NOTHING else — minimal diff discipline. "
            "Keep step names stable when the step still exists (reports and reruns "
            "diff against them)."
        ),
        (
            "## Output contract\n"
            "- Return the FULL corrected file via `pytest.save(script_id, source)` "
            "(update requires change_reason — e.g. \"fix round "
            f"{round_no}: <digest>\")\n"
            "- then `pytest.validate(source)` (cap 5) → `pytest.collect(source)` → "
            "`run.execute_pytest(...)` again\n"
            "- final green run → `pytest.verify(script_id, run_id, passed=True)`"
        ),
        (
            "## Hard limits\n"
            "- Do NOT loosen assertions to make them pass — a papered-over failure "
            "is a fake green and reviewers reject it.\n"
            "- Do NOT add sleep; use wait_visible / wait_foreground.\n"
            "- Do NOT invent device methods or selectors not in the API doc / "
            "evidence.\n"
            "- Fix loop cap 3: on the third failure STOP and report blocked with "
            "the failure digest."
        ),
    ]
    return "\n\n".join(sections)


def build_script_review_prompt(
    case_slice: Mapping[str, Any],
    script_source: str,
) -> str:
    """脚本评审 agent 提示词（校验门回炉前的对抗复核）。

    评审只挑「会假绿/会误导报告」的问题，不重写——修改意见给 fix agent。
    """
    slice_dict = dict(case_slice or {})
    sections = [
        (
            "You are the pytest script REVIEW agent — an adversarial reviewer before "
            "the machine gate. You find problems that make a script green but "
            "worthless: papered-over failures, invented evidence, unstable waits. "
            "You do NOT rewrite the script — you list findings for the fix agent."
        ),
        (
            "## The case\n"
            f"{json_or_see(dict(case_slice or {}), 'case')}"
        ),
        (
            "## The script\n"
            f"```python\n{script_source}\n```\n"
            "- Judge ONLY against the case slice: every assertion must derive from "
            "the case (intent/expected/preconditions) or from what the device "
            "returned."
        ),
        (
            "## What you flag\n"
            "- assertions loosened to pass (expected removed, operator weakened, "
            "exists used where eq was implied)\n"
            "- fabricated observations (screen text / res_ids not in the case slice "
            "or device evidence)\n"
            "- sleeps or polling-by-sleep instead of wait_visible / wait_foreground\n"
            "- step names in technical language instead of business language\n"
            "- missing case marker (pytestmark) or marker with a nonexistent case "
            "code\n"
            "- time.sleep / open / eval / exec / subprocess — gate rejects, you "
            "reject too\n"
            "- evidence attachments invented (screenshots not from device evidence)"
        ),
        (
            "## Output contract\n"
            "JSON array of findings: [{\"severity\": \"blocker|major|minor\", "
            "\"step_key\": \"...|null\", \"message\": \"...\"}] — empty array means "
            "the script passes review. No prose outside the JSON."
        ),
    ]
    return "\n\n".join(sections)


def json_or_see(value: Any, label: str, *, indent: int | None = None) -> str:
    """调度器传路径不传正文（dispatch-by-reference）时的输入渲染。"""
    if value is None:
        return f"({label}: see dispatcher reference — the orchestrator injects it)"
    try:
        return _json.dumps(value, ensure_ascii=False, indent=indent, default=str)
    except (TypeError, ValueError):
        return f"({label}: unserializable, see dispatcher reference)"
