"""渠道配置变量（account_schema().channel_config）的落库契约。

spec 声明渠道级变量（国内站/国际站这类），前端「基础配置」tab 渲染、用户改值，
值落渠道配置 JSONB 的 `channel_config` 键，spec 运行时 `p._channel_get(key)` 读取。
PUT 入口必须**按声明校验**：未声明的键拒绝（不做自由存储）、类型按声明归一。
"""
from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "server"))

import admin as A  # noqa: E402

_SCHEMA = {
    "channel_config": [
        {"key": "deploy_region", "label": {"zh": "部署区域"}, "type": "select",
         "options": [{"value": "intl"}, {"value": "cn"}], "default": "intl"},
        {"key": "show_beta", "label": "Beta", "type": "bool", "default": False},
        {"key": "limit", "label": "Limit", "type": "int"},
        {"key": "note", "label": "Note", "type": "string"},
    ],
}


def _norm(raw):
    with patch.object(A, "_provider_account_schema", return_value=_SCHEMA), \
         patch.object(A, "_get_provider_class", side_effect=Exception("no spec")):
        return A._normalize_channel_config_values("cb", {}, raw)


def test_normalizes_by_declared_type():
    assert _norm({"deploy_region": "cn", "show_beta": "true", "limit": "5", "note": 42}) == {
        "deploy_region": "cn", "show_beta": True, "limit": 5, "note": "42",
    }


def test_rejects_undeclared_key():
    with pytest.raises(Exception) as ei:
        _norm({"evil": 1})
    assert getattr(ei.value, "status_code", None) == 400


def test_rejects_invalid_select_value():
    with pytest.raises(Exception) as ei:
        _norm({"deploy_region": "mars"})
    assert getattr(ei.value, "status_code", None) == 400


def test_rejects_non_int_for_int_var():
    with pytest.raises(Exception) as ei:
        _norm({"limit": "abc"})
    assert getattr(ei.value, "status_code", None) == 400


def test_none_resets_to_declared_default():
    """None = 恢复默认：不落键（读的时候回落声明 default）。"""
    assert _norm({"deploy_region": None}) == {}


def test_non_dict_payload_rejected():
    with pytest.raises(Exception) as ei:
        _norm(["deploy_region"])
    assert getattr(ei.value, "status_code", None) == 400
