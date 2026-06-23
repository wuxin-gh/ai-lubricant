from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SOP_DIR = ROOT / "agent" / "sop"


REQUIRED_SOPS = {
    "memory_management_sop.md": [
        "# Memory Management SOP",
        "memory_update",
        "memory_query",
        "L1",
        "L2",
        "L3",
        "L4",
        "Limitations",
    ],
    "goal_hive_sop.md": [
        "# Goal Hive SOP",
        "bbs_post",
        "bbs_read",
        "claim_task",
        "Subagent",
        "Limitations",
    ],
    "scheduled_task_sop.md": [
        "# Scheduled Task SOP",
        "AgentScheduler",
        "add_cron",
        "due_jobs",
        "mark_result",
        "scheduler_create",
        "scheduler_list",
        "scheduler_cancel",
        "scheduler_run_now",
        "AgentTaskRunner",
        "APScheduler",
        "Limitations",
    ],
    "browser_sop.md": [
        "# Browser SOP",
        "cdp-bridge-mcp",
        "currently unavailable",
        "setup is pending",
        "Limitations",
    ],
}


def test_required_agent_sop_files_exist_with_key_content():
    for filename, expected_terms in REQUIRED_SOPS.items():
        path = SOP_DIR / filename
        assert path.is_file(), f"missing SOP file: {path}"
        text = path.read_text(encoding="utf-8")
        missing = [term for term in expected_terms if term not in text]
        assert not missing, f"{filename} is missing expected terms: {missing}"
