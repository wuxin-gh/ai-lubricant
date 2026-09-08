"""Pure-function tests for the GitHub recognition helpers.

No network: parse_github_input, build_*_manifest, pick_skill_entry. The probe
itself (recognize_repo) hits GitHub and is covered by the recognize endpoint
in plan verification #1, not here.
"""
from user_platform.github_recognize import (
    build_plugin_manifest,
    build_skill_manifest,
    parse_github_input,
    pick_skill_entry,
)


def test_parse_github_input_accepts_owner_repo_shorthand():
    assert parse_github_input("owner/repo") == ("owner/repo", "", "")


def test_parse_github_input_accepts_https_url():
    assert parse_github_input("https://github.com/owner/repo") == ("owner/repo", "", "")
    assert parse_github_input("https://github.com/owner/repo.git") == ("owner/repo", "", "")


def test_parse_github_input_accepts_tree_url_with_subpath():
    assert parse_github_input(
        "https://github.com/owner/repo/tree/main/skills/foo"
    ) == ("owner/repo", "main", "skills/foo")


def test_parse_github_input_accepts_blob_url():
    assert parse_github_input(
        "https://github.com/owner/repo/blob/v1.2/SKILL.md"
    ) == ("owner/repo", "v1.2", "SKILL.md")


def test_parse_github_input_accepts_ssh_url():
    assert parse_github_input("git@github.com:owner/repo.git") == ("owner/repo", "", "")


def test_parse_github_input_rejects_non_github_host():
    assert parse_github_input("https://gitee.com/owner/repo") == ("", "", "")
    assert parse_github_input("not a url") == ("", "", "")


def test_build_skill_manifest_has_github_clone_coords_resolve_reads():
    """resolve_reference_specs skill branch reads install_method (→should_skip_mirror),
    resource.url/path/ref, and source_url. All must be present and github_clone."""
    entry = {"name": "My Skill", "path": "skills/my", "entry": "SKILL.md", "editors": ["claude"]}
    m = build_skill_manifest("owner/repo", "main", entry)
    assert m["install_method"] == "github_clone"
    assert m["source_url"] == "https://github.com/owner/repo.git"
    assert m["resource"] == {
        "source": "github",
        "url": "https://github.com/owner/repo.git",
        "path": "skills/my",
        "ref": "main",
    }
    assert m["id"] == "github:owner/repo:skills/my"
    assert m["name"] == "My Skill"
    assert m["version"] == "main"


def test_build_skill_manifest_root_skill_has_no_subpath_in_market_id():
    m = build_skill_manifest("owner/repo", "dev", {"path": "", "name": ""})
    assert m["resource"]["path"] == ""
    assert m["name"] == "repo"  # falls back to repo short name
    assert m["id"] == "github:owner/repo"


def test_build_plugin_manifest_exposes_download_url_resolve_reads():
    plugin_spec = {"download_url": "https://github.com/o/r/archive/refs/heads/main.zip",
                   "provider": "claude", "entry": ".claude-plugin/marketplace.json"}
    m = build_plugin_manifest("o/r", "main", plugin_spec, version="abc123")
    assert m["download_url"] == plugin_spec["download_url"]
    assert m["version"] == "abc123"
    assert m["id"] == "github:o/r"


def test_build_plugin_manifest_synthesizes_archive_url_when_probe_found_no_manifest():
    m = build_plugin_manifest("o/r", "main", {})
    assert m["download_url"] == "https://github.com/o/r/archive/refs/heads/main.zip"


def test_build_skill_manifest_overrides_name_and_description():
    """识别后用户可编辑名称/描述——编辑值必须覆盖探针默认值。"""
    entry = {"name": "probed-name", "path": "", "entry": "SKILL.md", "editors": ["claude"]}
    m = build_skill_manifest("o/r", "main", entry, name="我改的名", display_name="显示名", description="我改的描述")
    assert m["name"] == "我改的名"
    assert m["display_name"] == "显示名"
    assert m["description"] == "我改的描述"
    # 坐标不受 override 影响
    assert m["resource"]["url"] == "https://github.com/o/r.git"
    assert m["install_method"] == "github_clone"


def test_build_plugin_manifest_overrides_name_and_description():
    plugin_spec = {"download_url": "https://github.com/o/r/archive/refs/heads/main.zip", "provider": "claude"}
    m = build_plugin_manifest("o/r", "main", plugin_spec, name="改名", description="新描述")
    assert m["name"] == "改名"
    assert m["display_name"] == "改名"
    assert m["description"] == "新描述"
    assert m["download_url"] == plugin_spec["download_url"]


def test_pick_skill_entry_defaults_to_first():
    entries = [{"name": "a"}, {"name": "b"}]
    assert pick_skill_entry(entries, None)["name"] == "a"
    assert pick_skill_entry(entries, 1)["name"] == "b"


def test_pick_skill_entry_empty_or_bad_index_returns_none_or_first():
    assert pick_skill_entry([], 0) is None
    # out-of-range index falls back to 0
    assert pick_skill_entry([{"name": "a"}], 99)["name"] == "a"
