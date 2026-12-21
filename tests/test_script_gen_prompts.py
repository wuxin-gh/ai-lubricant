"""脚本生成提示词测试（generation/script_gen.py）。

运行：``python -m pytest tests/test_script_gen_prompts.py -q``
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from testing_platform.generation import (
    DEVICE_API_TEXT,
    SCRIPT_DISCIPLINES,
    TOOL_CONTRACT,
    build_script_fix_prompt,
    build_script_prompt,
    build_script_review_prompt,
    load_authoring_skill,
)

CASE = {
    "code": "TC-0017",
    "title": "我的卡筛选侧栏点击可视区即时跟随",
    "steps": [{"name": "打开筛选弹层"}],
    "expected": {"click_follow": True},
    "device_id": "dev_x",
    "project_id": "22222222-2222-2222-2222-222222222222",
}
GOLDENS = [{"code": "TEST-0001", "source": "pytestmark = pytest.mark.case('TC-0001')"}]


def test_generation_prompt_contains_contract():
    prompt = build_script_prompt(CASE, GOLDENS)
    # 角色边界：只产脚本
    assert "pytest script generation agent" in prompt
    assert "your only output is the Python file" in prompt
    # 关键契约要素
    assert "TC-0017" in prompt
    assert "pytest.mark.case" in prompt
    assert "pytest.save" in prompt and "pytest.validate" in prompt
    assert "run.execute_pytest" in prompt and "pytest.verify" in prompt
    # 回炉上限
    assert "5" in prompt and "3" in prompt
    # 纪律全部进提示词
    for d in SCRIPT_DISCIPLINES:
        assert d["id"] in prompt
    # 黄金样例注入
    assert "TEST-0001" in prompt
    # 设备 API 文档注入
    assert "wait_visible" in prompt and "wait_foreground" in prompt


def test_generation_prompt_dispatch_by_reference():
    """切片为 None / 空 dict（调度器传路径不传正文）时不炸，prompt 仍完整成形。"""
    for empty in (None, {}):
        prompt = build_script_prompt(empty, empty)
        assert "pytest script generation agent" in prompt
        assert "Input" in prompt and "Output contract" in prompt
def test_fix_prompt_contains_failure_digest_and_cap():
    failures = [
        {"step_key": "s2", "status": "fail",
         "error": {"type": "AssertionError", "message": "点击品牌后可视区无变化",
                   "traceback": "Traceback ..."}},
        {"step_key": "s3", "status": "error",
         "error": {"type": "DeviceCommandError", "message": "[not_found] ..."}},
    ]
    prompt = build_script_fix_prompt(CASE, failures, "def test_old(): pass", round_no=2)
    assert "Round 2 of 3" in prompt
    assert "AssertionError" in prompt and "可视区无变化" in prompt
    assert "def test_old(): pass" in prompt
    assert "Do NOT loosen assertions" in prompt  # 不许假绿
    assert "pytest.save" in prompt


def test_review_prompt_output_is_json_only():
    prompt = build_script_review_prompt(CASE, "def test_x(): pass")
    assert "adversarial reviewer" in prompt
    assert "blocker|major|minor" in prompt
    assert "papered-over" in prompt  # 假绿是首要对象
    assert "JSON array" in prompt


def test_static_texts_are_loaded():
    # 工具契约列出五件核心方法面（save/validate/collect/execute/verify）
    assert "pytest.save" in TOOL_CONTRACT and "pytest.validate" in TOOL_CONTRACT
    assert "run.execute_pytest" in TOOL_CONTRACT and "pytest.verify" in TOOL_CONTRACT
    assert "28-command" in DEVICE_API_TEXT
    assert len(SCRIPT_DISCIPLINES) == 8
    ids = {d["id"] for d in SCRIPT_DISCIPLINES}
    assert {"step_names_are_business_language", "never_sleep",
            "no_invented_device_methods", "no_data_fabrication"} <= ids


def test_discipline_ids_unique():
    ids = [d["id"] for d in SCRIPT_DISCIPLINES]
    assert len(ids) == len(set(ids))


def test_authoring_skill_loaded_and_injected():
    """写作方法论的权威来源是 pytest-script-authoring skill，注入提示词。"""
    import testing_platform.generation.script_gen as sg

    skill = load_authoring_skill()
    assert skill, "skill 文件应随仓库提供"
    assert "Pytest Script Authoring" in skill
    # frontmatter 不进提示词
    assert "name: pytest-script-authoring" not in skill

    prompt = build_script_prompt(CASE, GOLDENS)
    assert "Authoring methodology" in prompt
    assert "Pytest Script Authoring" in prompt
    assert "name: pytest-script-authoring" not in prompt


def test_prompt_without_skill_still_complete(monkeypatch):
    """skill 文件缺失（精简发布包）时，方法论段不注入，提示词仍完整。"""
    import testing_platform.generation.script_gen as sg

    monkeypatch.setattr(sg, "_AUTHORING_SKILL_PATH", __import__("pathlib").Path("/nonexistent/SKILL.md"))
    assert load_authoring_skill() == ""
    prompt = build_script_prompt(CASE, GOLDENS)
    assert "Authoring methodology" not in prompt
    assert "pytest script generation agent" in prompt
    assert "Input" in prompt and "Writing conventions" in prompt and "Output contract" in prompt
