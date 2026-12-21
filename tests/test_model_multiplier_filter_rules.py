"""倍率过滤规则（kind="multiplier"）：按积分倍率做数值比较，命中即保留。

契约要点：
1. 条目形态 {kind:"multiplier", op, value}；op ∈ {>, >=, <, <=, ==}，value 有限数字。
2. 命中即保留，不参与改名。倍率与改名/只搜索一样是普通过滤条目——
   准入走同一套 model_matches_filter_rules（单元之间或，模版内部且）。
3. 倍率值 None（上游没声明、库里没手填）不命中任何倍率条目——严格过滤，不臆造 1.0。
4. 列表里多条倍率规则之间是**或**（任一比较满足即保留）；要「>=0.1 且 <=0.5 表达
   区间」就把那些条目配进一个模版（模版内部是且）。
5. 坏 op/value 在 normalize 静默丢弃（运行时容错），保存侧 compile 显式报错。
6. 改名链与只搜索链都跳过倍率条目，不参与名称匹配。
"""
import pytest

from channel import (
    Channel,
    apply_model_id_rewrite_rules,
    compile_model_id_rewrite_rules,
    model_matches_filter_rules,
    normalize_model_id_rewrite_rules,
    set_model_rule_template_cache,
)


def _mult(op: str, value: float, **kw) -> dict:
    return {"kind": "multiplier", "op": op, "value": value, **kw}


def _rule(pattern: str, replacement: str = "", **kw) -> dict:
    return {"pattern": pattern, "replacement": replacement, **kw}


def _ref(template_id: str, **kw) -> dict:
    return {"kind": "template", "template_id": template_id, **kw}


@pytest.fixture(autouse=True)
def _clear_template_cache():
    set_model_rule_template_cache([])
    yield
    set_model_rule_template_cache([])


# ── normalize ─────────────────────────────────────────────────────────────
def test_normalize_keeps_valid_multiplier_entry():
    entries = normalize_model_id_rewrite_rules([_mult(">=", 1.5, name="贵的不留")])
    assert entries == [{"kind": "multiplier", "name": "贵的不留", "enabled": True, "op": ">=", "value": 1.5}]


@pytest.mark.parametrize("entry", [
    {"kind": "multiplier", "op": "!=", "value": 1.0},      # op 不支持
    {"kind": "multiplier", "op": ">=", "value": "1.5"},    # value 字符串（保存侧校验拦，运行时丢）
    {"kind": "multiplier", "op": ">=", "value": True},     # bool 不是数字
    {"kind": "multiplier", "op": ">=", "value": None},     # 缺 value
    {"kind": "multiplier", "value": 1.0},                  # 缺 op
    {"kind": "multiplier"},                                 # 全缺
])
def test_normalize_drops_bad_multiplier_entries(entry):
    assert normalize_model_id_rewrite_rules([entry]) == []


def test_normalize_multiplier_disabled():
    entries = normalize_model_id_rewrite_rules([_mult("<", 2.0, enabled=False)])
    assert entries == [{"kind": "multiplier", "name": "", "enabled": False, "op": "<", "value": 2.0}]


# ── 命中判定 ──────────────────────────────────────────────────────────────
@pytest.mark.parametrize("op,value,mult,expected", [
    (">=", 1.5, 1.5, True),
    (">=", 1.5, 1.4, False),
    (">", 1.5, 1.6, True),
    (">", 1.5, 1.5, False),
    ("<=", 0.5, 0.5, True),
    ("<=", 0.5, 0.6, False),
    ("<", 0.5, 0.4, True),
    ("<", 0.5, 0.5, False),
    ("==", 0.7, 0.7, True),
    ("==", 0.7, 0.71, False),
])
def test_multiplier_hit_by_op(op, value, mult, expected):
    assert model_matches_filter_rules("m", mult, [_mult(op, value)]) is expected


def test_multiplier_none_never_hits():
    """上游没声明、库里没手填 = None：不命中任何倍率规则（不臆造 1.0）。

    有倍率条目时 None 不保留；但没有倍率条目（只有名称规则）时 None 不影响名称判定。
    """
    assert model_matches_filter_rules("m", None, [_mult(">=", 0)]) is False
    assert model_matches_filter_rules("m", None, [_mult("<=", 999)]) is False
    # 只配名称规则：倍率 None 不挡名称命中
    assert model_matches_filter_rules("glm-5.2", None, [_rule("glm", "", search_only=True)]) is True


def test_multiplier_multiple_rules_or():
    """列表里多条倍率规则之间是或：任一比较满足即保留。"""
    rules = [_mult(">=", 2.0), _mult("<=", 0.5)]
    assert model_matches_filter_rules("m", 0.3, rules) is True   # 第二条满足
    assert model_matches_filter_rules("m", 3.0, rules) is True   # 第一条满足
    assert model_matches_filter_rules("m", 1.0, rules) is False  # 都不满足


def test_multiplier_interval_requires_template():
    """「>=0.1 且 <=0.5 表达区间」的联合语义用模版表达：模版内部是且。"""
    set_model_rule_template_cache([{
        "id": "cheap", "name": "低价区间",
        "rules": [_mult(">=", 0.1), _mult("<=", 0.5)],
    }])
    rules = [_ref("cheap")]
    assert model_matches_filter_rules("m", 0.3, rules) is True   # 两条都满足 → 模版命中
    assert model_matches_filter_rules("m", 0.05, rules) is False # 第一条不满足
    assert model_matches_filter_rules("m", 2.0, rules) is False  # 第二条不满足


def test_multiplier_disabled_rule_ignored():
    """停用的倍率条目不产出求值单元：没有别的条目时等于没配规则。"""
    assert model_matches_filter_rules("m", 5.0, [_mult("<", 1.0, enabled=False)]) is False


def test_multiplier_no_rules_no_hit():
    assert model_matches_filter_rules("m", 1.0, []) is False


def test_multiplier_rules_do_not_rename_or_search():
    """倍率条目不参与改名与只搜索链——名称匹配完全无视它。"""
    rules = [_mult(">=", 1.0)]
    assert apply_model_id_rewrite_rules("owner/glm-5.2", rules) == "glm-5.2"


def test_mixed_rules_rename_still_works():
    """倍率规则与改名规则混排：改名照常、倍率不干扰改名链。"""
    rules = [
        {"pattern": r"-latest$", "replacement": ""},
        _mult("<=", 1.0),
    ]
    assert apply_model_id_rewrite_rules("glm-5.2-latest", rules) == "glm-5.2"


def test_multiplier_or_with_name_rules():
    """倍率条目与名称条目混排：任一命中即保留（或）。"""
    rules = [
        _rule("glm", "", search_only=True),
        _mult(">=", 2.0),
    ]
    assert model_matches_filter_rules("z-ai/glm-5.2", 1.0, rules) is True   # 名称命中
    assert model_matches_filter_rules("gpt-4o", 3.0, rules) is True         # 倍率命中
    assert model_matches_filter_rules("gpt-4o", 1.0, rules) is False        # 都不命中


def test_template_mixing_name_and_multiplier_is_and():
    """模版内名称规则与倍率规则混排：组内全部命中模版才算命中（且）。"""
    set_model_rule_template_cache([{
        "id": "acme-cheap", "name": "acme 且低价",
        "rules": [_rule("^acme/", "", search_only=True), _mult("<=", 0.5)],
    }])
    rules = [_ref("acme-cheap")]
    assert model_matches_filter_rules("acme/glm-5.2", 0.3, rules) is True   # 名称命中 + 倍率满足
    assert model_matches_filter_rules("acme/glm-5.2", 2.0, rules) is False  # 名称命中但倍率不满足
    assert model_matches_filter_rules("z-ai/glm-5.2", 0.3, rules) is False  # 倍率满足但名称不命中
    assert model_matches_filter_rules("z-ai/glm-5.2", 2.0, rules) is False  # 都不命中


# ── 保存侧校验 ────────────────────────────────────────────────────────────
def test_compile_rejects_bad_op():
    entries, errors = compile_model_id_rewrite_rules([_mult("!=", 1.0, name="坏规则")])
    assert any("倍率比较符不合法" in e for e in errors)


def test_compile_rejects_non_numeric_value():
    entries, errors = compile_model_id_rewrite_rules([{"kind": "multiplier", "op": ">=", "value": "abc", "name": "坏规则"}])
    assert any("倍率阈值必须是数字" in e for e in errors)


def test_compile_accepts_valid_multiplier():
    entries, errors = compile_model_id_rewrite_rules([_mult(">=", 0.5, name="便宜的留")])
    assert errors == []
    assert entries[0]["kind"] == "multiplier"


# ── Channel 层 ────────────────────────────────────────────────────────────
def test_channel_has_rules_counts_multiplier():
    ch = Channel("demo", {"model_id_rewrite_rules": [_mult(">=", 1.0)]})
    assert ch.has_model_id_rewrite_rules() is True  # 倍率规则也算「配了规则」


def test_channel_disabled_multiplier_not_counted():
    ch = Channel("demo", {"model_id_rewrite_rules": [_mult(">=", 1.0, enabled=False)]})
    assert ch.has_model_id_rewrite_rules() is False


def test_channel_matches_filter_rules_multiplier():
    ch = Channel("demo", {"model_id_rewrite_rules": [_mult("<=", 0.5)]})
    assert ch.matches_filter_rules("m", 0.3) is True
    assert ch.matches_filter_rules("m", 0.8) is False
    assert ch.matches_filter_rules("m", None) is False


# ── 同步准入：_is_regex_hit ───────────────────────────────────────────────
def _make_pool(rules):
    class _Pool:
        channel = Channel("prov", {"provider_name": "prov", "model_id_rewrite_rules": rules})
    return _Pool()


def test_is_regex_hit_multiplier_only(monkeypatch):
    """只配倍率规则：倍率满足即保留；没倍率值不命中；不满足的不保留。"""
    from rate_limiter import ModelClientPool

    monkeypatch.setattr(
        ModelClientPool, "get_provider_pool", classmethod(lambda cls, name: _make_pool([_mult("<=", 0.5)]))
    )
    assert ModelClientPool._is_regex_hit("prov", "cheap", 0.3) is True
    assert ModelClientPool._is_regex_hit("prov", "expensive", 2.0) is False
    # 上游没声明倍率 → 不命中（严格过滤）
    assert ModelClientPool._is_regex_hit("prov", "unknown", None) is False


def test_is_regex_hit_name_only(monkeypatch):
    """只配名称规则：判定完全看名称（与倍率无关）。"""
    from rate_limiter import ModelClientPool

    monkeypatch.setattr(
        ModelClientPool,
        "get_provider_pool",
        classmethod(lambda cls, name: _make_pool([{"pattern": "^glm", "replacement": "X", "search_only": True}])),
    )
    assert ModelClientPool._is_regex_hit("prov", "glm-5.2", None) is True
    assert ModelClientPool._is_regex_hit("prov", "gpt-4o", 0.1) is False


def test_is_regex_hit_rename_dimension_counts(monkeypatch):
    """普通改名规则改了名字也算命中。"""
    from rate_limiter import ModelClientPool

    monkeypatch.setattr(
        ModelClientPool,
        "get_provider_pool",
        classmethod(lambda cls, name: _make_pool([{"pattern": "-latest$", "replacement": ""}])),
    )
    assert ModelClientPool._is_regex_hit("prov", "glm-5.2-latest", None) is True
    assert ModelClientPool._is_regex_hit("prov", "glm-5.2", None) is False
