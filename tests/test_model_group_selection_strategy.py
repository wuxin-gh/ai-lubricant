import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from db import PostgresClient


def test_normalize_model_group_defaults_selection_strategy_to_sequential():
    out = PostgresClient.normalize_model_group("g1", {"models": ["m1"]})
    assert out["selection_strategy"] == "sequential"


def test_normalize_model_group_keeps_legal_selection_strategy():
    out = PostgresClient.normalize_model_group("g1", {"models": ["m1"], "selection_strategy": "random_all"})
    assert out["selection_strategy"] == "random_all"


def test_normalize_model_group_falls_back_to_sequential_on_invalid_value():
    out = PostgresClient.normalize_model_group("g1", {"models": ["m1"], "selection_strategy": "garbage"})
    assert out["selection_strategy"] == "sequential"


def test_model_group_table_has_selection_strategy_column_with_sequential_default():
    source = open("db.py", encoding="utf-8").read()
    assert "ALTER TABLE model_groups" in source
    assert "ADD COLUMN IF NOT EXISTS selection_strategy" in source
    assert "DEFAULT 'sequential'" in source


def test_model_group_row_reads_selection_strategy():
    row = {
        "name": "g1",
        "enabled": True,
        "remark": "",
        "hidden_in_admin": False,
        "extra_cache": False,
        "models": ["m1"],
        "provider_whitelist": [],
        "provider_blacklist": [],
        "use_all_api_keys": True,
        "api_key_ids": [],
        "api_key_names": [],
        "selection_strategy": "random_member",
    }
    out = PostgresClient._model_group_row(row)
    assert out["selection_strategy"] == "random_member"


import config


def test_get_model_group_strategy_falls_back_to_sequential():
    config.Config._model_groups = {"g1": {"models": ["m1"], "enabled": True}}
    assert config.Config.get_model_group_strategy("g1") == "sequential"


def test_get_model_group_strategy_returns_stored_value():
    config.Config._model_groups = {"g1": {"models": ["m1"], "enabled": True, "selection_strategy": "random_member"}}
    assert config.Config.get_model_group_strategy("g1") == "random_member"


def test_get_model_group_strategy_normalizes_invalid_value():
    config.Config._model_groups = {"g1": {"models": ["m1"], "enabled": True, "selection_strategy": "garbage"}}
    assert config.Config.get_model_group_strategy("g1") == "sequential"


def test_get_model_group_strategy_for_missing_group():
    config.Config._model_groups = {}
    assert config.Config.get_model_group_strategy("missing") == "sequential"
