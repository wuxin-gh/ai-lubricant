"""pytest_runner 框架包测试：context（步骤/软断言）/ validate（AST 门）/
device（TSV 解析与语义定位）/ runner（子进程 E2E → ScenarioResult 映射）。

运行：``python -m pytest tests/test_pytest_runner.py -q``（不需要真机/DB）。
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from testing_platform.pytest_runner import context as ctx
from testing_platform.pytest_runner.context import StepRecorder, expect, step
from testing_platform.pytest_runner.device import DeviceClient, ScreenState, _parse_tsv
from testing_platform.pytest_runner.validate import validate_script


# ── context：记录器 ─────────────────────────────────────────────
def test_recorder_step_lifecycle():
    rec = StepRecorder()
    s = rec.start("打开筛选", key="s10")
    rec.finish(s, "pass", None)
    assert s.status == "pass"
    assert s.duration_ms >= 0
    assert rec.steps[0].key == "s10"


def test_recorder_failed_check_marks_step_fail():
    rec = StepRecorder()
    s = rec.start("软断言")
    rec.add_check(ctx.Check("equal", False, "mismatch", expected=2, actual=1))
    rec.finish(s, "pass", None)
    assert s.status == "fail"  # 软断言失败 → 步骤行必须红


def test_recorder_attach_without_evidence_root_is_memory():
    rec = StepRecorder()
    rec.start("带附件")
    entry = rec.attach(b"\xff\xd8fake", "shot.jpg", "image/jpeg")
    assert entry["kind"] == "b64"
    assert rec.steps[0].evidence == [entry]


def test_recorder_attach_writes_file(tmp_path):
    ctx.set_evidence_root(str(tmp_path))
    try:
        rec = StepRecorder()
        rec.start("写盘")
        entry = rec.attach(b"tree-text", "tree.txt", "text/plain")
        assert entry["kind"] == "file"
        assert (tmp_path / entry["path"]).read_bytes() == b"tree-text"
    finally:
        ctx.set_evidence_root(None)


def test_recorder_evidence_paths_dont_collide_across_tests(tmp_path):
    """多 test 同名 step key（都叫 s1）时，test_scope 段防跨 test 覆盖（2026-11-19 审计）。"""
    ctx.set_evidence_root(str(tmp_path))
    try:
        rec_a = StepRecorder()
        rec_a.test_scope = "test_one"
        rec_a.start("打开", key="s1")
        entry_a = rec_a.attach(b"AAA", "after.jpg", "image/jpeg")

        rec_b = StepRecorder()
        rec_b.test_scope = "test_two"
        rec_b.start("打开", key="s1")
        entry_b = rec_b.attach(b"BBB", "after.jpg", "image/jpeg")

        assert entry_a["path"] != entry_b["path"]
        assert b"AAA" == (tmp_path / entry_a["path"]).read_bytes()
        assert b"BBB" == (tmp_path / entry_b["path"]).read_bytes()
    finally:
        ctx.set_evidence_root(None)


def test_recorder_attach_same_step_no_overwrite(tmp_path):
    """同一步骤内用户 attach 与自动截图同 seq：文件名段区分，不互相覆盖。"""
    ctx.set_evidence_root(str(tmp_path))
    try:
        rec = StepRecorder()
        rec.start("一步")
        user_entry = rec.attach(b"USER", "custom.jpg", "image/jpeg")
        auto_entry = rec.attach(b"AUTO", "after.jpg", "image/jpeg")
        assert user_entry["path"] != auto_entry["path"]
        assert (tmp_path / user_entry["path"]).read_bytes() == b"USER"
        assert (tmp_path / auto_entry["path"]).read_bytes() == b"AUTO"
    finally:
        ctx.set_evidence_root(None)


def test_step_outside_pytest_raises():
    ctx._recorder = None
    with pytest.raises(RuntimeError):
        with step("x"):
            pass


# ── validate：AST 门 ────────────────────────────────────────────
GOOD = '''
import pytest
from pytest_runner import step, expect
pytestmark = pytest.mark.case("TC-0001")

def test_ok():
    with step("打开"):
        expect(1).equal(1)
'''
BAD = '''
import subprocess
import time
def test_foo():
    time.sleep(2)
    open("/etc/passwd")
    eval("1+1")
'''

@pytest.mark.parametrize("source,expect_valid", [(GOOD, True), (BAD, False), ("", False)])
def test_validate_basic(source, expect_valid):
    result = validate_script(source)
    assert result["valid"] == expect_valid, result

def test_validate_flags_each_rule():
    issues = {i["code"] for i in validate_script(BAD)["issues"]}
    assert "R2_import" in issues       # subprocess
    assert "R4_sleep" in issues        # time.sleep
    assert "R5_forbidden_call" in issues  # open / eval
    assert "R3_no_step" in issues      # test_foo 无 step

def test_validate_syntax_error_has_line():
    result = validate_script("def test_x(:\n    pass")
    assert not result["valid"]
    assert result["issues"][0]["code"] == "R1_syntax"
    assert result["issues"][0]["line"] == 1

def test_validate_no_test_function():
    result = validate_script("x = 1")
    assert not result["valid"]
    assert any(i["code"] == "R1_no_test" for i in result["issues"])

def test_validate_case_marker_is_warning_only():
    source = GOOD.replace('pytestmark = pytest.mark.case("TC-0001")', "")
    result = validate_script(source)
    assert result["valid"]
    assert any(i["code"] == "R7_no_case_marker" for i in result["issues"])


# ── device：TSV 解析 ────────────────────────────────────────────
TSV = (
    "note:a\nnote:b\napp:com.icard.app activity:MainActivity\n"
    "screen:1080x2400 density:440 orientation:0\n"
    "node_id\tclass\ttext\tdesc\tres_id\tbounds\tflags\n"
    "n1\tButton\t我的卡片\t\tcom.icard.app:id/card\t100,200,300,400\ton clk\n"
    "n2\tText\t品牌\t分类\t\t0,642,200,742\ton\n"
    "n3\tText\t\t品牌状态\t\t0,900,200,1000\ton off\n"
    "hierarchy:\n  n1\n  n2\n"
)

def test_parse_tsv_rows():
    nodes = _parse_tsv(TSV)
    assert len(nodes) == 3
    n1 = nodes[0]
    assert n1.node_id == "n1" and n1.text == "我的卡片" and n1.clickable
    assert n1.center == (200, 300)
    assert n1.res_id == "com.icard.app:id/card"

def test_screen_state_find_and_visible():
    state = ScreenState({"w": 1080, "h": 2400}, TSV, None, {})
    assert state.app() == "com.icard.app"
    assert state.width() == 1080
    hit = state.find(text="品牌")
    assert hit and hit.node_id == "n2"
    assert state.find(desc="品牌状态") and state.find(desc="品牌状态").node_id == "n3"
    # offscreen 节点不在 visible_nodes
    visible_ids = {n.node_id for n in state.visible_nodes()}
    assert "n3" not in visible_ids and "n1" in visible_ids

def test_screen_state_find_contains():
    state = ScreenState({"w": 1080, "h": 2400}, TSV, None, {})
    assert state.find(text="卡", contains=True).node_id == "n1"


class FakeTransport:
    """内存 Transport：预置命令应答。"""

    def __init__(self, screen: str = TSV) -> None:
        self.screen = screen
        self.calls: list[tuple[str, dict]] = []

    def call(self, device_id, cmd, args, timeout_ms):
        self.calls.append((cmd, args))
        if cmd == "get_screen_state":
            return {"screen": {"w": 1080, "h": 2400}, "tree": self.screen,
                    "screenshot": {"b64": "aGVsbG8="}}
        if cmd == "get_foreground_app":
            return {"package": "com.icard.app"}
        if cmd == "tap":
            return {}
        raise AssertionError(f"unexpected cmd {cmd}")


def test_device_client_tap_by_text():
    transport = FakeTransport()
    client = DeviceClient(transport, device_id="dev_x")
    client.tap(text="我的卡片")
    cmds = [c for c, _ in transport.calls]
    assert cmds == ["get_screen_state", "tap"]  # 读树 → tap node_id
    tap_args = transport.calls[-1][1]
    assert tap_args == {"node_id": "n1"}


def test_device_client_require_node_raises_with_candidates():
    client = DeviceClient(FakeTransport(), device_id="dev_x")
    with pytest.raises(Exception) as excinfo:
        client.tap(text="不存在的节点", res_id=None)
    assert "不存在的节点" in str(excinfo.value)


def test_device_client_screenshot_decodes():
    client = DeviceClient(FakeTransport(), device_id="dev_x")
    assert client.screenshot() == b"hello"


def test_device_client_unknown_cmd_rejected():
    client = DeviceClient(FakeTransport(), device_id="dev_x")
    with pytest.raises(Exception):
        client.call("not_a_cmd")


def test_device_client_wait_foreground_ok():
    client = DeviceClient(FakeTransport(), device_id="dev_x")
    client.wait_foreground("com.icard.app", timeout_s=1)


def test_device_client_wait_foreground_timeout():
    client = DeviceClient(FakeTransport(), device_id="dev_x")
    with pytest.raises(Exception) as excinfo:
        client.wait_foreground("com.other.app", timeout_s=0.3, poll_s=0.1)
    assert "com.other.app" in str(excinfo.value)


# ── runner：子进程 E2E（无设备玩具脚本）─────────────────────────
RUNNER_SRC = '''
import pytest
from pytest_runner import step, expect
pytestmark = pytest.mark.case("TC-9001")

def test_ok():
    with step("打开"):
        expect(1).equal(1)

def test_fail():
    with step("软断言失败"):
        expect(1).equal(2, message="mismatch")
    with step("硬失败"):
        assert False, "boom"
'''


class _FakeScript:
    id = "11111111-1111-1111-1111-111111111111"
    code = "TEST-0001"
    source = RUNNER_SRC
    project_id = "22222222-2222-2222-2222-222222222222"


def test_runner_e2e_and_mapping(tmp_path):
    from testing_platform.pytest_runner.runner import execute_script

    result, report = execute_script(
        _FakeScript(), base_url="http://127.0.0.1:8001", api_key="",
        device_id=None, run_id=None, env_vars={},
        evidence_root=str(tmp_path), timeout_s=120,
    )
    assert result.status == "fail"
    assert result.scenario_code == "TEST-0001"
    by_key = {s.step_key: s for s in result.steps}
    assert by_key["test_ok.s1"].status == "pass"
    assert by_key["test_fail.s1"].status == "fail"   # 软断言失败也要红
    assert by_key["test_fail.s2"].status == "fail"
    assert by_key["test_fail.s2"].error["type"] == "AssertionError"
    assert "boom" in by_key["test_fail.s2"].error["message"]
    # seq 平铺（test_ok 1 步 + test_fail 2 步）
    assert [s.seq for s in result.steps] == [10, 20, 30]
    # 汇总
    assert result.summary["fail"] == 2 and result.summary["pass"] == 1


def test_runner_syntax_error_script(tmp_path):
    from testing_platform.pytest_runner.runner import execute_script

    class Bad:
        id = "3"
        code = "TEST-0002"
        source = "def broken(:\n"
        project_id = "4"

    # 语法错的脚本 pytest 收集失败 → 报告空 → 结果 must be error（不是假装 pass）
    result, _report = execute_script(Bad(), base_url="http://127.0.0.1:8001", api_key="",
                                     device_id=None, run_id=None, env_vars={},
                                     evidence_root=str(tmp_path), timeout_s=60)
    assert result.status == "error"
    assert result.error and result.error["type"] == "PytestCollectionError"
    assert result.steps == []


def test_collect_check_rejects_bad_import():
    from testing_platform.pytest_runner.runner import collect_check

    out = collect_check("import socket\n")
    assert not out["ok"]
    assert any(i["code"] == "R2_import" for i in out["issues"])
