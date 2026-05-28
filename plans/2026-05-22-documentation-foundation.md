# Plan: Documentation Foundation

Created: 2026-05-22
Updated: 2026-05-22
Status: done

## Goal

建立一套长期可用的项目文档基础，系统描述现有架构、模块职责、渠道结构、支持协议、定时任务、后续完善项和 Codex 工作规范，并让 Markdown 文档能在浏览器中查看。

## Context

相关路径：

- `docs/architecture.md`
- `docs/improvements.md`
- `docs/codex-prompt.md`
- `plans/`
- `static/docs-viewer.html`
- `main.py`

约束：

- 文档源文件保持 Markdown。
- 网页直接渲染 Markdown 内容。
- 不使用 `/docs` 作为自定义文档页路径，避免和 FastAPI 默认 OpenAPI 文档冲突。

## Tasks

- [x] done: 扫描仓库结构并识别主运行模块。
- [x] done: 梳理公共路由、管理端路由、Provider 契约、存储、路由和定时任务。
- [x] done: 创建 `docs/` 作为稳定文档入口。
- [x] done: 创建 `plans/` 并定义有状态计划规范。
- [x] done: 创建仓库级 Codex 工作提示词。
- [x] done: 编写系统架构文档。
- [x] done: 编写完善建议。
- [x] done: 增加浏览器 Markdown 查看器和 FastAPI 路由。
- [x] done: 验证文档文件和路由。
- [x] done: 将文档与查看器文案改为中文。

## Decisions

- 2026-05-22: 使用 `/project-docs` 作为自定义文档页，避免与 FastAPI 生成的 `/docs` 冲突。
- 2026-05-22: 系统架构和完善建议保持为两个 Markdown 文件，但在同一个网页中用不同标签页展示。

## Verification

- 2026-05-22: `python -m py_compile main.py` 通过。
- 2026-05-22: 使用 `.venv\Scripts\python.exe` 和 FastAPI `TestClient` 验证 `/project-docs`、`/project-docs/raw/architecture.md`、`/project-docs/raw/plans/README.md` 均返回 200。

## Follow-ups

- 补充每个 Provider 的配置 Schema 文档。
- 为路由选择和重试行为增加测试。
