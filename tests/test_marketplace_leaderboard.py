"""外部榜单同步与候选池发布的口径测试。

覆盖的是产品硬约束，不是实现细节：
* 同步默认关闭（opt-in），未配置的部署不跑
* 归类按「安装形态」而非上游 board
* 仅浏览条目不可发布
* 批量发布的 published/skipped/failed 语义
* agent 补全只写草稿，绝不改发布状态
"""
from __future__ import annotations

import monkeycode_compat.marketplace.leaderboard_sync as sync
import monkeycode_compat.marketplace.leaderboard_launch_agent as launch_agent
from monkeycode_compat.marketplace.source_config import _normalize


# ── 配置：默认关闭 ────────────────────────────────────────────────────────────


def test_leaderboard_sync_disabled_by_default():
    """没配过的部署必须是关的——绝大多数部署不该去抓外部榜单。"""
    cfg = _normalize({})
    assert cfg["leaderboard_sync_enabled"] is False
    assert cfg["leaderboard_launch_agent_id"] == 0


def test_leaderboard_sync_enabled_only_when_explicitly_true():
    assert _normalize({"leaderboard_sync_enabled": True})["leaderboard_sync_enabled"] is True
    # 字符串/1 之类的含糊值不算开启，避免误配就开始抓
    assert _normalize({"leaderboard_sync_enabled": "true"})["leaderboard_sync_enabled"] is False
    assert _normalize({"leaderboard_sync_enabled": 1})["leaderboard_sync_enabled"] is False


def test_interval_hours_clamped():
    # 0/空 视为未配置，回落默认 24h（与其它 marketplace 配置项一致的口径）
    assert _normalize({"leaderboard_sync_interval_hours": 0})["leaderboard_sync_interval_hours"] == 24
    assert _normalize({})["leaderboard_sync_interval_hours"] == 24
    # 显式值按上下界收敛，防止误配成每分钟抓或几年一次
    assert _normalize({"leaderboard_sync_interval_hours": -5})["leaderboard_sync_interval_hours"] == 1
    assert _normalize({"leaderboard_sync_interval_hours": 99999})["leaderboard_sync_interval_hours"] == 720
    assert _normalize({"leaderboard_sync_interval_hours": 24})["leaderboard_sync_interval_hours"] == 24


def test_resolve_boards_filters_unknown():
    boards = sync.resolve_boards({"leaderboard_boards": "skills,mcp,bogus"})
    assert boards == ["skills", "mcp"]
    # 留空回落内置默认（全同步五个）
    assert sync.resolve_boards({}) == ["skills", "mcp", "prompts", "frameworks", "research"]


# ── 归类：按安装形态，不按 board ──────────────────────────────────────────────


def test_awesome_directory_is_browse_only():
    """awesome 列表是一篇 README，不是可装物——即便在 mcp 榜里也不可安装。"""
    verdict = sync.classify("mcp", {
        "full_name": "punkpeye/awesome-mcp-servers",
        "description": "A collection of MCP servers.",
    })
    assert verdict["installable"] is False
    assert verdict["target_module"] == ""
    assert "directory_list" in verdict["labels"]


def test_frameworks_and_research_are_browse_only():
    """langchain 这类开发库不是给编辑器装的扩展，四类里没有它的位置。"""
    for board in ("frameworks", "research"):
        verdict = sync.classify(board, {"full_name": "langchain-ai/langchain", "description": "LLM framework"})
        assert verdict["installable"] is False, board
        assert verdict["target_module"] == "", board


def test_real_mcp_server_gets_mcp_module_and_launch_label():
    verdict = sync.classify("mcp", {
        "full_name": "github/github-mcp-server",
        "description": "GitHub's official MCP Server",
    })
    assert verdict["target_module"] == "mcp"
    assert verdict["installable"] is True
    # 上游没给 endpoint/命令，必须标出来待补
    assert "needs_launch_spec" in verdict["labels"]


def test_skills_board_maps_to_skill_module():
    """skills 榜一比一归为 skill——上游榜单就是类型，不再留空让管理员手填。"""
    verdict = sync.classify("skills", {
        "full_name": "obra/superpowers",
        "description": "An agentic skills framework & software development methodology that works.",
    })
    assert verdict["target_module"] == "skill"
    assert verdict["installable"] is True


def test_prompts_board_maps_to_prompt_module():
    verdict = sync.classify("prompts", {
        "full_name": "someone/awesome-prompt-pack",
        "description": "A curated prompt.",
    })
    # 注意：含 awesome 目录特征的会先被判为仅浏览，这里用不含该特征的样本。
    verdict2 = sync.classify("prompts", {"full_name": "someone/prompt-pack", "description": "prompt"})
    assert verdict2["target_module"] == "prompt"
    assert verdict2["installable"] is True


def test_to_item_maps_upstream_fields():
    item = sync.to_item("mcp", {
        "full_name": "github/github-mcp-server",
        "url": "https://github.com/github/github-mcp-server",
        "description": "GitHub's official MCP Server",
        "stars": 29976,
        "forks": 100,
        "language": "Go",
        "topics": ["mcp"],
        "category": "official",
        "use_cases": ["代码工具"],
        "updated_at": "2026-08-26T02:50:48Z",
    }, rank=3)
    assert item is not None
    assert item["repo_full_name"] == "github/github-mcp-server"
    assert item["stars"] == 29976
    assert item["target_module"] == "mcp"
    assert item["upstream_rank"] == 3
    assert item["upstream_updated_at"] is not None


def test_to_item_rank_defaults_to_none():
    """不传 rank（旧调用方）不得硬塞 0——0 会被当成「榜首」参与排序。"""
    item = sync.to_item("skills", {"full_name": "obra/superpowers", "description": "skills"})
    assert item is not None
    assert item["upstream_rank"] is None


def test_to_item_prefills_install_spec_and_external_data():
    """同步即建完整草稿：skill/plugin 预填默认安装参数，external_data 快照上游原文。"""
    item = sync.to_item("skills", {
        "full_name": "obra/superpowers",
        "description": "An agentic skills framework.",
        "stars": 1200,
        "topics": ["skill", "agent"],
        "category": "skill",
    }, rank=1)
    assert item is not None
    assert item["target_modules"] == ["skill"]
    # skill 预填 github_clone 默认
    assert item["install_spec"]["skill"]["install_method"] == "github_clone"
    assert item["install_spec"]["skill"]["ref"] == "main"
    # external_data 是只读快照，含上游原文
    assert item["external_data"]["board"] == "skills"
    assert item["external_data"]["repo_full_name"] == "obra/superpowers"
    assert item["external_data"]["stars"] == 1200
    assert item["external_data"]["raw"]["category"] == "skill"


def test_to_item_multi_module_prefills_both_install_specs():
    """一条既是 skill 又是 plugin：两个安装配置都预填。"""
    item = sync.to_item("skills", {
        "full_name": "a/b", "description": "x", "category": "skill plugin",
    })
    assert item is not None
    assert set(item["target_modules"]) == {"skill", "plugin"}
    assert "skill" in item["install_spec"]
    assert item["install_spec"]["plugin"]["download_url"].endswith("/archive/refs/heads/main.tar.gz")


def test_browse_only_item_has_empty_install_spec():
    """仅浏览（frameworks）无分类，不预填安装参数。"""
    item = sync.to_item("frameworks", {"full_name": "langchain-ai/langchain", "description": "LLM framework"})
    assert item is not None
    assert item["target_modules"] == []
    assert item["install_spec"] == {}


def test_manual_item_source_and_classification():
    """手动添加：source=manual、board=manual，按 topics/描述预分类。"""
    meta = {
        "html_url": "https://github.com/owner/repo",
        "description": "an mcp server",
        "stargazers_count": 42,
        "forks_count": 3,
        "language": "Python",
        "topics": ["mcp"],
        "updated_at": "2026-08-26T02:50:48Z",
    }
    item = sync.manual_item("owner/repo", meta)
    assert item is not None
    assert item["source"] == "manual"
    assert item["board"] == "manual"
    assert item["repo_full_name"] == "owner/repo"
    assert item["stars"] == 42
    # topics 拼进 category → 命中 mcp
    assert "mcp" in item["target_modules"]


def test_manual_item_rejects_malformed():
    assert sync.manual_item("no-slash", {}) is None


def test_to_item_rejects_malformed_repo():
    assert sync.to_item("mcp", {"full_name": ""}) is None
    assert sync.to_item("mcp", {"full_name": "no-slash"}) is None


# ── agent 补全：只写草稿 ──────────────────────────────────────────────────────


def test_normalize_spec_stdio():
    spec = launch_agent.normalize_spec({
        "kind": "stdio", "command": "npx", "args": ["-y", "server"],
        "env": ["API_KEY"], "confidence": "high", "notes": "ok",
    })
    assert spec["kind"] == "stdio"
    assert spec["command"] == "npx"
    assert spec["args"] == ["-y", "server"]
    assert spec["env"] == ["API_KEY"]


def test_normalize_spec_repository_info():
    """批量识别扩展：描述/场景/topics 收敛后保留，非法形态不影响仓库信息。"""
    spec = launch_agent.normalize_spec({
        "kind": "none",
        "description": "  一段中文介绍  ",
        "use_cases": ["代码辅助", "研发流程", ""],
        "topics": ["agent", "skill", ""],
    })
    assert spec["description"] == "一段中文介绍"
    assert spec["use_cases"] == ["代码辅助", "研发流程"]
    assert spec["topics"] == ["agent", "skill"]


def test_normalize_spec_remote_rejects_non_https_and_bad_transport():
    spec = launch_agent.normalize_spec({
        "kind": "remote", "url": "http://insecure.example", "transport": "websocket",
    })
    # 非 HTTPS 与非法 transport 一律丢弃，不硬塞进库
    assert spec["url"] == ""
    assert spec["transport"] == ""


def test_normalize_spec_unknown_kind_becomes_none():
    assert launch_agent.normalize_spec({"kind": "magic"})["kind"] == "none"
    assert launch_agent.normalize_spec({})["kind"] == "none"


def test_is_usable_requires_concrete_launch_info():
    assert launch_agent._is_usable({"kind": "stdio", "command": "npx"}) is True
    assert launch_agent._is_usable({"kind": "stdio", "command": ""}) is False
    assert launch_agent._is_usable({"kind": "remote", "url": "https://x", "transport": "sse"}) is True
    assert launch_agent._is_usable({"kind": "remote", "url": "https://x", "transport": ""}) is False
    assert launch_agent._is_usable({"kind": "none"}) is False


def test_extract_json_from_fenced_and_bare_output():
    fenced = [{"content": 'blah\n```json\n{"kind":"stdio","command":"npx"}\n```\ntail'}]
    assert launch_agent._extract_json(fenced)["command"] == "npx"
    bare = [{"content": '{"kind":"remote","url":"https://a","transport":"sse"}'}]
    assert launch_agent._extract_json(bare)["kind"] == "remote"
    assert launch_agent._extract_json([{"content": "no json here"}]) is None
    assert launch_agent._extract_json([]) is None


def test_launch_agent_requires_configured_agent(monkeypatch):
    """未配置专用 agent 时必须拒绝，而不是随便找个 agent 顶上。"""
    import asyncio

    async def fake_config():
        return {"leaderboard_launch_agent_id": 0}

    monkeypatch.setattr(launch_agent, "get_source_config_async", fake_config)
    try:
        asyncio.run(launch_agent.resolve_agent_id())
    except launch_agent.LaunchAgentUnavailable as exc:
        assert "专用 agent" in str(exc)
    else:
        raise AssertionError("未配置 agent 时应拒绝")


# ── 发布：批量语义 + 仅浏览拦截 ───────────────────────────────────────────────


class _FakeConn:
    """最小 PG 桩：只支持 publish_items 用到的 fetchrow/execute。"""

    def __init__(self, rows: dict[int, dict]):
        self.rows = rows
        self.executed: list[tuple] = []

    async def fetchrow(self, sql, *args):
        return self.rows.get(args[0])

    async def execute(self, sql, *args):
        self.executed.append((sql, args))
        item_id = args[0]
        if item_id in self.rows:
            self.rows[item_id]["status"] = "published"
        return "UPDATE 1"

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _FakePool:
    def __init__(self, conn):
        self._conn = conn

    def acquire(self):
        return self._conn


def _publish(rows: dict[int, dict], ids: list[int]):
    import asyncio
    import marketplace_leaderboard_store as store
    from db import PostgresClient

    conn = _FakeConn(rows)
    original = PostgresClient.pool
    PostgresClient.pool = _FakePool(conn)
    try:
        result = asyncio.run(store.publish_items(ids, operator="tester"))
        # execute 入参 [id, operator, target_module]；返回前记录，供测试断言
        # 「随发布落库的形态」——row 桩是普通 dict，execute 里不会真改它。
        result["_execute_args"] = [args for _, args in conn.executed]
        return result
    finally:
        PostgresClient.pool = original


def test_publish_allows_browse_only_items():
    """发布=可见,与能不能装是两回事。仅浏览条目有发现价值,照样能上架。"""
    rows = {1: {"id": 1, "status": "draft", "installable": False, "target_module": "", "board": "research", "upstream_category": ""}}
    result = _publish(rows, [1])
    assert result["published"] == [1]
    assert result["failed"] == []


def test_publish_derives_module_from_board_when_missing():
    """空归类不再拦发布:board/上游 category 已隐含安装形态,就地推出并随发布落库。

    覆盖两类场景:board 直接给出形态(mcp 榜→mcp),以及上游 category 比 board 更细
    (skills 榜 + category 含 plugin → plugin)。
    """
    rows = {
        1: {"id": 1, "status": "draft", "installable": True,
            "target_module": "", "board": "mcp", "upstream_category": ""},
        2: {"id": 2, "status": "draft", "installable": True,
            "target_module": "", "board": "skills", "upstream_category": "editor plugin"},
    }
    result = _publish(rows, [1, 2])
    assert sorted(result["published"]) == [1, 2]
    assert result["failed"] == []
    assert result["_execute_args"][0][2] == "mcp"     # board 推出
    assert result["_execute_args"][1][2] == "plugin"  # category 推出，优先于 board


def test_publish_rejects_installable_but_unclassified():
    """声明可装且上游确实无类型线索(frameworks/research/awesome),才要人工收口。"""
    rows = {1: {"id": 1, "status": "draft", "installable": True,
                "target_module": "", "board": "frameworks", "upstream_category": "library"}}
    result = _publish(rows, [1])
    assert result["published"] == []
    assert "分类" in result["failed"][0]["error"]


def test_publish_batch_mixed_outcomes():
    """批量里的失败不影响其余条目,且已发布的算幂等 skipped。"""
    rows = {
        1: {"id": 1, "status": "draft", "installable": True, "target_module": "mcp"},
        2: {"id": 2, "status": "published", "installable": True, "target_module": "skill"},
        3: {"id": 3, "status": "draft", "installable": False, "target_module": ""},
        4: {"id": 4, "status": "draft", "installable": True, "target_module": "plugin"},
    }
    # 5 可装但无形态,且 board 是 frameworks(推不出形态)——被拦下要求人工。
    rows[5] = {"id": 5, "status": "draft", "installable": True,
               "target_module": "", "board": "frameworks", "upstream_category": ""}
    result = _publish(rows, [1, 2, 3, 4, 5, 999])
    # 3 是仅浏览条目,可发布;5 声明可装且上游无线索,被拦下
    assert sorted(result["published"]) == [1, 3, 4]
    assert result["skipped"] == [2]
    failed_ids = {f["id"] for f in result["failed"]}
    assert failed_ids == {5, 999}


def test_publish_missing_item_reported_not_raised():
    result = _publish({}, [42])
    assert result["published"] == []
    assert result["failed"][0]["id"] == 42


# ── 归类校验 ──────────────────────────────────────────────────────────────────


def test_update_curation_rejects_unknown_module():
    import asyncio
    import marketplace_leaderboard_store as store
    from db import PostgresClient

    original = PostgresClient.pool
    PostgresClient.pool = _FakePool(_FakeConn({}))
    try:
        asyncio.run(store.update_curation(1, {"target_module": "nonsense"}))
    except ValueError as exc:
        assert "target_module" in str(exc)
    else:
        raise AssertionError("非法 target_module 应被拒绝")
    finally:
        PostgresClient.pool = original


def test_target_modules_are_exactly_the_four():
    import marketplace_leaderboard_store as store

    assert store.TARGET_MODULES == frozenset({"mcp", "skill", "prompt", "plugin"})


# ── 多选分类：一条可以同时是 mcp + skill + plugin ──────────────────────────────


def test_derive_target_modules_multi_hint_and_board_fallback():
    """上游 category 命中几个形态词就采信几个（去重保序）；没命中回落 board 单值。"""
    import marketplace_leaderboard_store as store

    # category 里同时提到 mcp 和 skill → 两个都收
    assert store.derive_target_modules("skills", "mcp server and skill package") == ["mcp", "skill"]
    # 同词重复命中不重复收录
    assert store.derive_target_modules("mcp", "MCP tools extension") == ["mcp", "plugin"]
    assert store.derive_target_modules("mcp", "") == ["mcp"]
    assert store.derive_target_modules("skills", "") == ["skill"]
    # frameworks/research 推不出 → 空（仅浏览，等人工勾选）
    assert store.derive_target_modules("frameworks", "library") == []


def test_derive_target_module_wrapper_returns_first():
    import marketplace_leaderboard_store as store

    assert store.derive_target_module("skills", "mcp and skill") == "mcp"
    assert store.derive_target_module("frameworks", "") == ""


def test_update_curation_target_modules_multi_write():
    """多选分类落 target_modules 数组,主分类(target_module)同步成第一个。"""
    conn = _curation({"target_modules": ["skill", "mcp"], "installable": True})
    assert "target_modules = " in conn.sql
    assert "target_module = " in conn.sql
    blob = next((a for a in conn.args if isinstance(a, str) and a.startswith("[") and "skill" in a), None)
    assert blob is not None, "应有 target_modules 的 JSON 数组参数"
    import json as _json
    assert _json.loads(blob) == ["skill", "mcp"]
    # 主分类 = 数组第一个
    primary = conn.args[conn.args.index(blob) + 1]
    assert primary == "skill"


def test_update_curation_target_modules_rejects_unknown():
    try:
        _curation({"target_modules": ["mcp", "nonsense"]})
    except ValueError as exc:
        assert "nonsense" in str(exc)
    else:
        raise AssertionError("非法分类应被拒绝")


def test_update_curation_install_spec_replaces_whole():
    """install_spec 整体替换:skill/plugin/prompt 各自的安装配置写进同一 JSON 列。"""
    import json as _json
    conn = _curation({"install_spec": {"skill": {"path": "skills", "ref": "main"},
                                        "plugin": {"download_url": "https://x/y.tar.gz"}}})
    assert "install_spec = " in conn.sql
    blob = next((a for a in conn.args if isinstance(a, str) and a.startswith("{") and "download_url" in a), None)
    assert blob is not None
    assert _json.loads(blob)["skill"]["ref"] == "main"


def test_classify_multi_module_upstream_prefill():
    """同步预分类:category 同时命中 mcp+skill 时默认分类是两个,needs_launch_spec 只在含 mcp 时打。"""
    verdict = sync.classify("skills", {
        "full_name": "a/b",
        "description": "an mcp server that also ships skills",
        "category": "mcp skill",
    })
    assert verdict["target_modules"] == ["mcp", "skill"]
    assert verdict["target_module"] == "mcp"
    assert verdict["installable"] is True
    assert "needs_launch_spec" in verdict["labels"]
    # 纯 skill 无启动方式标签
    plain = sync.classify("skills", {"full_name": "a/c", "description": "skills"})
    assert plain["target_modules"] == ["skill"]
    assert "needs_launch_spec" not in plain["labels"]


def test_list_filter_targets_module_uses_array_contains():
    """分类过滤改用数组包含(target_modules @>):既是 mcp 又是 skill 的条目在两个 tab 都出现。"""
    import asyncio
    import marketplace_leaderboard_store as store
    from db import PostgresClient

    conn = _FakeConnFetch()

    class _Pool:
        def acquire(self):
            return conn

    original = PostgresClient.pool
    PostgresClient.pool = _Pool()
    try:
        asyncio.run(store.list_items(target_module="mcp"))
    finally:
        PostgresClient.pool = original
    assert "target_modules @>" in conn.last_sql


def test_pending_launch_spec_uses_array_contains():
    """待补清单按数组包含取:分类里带 mcp 的(哪怕主分类是 skill)都要补启动方式。"""
    import asyncio
    import marketplace_leaderboard_store as store
    from db import PostgresClient

    class _Conn(_FakeConnFetch):
        async def fetch(self, sql, *args):
            self.last_sql = sql
            return []

    conn = _Conn()

    class _Pool:
        def acquire(self):
            return conn

    original = PostgresClient.pool
    PostgresClient.pool = _Pool()
    try:
        asyncio.run(store.list_pending_launch_spec())
    finally:
        PostgresClient.pool = original
    assert 'target_modules @> \'["mcp"]\'::jsonb' in conn.last_sql


# ── 手改启动方式：只写人工字段,同步不覆盖 ──────────────────────────────────


class _CurationConn:
    """记下 update_curation 的 UPDATE SQL 与参数,供断言分支是否触发。"""

    def __init__(self):
        self.sql = ""
        self.args: tuple = ()

    async def fetchrow(self, sql, *args):
        self.sql = sql
        self.args = args
        # 返回一个 dict 让 row_to_dict 走通;测试只断言 SQL/参数,不看返回值内容。
        return {"id": args[-1] if args else 1, "status": "draft", "target_module": "mcp"}

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


def _curation(patch: dict):
    import asyncio
    import marketplace_leaderboard_store as store
    from db import PostgresClient

    conn = _CurationConn()
    original = PostgresClient.pool
    PostgresClient.pool = _FakePool(conn)
    try:
        asyncio.run(store.update_curation(1, patch))
    finally:
        PostgresClient.pool = original
    return conn


def test_update_curation_writes_launch_spec_and_marks_filled():
    """手改 launch_spec 要落到 launch_spec 列,并把状态标 filled(人工已核对),
    清掉旧 error——这是 agent 补全与人工核对共用同一列、但互不踩的口径。"""
    conn = _curation({"launch_spec": {"kind": "stdio", "command": "npx"}})
    assert "launch_spec = $" in conn.sql
    assert "launch_spec_status = $" in conn.sql
    assert "launch_spec_error = $" in conn.sql
    # args 顺序:spec(jsonb 字符串), "filled", ""(清 error), id
    assert "filled" in conn.args
    assert any("stdio" in str(a) for a in conn.args)


def test_update_curation_rejects_bad_launch_spec_kind():
    """非法 kind 不该被静默写成 none——那等于把脏数据默默改写行为,与 set_launch_spec 的
    normalize 口径一致:非法即拒绝。"""
    try:
        _curation({"launch_spec": {"kind": "magic"}})
    except ValueError as exc:
        assert "kind" in str(exc)
    else:
        raise AssertionError("非法 launch_spec.kind 应被拒绝")


def test_update_curation_rejects_non_dict_launch_spec():
    try:
        _curation({"launch_spec": "not-an-object"})
    except ValueError as exc:
        assert "launch_spec" in str(exc)
    else:
        raise AssertionError("launch_spec 非对象应被拒绝")


# ── 名次：默认跟随上游,手动固定后同步不再覆盖 ────────────────────────────────


def test_update_curation_rank_pins_display_rank():
    """手动名次写 display_rank + rank_overridden=true——这是同步 ON CONFLICT 保持
    手动值不变的开关（见 store.upsert_item 的 CASE WHEN 分支）。"""
    conn = _curation({"rank": 7})
    assert "display_rank = $" in conn.sql
    assert "rank_overridden = true" in conn.sql
    assert 7 in conn.args


def test_update_curation_empty_rank_reverts_to_upstream():
    """清空名次 = 撤销手动固定,display_rank 回落 upstream_rank,恢复跟随上游。"""
    conn = _curation({"rank": None})
    assert "display_rank = upstream_rank" in conn.sql
    assert "rank_overridden = false" in conn.sql


def test_update_curation_rejects_non_integer_rank():
    """12.5 / abc 不做静默截断——截断出来的名次不是管理员想要的。"""
    for bad in ("abc", 12.5, "12.5", 0, -3, 100000):
        try:
            _curation({"rank": bad})
        except ValueError:
            pass
        else:
            raise AssertionError(f"非法名次 {bad!r} 应被拒绝")


def test_upsert_sql_preserves_manual_rank_on_conflict():
    """同步的 ON CONFLICT 必须只在未手动固定名次时跟随上游——SQL 里应有
    rank_overridden 的 CASE WHEN 分支,否则手动名次会在下次同步被冲掉。"""
    import asyncio
    import marketplace_leaderboard_store as store
    from db import PostgresClient

    captured = {}

    class _Conn:
        async def fetchrow(self, sql, *args):
            captured["sql"] = sql
            captured["args"] = args
            return None

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

    original = PostgresClient.pool
    PostgresClient.pool = _FakePool(_Conn())
    try:
        asyncio.run(store.upsert_item({
            "board": "mcp", "repo_full_name": "a/b", "upstream_rank": 1,
        }))
    finally:
        PostgresClient.pool = original
    assert "CASE WHEN marketplace_leaderboard_items.rank_overridden" in captured["sql"]
    # 参数顺序尾部:upstream_rank, display_rank(初始=upstream_rank), upstream_updated_at
    assert captured["args"][-3] == 1
    assert captured["args"][-2] == 1


def test_list_orders_by_rank_before_stars():
    """列表排序口径:名次优先于热度,没名次的条目排在有名次之后按 stars。"""
    import asyncio
    import marketplace_leaderboard_store as store
    from db import PostgresClient

    conn = _FakeConnFetch()

    class _Pool:
        def acquire(self):
            return conn

    original = PostgresClient.pool
    PostgresClient.pool = _Pool()
    try:
        asyncio.run(store.list_items())
    finally:
        PostgresClient.pool = original
    assert "ORDER BY display_rank ASC NULLS LAST, stars DESC, id ASC" in conn.last_sql


# ── 上游展示字段覆盖:写 admin_overrides,不改原列 ──────────────────────────


def test_update_curation_overrides_go_to_admin_overrides_not_raw_columns():
    """改 description 等展示字段必须写进 admin_overrides(jsonb ||),而不是直接 UPDATE
    description 列——直接改原列会被下次同步的 ON CONFLICT 冲掉。"""
    conn = _curation({"description": "管理员改写的描述", "topics": ["a", "b"]})
    assert "admin_overrides = admin_overrides ||" in conn.sql
    # 绝不能出现直接改原列
    assert "description = $" not in conn.sql
    assert "topics = $" not in conn.sql
    # 覆盖值作为 JSONB 字符串传入(json.dumps 默认 ensure_ascii,所以查 key 而非中文内容)
    import json as _json
    override_blob = next((a for a in conn.args if isinstance(a, str) and a.startswith("{")), None)
    assert override_blob is not None, "应有 admin_overrides 的 JSON 字符串参数"
    assert "description" in _json.loads(override_blob)
    assert _json.loads(override_blob)["topics"] == ["a", "b"]


def test_update_curation_empty_override_clears_the_key():
    """传空字符串 = 撤销覆盖,回落上游原值——用 jsonb `-` 删键,不是写空串。"""
    conn = _curation({"description": ""})
    assert "admin_overrides = admin_overrides -" in conn.sql


def test_update_curation_rejects_non_list_topics():
    try:
        _curation({"topics": "not-a-list"})
    except ValueError as exc:
        assert "topics" in str(exc)
    else:
        raise AssertionError("topics 非数组应被拒绝")


def test_apply_overrides_shadows_upstream_values():
    """读取侧:admin_overrides 里的值盖在上游原值上,没覆盖的字段保持上游值。"""
    import marketplace_leaderboard_store as store

    row = {
        "description": "上游描述",
        "language": "Go",
        "topics": ["x"],
        "admin_overrides": {"description": "改过的", "topics": ["y", "z"]},
    }
    out = store.apply_overrides(dict(row))
    assert out["description"] == "改过的"   # 覆盖生效
    assert out["topics"] == ["y", "z"]        # 覆盖生效
    assert out["language"] == "Go"            # 没覆盖,保持上游


def test_overridable_fields_exclude_identity():
    """repo_full_name / repo_url 绝不可覆盖——它们是条目身份,改了等于换仓库、
    还会让下次同步认不出这一行而插重复。"""
    import marketplace_leaderboard_store as store

    assert "repo_full_name" not in store.OVERRIDABLE_FIELDS
    assert "repo_url" not in store.OVERRIDABLE_FIELDS
    assert "description" in store.OVERRIDABLE_FIELDS
    # 资源身份覆盖（编辑弹窗里的显示名/发布者）也在白名单里——它们没有原列,
    # 走 admin_overrides 是唯一存储。
    assert "display_name" in store.OVERRIDABLE_FIELDS
    assert "publisher" in store.OVERRIDABLE_FIELDS


def test_apply_overrides_injects_resource_identity_keys():
    """display_name / publisher 榜单行没有对应原列——覆盖存在时读取侧要凭空
    盖出这两个键（资源编辑弹窗据此预填「管理员改过的显示名」而非仓库名）。"""
    import marketplace_leaderboard_store as store

    row = {
        "repo_full_name": "owner/repo",
        "description": "上游描述",
        "admin_overrides": {"display_name": "改过的名字", "publisher": "改过的发布者"},
    }
    out = store.apply_overrides(dict(row))
    assert out["display_name"] == "改过的名字"
    assert out["publisher"] == "改过的发布者"
    # 没覆盖时这两个键不被注入——前端回落仓库名/owner 推导。
    plain = store.apply_overrides({"repo_full_name": "owner/repo", "admin_overrides": {}})
    assert "display_name" not in plain
    assert "publisher" not in plain


# ── 消费侧：草稿永不泄漏 ──────────────────────────────────────────────────────


class _FakeConnFetch:
    """记下 SQL，让测试断言「一定带 status='published'」。永远返回空行。"""

    def __init__(self):
        self.last_sql = ""

    async def fetch(self, sql, *args):
        self.last_sql = sql
        return []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


def test_consumer_query_always_filters_published():
    """消费侧 SQL 必须钉死 status='published'——这是草稿不漏给用户的最后一道闸。"""
    import asyncio
    import marketplace_leaderboard_store as store
    from db import PostgresClient

    conn = _FakeConnFetch()

    class _Pool:
        def acquire(self):
            return conn

    original = PostgresClient.pool
    PostgresClient.pool = _Pool()
    try:
        asyncio.run(store.list_published_for_consumer())
    finally:
        PostgresClient.pool = original
    assert "status = 'published'" in conn.last_sql


def test_consumer_projection_applies_overrides_but_strips_the_key():
    """消费侧行带 admin_overrides 只为盖出管理员改过的描述/显示名；盖完必须删掉
    该键——内部覆盖结构不泄漏给用户侧响应。"""
    import asyncio
    import marketplace_leaderboard_store as store
    from db import PostgresClient

    # asyncpg 回 JSONB 是 str——用 str 模拟才真实（row_to_dict 负责解析）。
    class _Row(dict):
        pass

    row = _Row(
        id=1,
        board="mcp",
        repo_full_name="owner/repo",
        repo_url="https://github.com/owner/repo",
        description="上游描述",
        stars=10,
        forks=1,
        language="Go",
        topics='["x"]',
        use_cases="[]",
        target_module="mcp",
        installable=True,
        labels="[]",
        launch_spec="{}",
        display_rank=1,
        upstream_updated_at=None,
        published_at=None,
        admin_overrides='{"description": "改过的描述", "display_name": "改过的名字"}',
    )

    class _Conn:
        async def fetch(self, sql, *args):
            return [row]

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

    class _Pool:
        def acquire(self):
            return _Conn()

    original = PostgresClient.pool
    PostgresClient.pool = _Pool()
    try:
        items = asyncio.run(store.list_published_for_consumer())
    finally:
        PostgresClient.pool = original
    assert len(items) == 1
    assert items[0]["description"] == "改过的描述"
    assert items[0]["display_name"] == "改过的名字"
    # 内部覆盖结构已剥掉，不进用户侧响应。
    assert "admin_overrides" not in items[0]

