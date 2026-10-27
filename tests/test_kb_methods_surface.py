"""kb 能力面注册 + 上传解析器纯逻辑测试（不连 DB）。

* 注册：``kb.doc.*`` / ``kb.chunk.*`` / ``kb.folder.*`` 全部进默认注册表，
  params_schema 是合法 JSON Schema 子集（required 都在 properties 里）。
* 解析器：md/docx/xlsx/csv 四条路径的字节→文本行为（docx/xlsx 缺依赖时跳过）。
"""
from __future__ import annotations

import io
import uuid

import pytest


# ── 注册 ────────────────────────────────────────────────────────
def test_kb_methods_registered():
    from testing_platform.surface import methods as sm

    names = {m.name for m in sm.list_methods()}
    expected = {
        "kb.create", "kb.list", "kb.get", "kb.search", "kb.doc.ingest",
        "kb.update_embedding_config",
        # 本轮补齐
        "kb.doc.create", "kb.doc.list", "kb.doc.get", "kb.doc.update", "kb.doc.delete",
        "kb.chunk.list", "kb.chunk.review",
        "kb.folder.list", "kb.folder.create", "kb.folder.update", "kb.folder.delete",
    }
    missing = expected - names
    assert not missing, f"未注册：{sorted(missing)}"


@pytest.mark.parametrize("name", [
    "kb.doc.create", "kb.doc.list", "kb.doc.get", "kb.doc.update", "kb.doc.delete",
    "kb.chunk.list", "kb.chunk.review",
    "kb.folder.list", "kb.folder.create", "kb.folder.update", "kb.folder.delete",
])
def test_kb_method_schema_consistent(name):
    """required 必须在 properties 内（validate_params 会拒未知参数，声明要自洽）。"""
    from testing_platform.surface.methods import get_method

    m = get_method(name)
    props = set((m.params_schema or {}).get("properties") or {})
    for req in (m.params_schema or {}).get("required") or []:
        assert req in props, f"{name}: required {req} 不在 properties"
    assert m.kind in ("read", "write", "execute")


def test_kb_doc_list_accepts_folder_filter():
    from testing_platform.surface.methods import get_method

    props = get_method("kb.doc.list").params_schema["properties"]
    assert "folder_id" in props and "kb_id" in props


def test_kb_chunk_review_shape():
    from testing_platform.surface.methods import get_method

    schema = get_method("kb.chunk.review").params_schema
    assert "chunk_ids" in schema["properties"]
    assert schema["required"] == ["action"]


# ── 校验器行为（不连 DB：只喂非法参数）──────────────────────────
@pytest.mark.asyncio
async def test_kb_doc_get_unknown_id_is_not_param_error():
    from testing_platform.surface.methods import MethodParamError, call_method

    with pytest.raises(MethodParamError):
        await call_method("kb.doc.get", {"nope": "x"})  # 未知参数


@pytest.mark.asyncio
async def test_kb_chunk_review_bad_action():
    from testing_platform.surface.methods import MethodError, call_method

    with pytest.raises(MethodError):
        await call_method("kb.chunk.review", {"action": "explode", "kb_id": str(uuid.uuid4())})


# ── 解析器（纯逻辑）────────────────────────────────────────────
def test_parse_md_txt_reads_text():
    from kb.upload import parse_md_txt

    text, title, content = parse_md_txt("# 标题\n\n正文一段".encode("utf-8"))
    assert "正文一段" in text and title is None and content is None


def test_parse_md_txt_falls_back_to_gbk():
    from kb.upload import parse_md_txt

    text, _, _ = parse_md_txt("中文内容".encode("gbk"))
    assert "中文内容" in text


def test_parse_tabular_csv_joins_rows():
    from kb.upload import parse_tabular

    data = '名称,说明\n登录,用户登录\n登出,"带,逗号"\n'.encode("utf-8")
    text, title, _ = parse_tabular(data, ".csv")
    assert "登录 | 用户登录" in text
    assert "带,逗号" in text
    assert title == "名称"


def test_parse_tabular_csv_bom_ok():
    from kb.upload import parse_tabular

    data = '﻿列A,列B\n1,2\n'.encode("utf-8")
    text, _, _ = parse_tabular(data, ".csv")
    assert "列A | 列B" in text and "1 | 2" in text


def test_parse_tabular_xlsx_roundtrip():
    openpyxl = pytest.importorskip("openpyxl")
    from kb.upload import parse_tabular

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(["产品手册", "版本"])
    ws.append(["安装", "v1.2"])
    buf = io.BytesIO()
    wb.save(buf)
    text, title, _ = parse_tabular(buf.getvalue(), ".xlsx")
    assert title == "产品手册"
    assert "安装 | v1.2" in text


def test_parse_docx_reuses_requirement_import():
    """.docx 解析复用 docx_to_tiptap：段落/标题 → 纯文本 + Tiptap content + 标题。"""
    Document = pytest.importorskip("docx").Document

    doc = Document()
    doc.add_heading("安装手册", level=1)
    doc.add_paragraph("第一步：解压安装包。")
    buf = io.BytesIO()
    doc.save(buf)

    from kb.upload import parse_docx

    text, title, content = parse_docx(buf.getvalue())
    assert title == "安装手册"
    assert "第一步：解压安装包。" in text
    assert content["type"] == "doc" and len(content["content"]) >= 2


def test_upload_ext_whitelist_and_guards():
    from kb.upload import ALLOWED_EXTS, MAX_UPLOAD_BYTES

    assert ALLOWED_EXTS == (".md", ".txt", ".docx", ".xlsx", ".csv")
    assert MAX_UPLOAD_BYTES == 20 * 1024 * 1024


def test_upload_route_mounted():
    """surface.router 已 include kb 上传子路由（不重启不生效，但注册关系可静态验证）。"""
    from testing_platform.surface.api import router

    paths = {(r.path, tuple(sorted(m for m in (r.methods or [])))) for r in router.routes}
    assert ("/api/v1/testing/kb/upload", ("POST",)) in paths, sorted(str(p) for p in paths)


def test_catalog_types_include_kb():
    from testing_platform.assets.models import CATALOG_TYPES

    assert "kb" in CATALOG_TYPES
