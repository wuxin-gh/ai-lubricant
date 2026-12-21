"""轮次静默超时按任务类型放大（conversation_node._resolve_turn_silence_timeout）。

优先级：环境变量 > 任务级配置（chat_settings / agent metadata）> 类型默认
（探索类 1800s / 普通任务 900s，普通行为不变）。
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "server"))

import os

os.environ.setdefault("AI_LUBRICANT_COMPAT_ENABLED", "true")

from agent_service_v2 import conversation_node as cn

_EXPLORER = {
    "name": "explorer-android",
    "display_name": "Android 探索测试",
    "description": "按 charter×人格驱动 Android 真机探索，产出缺陷草稿与用例提案。",
    "metadata": {},
}
_NORMAL = {"name": "backend-developer", "display_name": "后端开发", "description": "", "metadata": {}}


def test_default_normal_agent_900(monkeypatch):
    monkeypatch.delenv("LUBRICANT_TURN_SILENCE_TIMEOUT", raising=False)
    timeout, source = cn._resolve_turn_silence_timeout({}, _NORMAL, [])
    assert timeout == 900.0
    assert source == "default"


def test_explorer_by_name_gets_1800(monkeypatch):
    monkeypatch.delenv("LUBRICANT_TURN_SILENCE_TIMEOUT", raising=False)
    timeout, source = cn._resolve_turn_silence_timeout({}, _EXPLORER, [])
    assert timeout == 1800.0
    assert source == "exploratory task default"


def test_explorer_by_description_keyword(monkeypatch):
    monkeypatch.delenv("LUBRICANT_TURN_SILENCE_TIMEOUT", raising=False)
    row = {"name": "qa-bot", "display_name": "", "description": "负责真机探索测试", "metadata": {}}
    timeout, source = cn._resolve_turn_silence_timeout({}, row, [])
    assert timeout == 1800.0


def test_explorer_by_metadata_role(monkeypatch):
    monkeypatch.delenv("LUBRICANT_TURN_SILENCE_TIMEOUT", raising=False)
    row = {"name": "qa-bot", "display_name": "", "description": "",
           "metadata": {"task_type": "exploratory"}}
    timeout, source = cn._resolve_turn_silence_timeout({}, row, [])
    assert timeout == 1800.0


def test_explorer_by_activated_skill(monkeypatch):
    monkeypatch.delenv("LUBRICANT_TURN_SILENCE_TIMEOUT", raising=False)
    timeout, _ = cn._resolve_turn_silence_timeout({}, _NORMAL, [{"name": "exploratory-ios-session"}])
    assert timeout == 1800.0


def test_metadata_json_string_decoded(monkeypatch):
    monkeypatch.delenv("LUBRICANT_TURN_SILENCE_TIMEOUT", raising=False)
    row = {"name": "qa-bot", "metadata": '{"task_kind": "exploration"}'}
    timeout, source = cn._resolve_turn_silence_timeout({}, row, [])
    assert timeout == 1800.0
    assert source == "exploratory task default"


def test_task_level_metadata_override_wins_over_type(monkeypatch):
    monkeypatch.delenv("LUBRICANT_TURN_SILENCE_TIMEOUT", raising=False)
    row = dict(_EXPLORER, metadata={"turn_silence_timeout": 3000})
    timeout, source = cn._resolve_turn_silence_timeout({}, row, [])
    assert timeout == 3000.0
    assert source == "agent metadata.turn_silence_timeout"


def test_chat_settings_override_wins_over_metadata(monkeypatch):
    monkeypatch.delenv("LUBRICANT_TURN_SILENCE_TIMEOUT", raising=False)
    conv = {"chat_settings": {"turn_silence_timeout": 2400}}
    row = dict(_NORMAL, metadata={"turn_silence_timeout": 3000})
    timeout, source = cn._resolve_turn_silence_timeout(conv, row, [])
    assert timeout == 2400.0
    assert source == "chat_settings.turn_silence_timeout"


def test_env_beats_everything(monkeypatch):
    monkeypatch.setenv("LUBRICANT_TURN_SILENCE_TIMEOUT", "60")
    timeout, source = cn._resolve_turn_silence_timeout(
        {"chat_settings": {"turn_silence_timeout": 2400}}, _EXPLORER, []
    )
    assert timeout == 60.0
    assert "LUBRICANT_TURN_SILENCE_TIMEOUT" in source


def test_invalid_values_ignored(monkeypatch):
    monkeypatch.delenv("LUBRICANT_TURN_SILENCE_TIMEOUT", raising=False)
    # 负数 / 非数值 / 坏 JSON 都忽略，落到类型默认
    conv = {"chat_settings": {"turn_silence_timeout": -5}}
    row = {"name": "qa", "metadata": '{"turn_silence_timeout": "abc"}'}
    timeout, source = cn._resolve_turn_silence_timeout(conv, row, [])
    assert timeout == 900.0 and source == "default"


def test_chat_settings_non_dict_ignored(monkeypatch):
    monkeypatch.delenv("LUBRICANT_TURN_SILENCE_TIMEOUT", raising=False)
    timeout, _ = cn._resolve_turn_silence_timeout({"chat_settings": "oops"}, _NORMAL, [])
    assert timeout == 900.0
