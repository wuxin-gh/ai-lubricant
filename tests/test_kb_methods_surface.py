"""kb 能力面注册 + 上传解析器纯逻辑测试（不连 DB）。

* 注册：``kb.doc.*`` / ``kb.module.*`` / ``kb.chunk.list`` / ``kb.search`` / ``kb.stats`` /
  ``kb.update_embedding_config`` / ``kb.update_ai_config`` 等全部进默认注册表，
  params_schema 是合法 JSON Schema 子集（required 都在 properties 里）。
* 解析器：md/docx/xlsx/csv 四条路径的字节→文本行为（docx/xlsx 缺依赖时跳过）。

定案（2026-10-31）：wiki 绑项目，无容器（kb.create/list/get）、chunk 审核闸门
（kb.chunk.review）已退役。2026-11：业务模块树（kb.module.* + kb.doc.move_to_module，
mc_wiki_module；域→功能模块→子模块）——不是文件系统目录，也不是旧容器目录。
"""
from __future__ import annotations

import io

import pytest


# ── 注册 ────────────────────────────────────────────────────────
def test_kb_methods_registered():
    from testing_platform.surface import methods as sm

    names = {m.name for m in sm.list_methods()}
    expected = {
        "kb.search", "kb.doc.ingest", "kb.stats",
        "kb.update_embedding_config", "kb.update_ai_config",
        # 页面 CRUD + 发布 + AI 属性
        "kb.doc.create", "kb.doc.list", "kb.doc.get", "kb.doc.update", "kb.doc.delete",
        "kb.doc.enrich", "kb.doc.save_ai_fields",
        "kb.doc.publish", "kb.doc.generating_status", "kb.doc.unpublish",
        "kb.doc.version.list", "kb.doc.restore",
        # 业务模块树（2026-11：域→功能模块→子模块；mc_wiki_module）
        "kb.module.create", "kb.module.list", "kb.module.update", "kb.module.delete",
        "kb.doc.move_to_module",
        "kb.chunk.list",
        "kb.trace.record", "kb.review.list", "kb.review.resolve",
    }
    missing = expected - names
    assert not missing, f"未注册：{sorted(missing)}"


def test_kb_retired_methods_absent():
    """容器 / 文件夹（旧语义） / chunk 审核闸门已退役——不应再注册。

    kb.folder.* 于 2026-11 改造为业务模块树 kb.module.*（域→功能模块→子模块），
    kb.doc.move 改名 kb.doc.move_to_module——旧名一律视为退役。"""
    from testing_platform.surface import methods as sm

    names = {m.name for m in sm.list_methods()}
    retired = {
        "kb.create", "kb.list", "kb.get",
        "kb.chunk.review",
        "kb.folder.create", "kb.folder.list", "kb.folder.update", "kb.folder.delete",
        "kb.doc.move",
    }
    leftover = retired & names
    assert not leftover, f"已退役方法仍注册：{sorted(leftover)}"


@pytest.mark.parametrize("name", [
    "kb.search", "kb.doc.ingest", "kb.stats",
    "kb.update_embedding_config", "kb.update_ai_config",
    "kb.doc.create", "kb.doc.list", "kb.doc.get", "kb.doc.update", "kb.doc.delete",
    "kb.doc.enrich", "kb.doc.save_ai_fields",
    "kb.doc.publish", "kb.doc.unpublish", "kb.doc.restore", "kb.doc.generating_status",
    "kb.doc.version.list", "kb.chunk.list",
    "kb.module.create", "kb.module.list", "kb.module.update", "kb.module.delete",
    "kb.doc.move_to_module",
    "kb.trace.record", "kb.review.list", "kb.review.resolve",
])
def test_kb_method_schema_consistent(name):
    """required 必须在 properties 内（validate_params 会拒未知参数，声明要自洽）。"""
    from testing_platform.surface.methods import get_method

    m = get_method(name)
    props = set((m.params_schema or {}).get("properties") or {})
    for req in (m.params_schema or {}).get("required") or []:
        assert req in props, f"{name}: required {req} 不在 properties"
    assert m.kind in ("read", "write", "execute")


def test_kb_search_requires_project_id():
    """检索入参是 project_id（不再是 kb_id）。"""
    from testing_platform.surface.methods import get_method

    props = get_method("kb.search").params_schema["properties"]
    assert "project_id" in props
    assert "kb_id" not in props


def test_kb_doc_create_requires_project_id():
    from testing_platform.surface.methods import get_method

    schema = get_method("kb.doc.create").params_schema
    assert "project_id" in schema["properties"]
    assert "project_id" in schema["required"]


# ── 解析器（纯逻辑，不连 DB）─────────────────────────────────────
def test_parse_md_txt():
    from kb.upload import parse_md_txt

    text, title, content = parse_md_txt("# 标题\n正文".encode("utf-8"))
    assert "正文" in text
    assert title is None
    assert content is None


def test_parse_csv():
    from kb.upload import parse_tabular

    text, title, content = parse_tabular(b"a,b,c\n1,2,3", ".csv")
    assert "a | b | c" in text
    assert "1 | 2 | 3" in text
    assert content is None


def test_parse_md_gbk_fallback():
    from kb.upload import parse_md_txt

    # GBK 编码的中文文本应能被读出（utf-8 失败后退 gbk）。
    raw = "中文内容".encode("gbk")
    text, _, _ = parse_md_txt(raw)
    assert "中文内容" in text
