"""知识库文档上传摄入（multipart）：``.md`` / ``.txt`` / ``.docx`` / ``.xlsx`` / ``.csv``。

照 :mod:`testing_platform.surface.requirement_import` 的模式——能力面本身是**纯
JSON**，收文件需要单独的 ``APIRouter`` + ``UploadFile``。本路由带相对前缀 ``/kb``，
由 :mod:`surface.api` include，最终落在 ``POST /api/v1/testing/kb/upload``
（main.py 无需改动，它已 include 父 router）。

解析策略（复用优先，零新增依赖）：

* ``.md`` / ``.txt`` —— 直读 UTF-8 文本（md 不再二次渲染，分块器按段落切）。
* ``.docx`` —— **复用** ``requirement_import.docx_to_tiptap``（python-docx，已在
  requirements.txt），取它的 ``(Tiptap 文档, 纯文本, 标题)``——content 落
  ``mc_kb_doc.content``，text 进分块。
* ``.xlsx`` / ``.csv`` —— xlsx 走 openpyxl（缺失则 422 明确报依赖）、csv 走标准库
  ``csv``；逐行拼成 ``"A | B | C"`` 文本，首行当表头（不作标题以免误判文档名）。

**守卫**：后缀白名单 + 20 MiB 上限 + 空文件/解析失败 → 422（与能力面错误口径一致）。
鉴权照 ``source_sync``：``_resolve_caller``（cookie / 管理员 Bearer），皆无 → 401。

落库不在此重写：解析出 ``(title, text, content)`` 后统一交给
:func:`kb.service.create_doc`（建 doc 行 + 分块入库 + embedding 失败不回滚文档行、
``ingest_error`` 透传），与能力面 ``kb.doc.create`` 同一行为。
"""
from __future__ import annotations

import io
import logging
from typing import Any, Optional

from fastapi import APIRouter, File, Form, Header, HTTPException, UploadFile

logger = logging.getLogger(__name__)

#: 子路由：相对前缀 ``/kb``，由 :mod:`surface.api` include → ``/api/v1/testing/kb/*``。
router = APIRouter(prefix="/kb", tags=["kb-upload"])

#: 单文件大小上限（20 MiB）——同 requirement_import 口径。
MAX_UPLOAD_BYTES = 20 * 1024 * 1024

#: 上传摄入支持的后缀白名单。
ALLOWED_EXTS = (".md", ".txt", ".docx", ".xlsx", ".csv")


def _bad_request(code: str, message: str) -> HTTPException:
    return HTTPException(status_code=422, detail={"code": code, "message": message})


async def _read_upload(file: UploadFile, exts: tuple[str, ...]) -> bytes:
    name = (file.filename or "").lower()
    if not name.endswith(exts):
        raise HTTPException(
            status_code=415,
            detail={"code": "unsupported_file", "message": f"仅支持 {'/'.join(exts)}：{file.filename!r}"},
        )
    data = await file.read()
    if not data:
        raise _bad_request("empty_file", "文件为空")
    if len(data) > MAX_UPLOAD_BYTES:
        raise HTTPException(
            status_code=413,
            detail={"code": "file_too_large", "message": f"文件超过 {MAX_UPLOAD_BYTES // (1024 * 1024)} MiB 上限"},
        )
    return data


def _ext_of(filename: str | None) -> str:
    low = (filename or "").lower()
    for ext in ALLOWED_EXTS:
        if low.endswith(ext):
            return ext
    return ""


def _title_from_filename(filename: str | None) -> Optional[str]:
    base = (filename or "").strip()
    if not base:
        return None
    for ext in ALLOWED_EXTS:
        if base.lower().endswith(ext):
            base = base[: -len(ext)]
            break
    return base.strip() or None


# ── 解析器：bytes → (text, title?, content?) ─────────────────────

def parse_md_txt(data: bytes) -> tuple[str, Optional[str], Optional[dict]]:
    """``.md``/``.txt`` → 直读文本。标题不猜（由调用方用文件名兜底），content 留空。"""
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        # 常见 GBK 导出的中文文档：退一层按 gbk 读，再不行用 replace 保内容。
        try:
            text = data.decode("gbk")
        except UnicodeDecodeError:
            text = data.decode("utf-8", errors="replace")
    return text.strip(), None, None


def parse_docx(data: bytes) -> tuple[str, Optional[str], Optional[dict]]:
    """``.docx`` → 复用 :func:`requirement_import.docx_to_tiptap`（Tiptap + 纯文本 + 标题）。"""
    from testing_platform.surface.requirement_import import docx_to_tiptap

    content, text, title = docx_to_tiptap(data)
    return text, title, content


def parse_tabular(data: bytes, ext: str) -> tuple[str, Optional[str], Optional[dict]]:
    """``.xlsx``/``.csv`` → 逐行文本（``A | B | C``）。

    csv 走标准库（自动处理引号内逗号/换行）；xlsx 走 openpyxl read_only（缺依赖 → 422）。
    表头行也进正文（不丢列名语义），首格作为标题候选。
    """
    rows: list[list[str]] = []
    if ext == ".csv":
        import csv

        try:
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError:
            try:
                text = data.decode("gbk")
            except UnicodeDecodeError:
                text = data.decode("utf-8", errors="replace")
        try:
            for row in csv.reader(io.StringIO(text)):
                rows.append([str(c).strip() for c in row])
        except Exception as exc:  # noqa: BLE001 —— 非法 csv（字段过大等）
            raise _bad_request("csv_parse_failed", f"csv 解析失败：{exc}") from exc
    else:
        try:
            import openpyxl
        except ImportError as exc:  # pragma: no cover —— 依赖缺失时才走到
            raise _bad_request("xlsx_parser_missing", f"openpyxl 未安装：{exc}") from exc
        try:
            wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
        except Exception as exc:  # noqa: BLE001 —— 损坏 / 非法 xlsx
            raise _bad_request("xlsx_parse_failed", f"xlsx 解析失败：{exc}") from exc
        try:
            for ws in wb.worksheets:
                for row in ws.iter_rows(values_only=True):
                    rows.append(["" if c is None else str(c).strip() for c in row])
        finally:
            try:
                wb.close()
            except Exception:  # noqa: BLE001
                pass

    lines = [" | ".join(c for c in row if c) for row in rows]
    lines = [ln for ln in lines if ln.strip()]
    text = "\n".join(lines)
    title: Optional[str] = None
    if rows:
        first = next((c for c in rows[0] if c), None)
        if first and len(first) < 120:
            title = first
    return text, title, None


_PARSERS = {
    ".md": parse_md_txt,
    ".txt": parse_md_txt,
    ".docx": parse_docx,
    ".xlsx": lambda d: parse_tabular(d, ".xlsx"),
    ".csv": lambda d: parse_tabular(d, ".csv"),
}


# ── 路由 ────────────────────────────────────────────────────────

@router.post("/upload")
async def upload_kb_doc(
    project_id: str = Form(..., description="项目 UUID"),
    file: UploadFile = File(...),
    title: Optional[str] = Form(None, description="页面标题（缺省用文件名/解析出的标题）"),
    status: str = Form("draft", description="页面状态 draft|checking（可选，默认 draft）；published/generating/archived 不接受——发布必须走 kb.doc.publish 的完整性闸门"),
    authorization: Optional[str] = Header(None),
) -> dict[str, Any]:
    """上传一个文档 → 解析 → 写 ``mc_wiki_doc`` + 分块入 ``mc_wiki_chunk``。

    返回 ``{doc_id, title, chunks, ingest_error?}``。embedding 未配置等摄入失败
    **不回滚页面行**（人读面先落住），``ingest_error`` 带原因，配好后 ``kb.doc.update``
    同文本重摄入即可。
    """
    from testing_platform.surface.chat import _resolve_caller

    await _resolve_caller(authorization)

    ext = _ext_of(file.filename)
    if ext not in _PARSERS:
        raise HTTPException(
            status_code=415,
            detail={"code": "unsupported_file",
                    "message": f"仅支持 {'/'.join(ALLOWED_EXTS)}：{file.filename!r}"},
        )
    data = await _read_upload(file, (ext,))

    try:
        text, parsed_title, content = _PARSERS[ext](data)
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001 —— 解析器内部未归一的异常统一 422
        logger.exception("[kb-upload] parse failed for %s", file.filename)
        raise _bad_request("parse_failed", f"{ext} 解析失败：{exc}") from exc

    if not (text or "").strip():
        raise _bad_request("empty_content", "解析后无文本内容")

    from kb import service

    try:
        # summary 必填（检索索引核心字段）：从正文确定性派生首段，不调 AI。
        from kb.service import _first_paragraph_backfill as _fp
        doc = await service.create_doc(
            project_id,
            title=(title or parsed_title or _title_from_filename(file.filename)),
            summary=_fp(text) or text[:120] or (title or ''),
            text=text,
            content=content,
            status=status,
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail={"code": "project_not_found", "message": str(exc)}) from None
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001 —— 与能力面 422 口径一致
        raise _bad_request("create_failed", str(exc)) from exc

    return {
        "doc_id": doc["id"],
        "title": doc.get("title"),
        "chunks": doc.get("chunks", 0),
        "ingest_error": doc.get("ingest_error"),
    }


__all__ = ["router", "ALLOWED_EXTS", "MAX_UPLOAD_BYTES", "parse_md_txt", "parse_docx", "parse_tabular"]
