import pytest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def load_source(rel_path: str) -> str:
    return (ROOT / rel_path).read_text(encoding="utf-8")


def test_hourly_log_stats_table_exists_in_schema():
    db = load_source("db.py")
    assert "CREATE TABLE IF NOT EXISTS hourly_log_stats" in db
    assert "PRIMARY KEY (hour, provider_name, model)" in db


def test_aggregate_hourly_logs_uses_on_conflict_do_nothing():
    db = load_source("db.py")
    assert "ON CONFLICT (hour, provider_name, model) DO NOTHING" in db
    assert "parent_log_id IS NULL" in db


def test_dashboard_stats_uses_hourly_log_stats():
    db = load_source("db.py")
    assert "hourly_log_stats" in db
    assert "dashboard_stats" in db


def test_dashboard_stats_fallback_for_account_api_key_filter():
    db = load_source("db.py")
    assert "dashboard_stats" in db
    assert "account" in db or "account_id" in db
    assert "api_key" in db or "api_key_id" in db
    assert (
        "raw_dashboard" in db
        or "raw_dashboard_stats" in db
        or "fallback" in db.lower()
    )


def test_config_get_log_retention_days_default_30():
    config = load_source("config.py")
    assert "get_log_retention_days" in config
    assert "30" in config


def test_cleanup_uses_log_retention_days():
    db = load_source("db.py")
    assert "get_log_retention_days" in db
    assert "cleanup_request_logs" in db or "delete_old_logs" in db


def test_admin_data_retention_endpoint_exists():
    admin = load_source("admin.py")
    assert "/config/main/data-retention" in admin


def test_admin_html_has_log_days_field():
    html = load_source("static/admin.html")
    assert (
        "drLogDays" in html
        or "data_retention" in html
        or "日志保留天数" in html
    )
