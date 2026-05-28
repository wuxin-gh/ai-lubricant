# Plan: Channel and Module Documentation

Created: 2026-05-22
Updated: 2026-05-22
Status: done

## Goal

为每个 Provider 渠道补充独立 Markdown 说明文档，记录渠道职责、配置、调用链路、能力和当前问题；同时按系统结构中的主要目录和模块补充更细的 Markdown 文档，并把梳理过程中发现的问题写入对应文档。

## Context

相关路径：

- `providers/`
- `main.py`
- `admin.py`
- `rate_limiter.py`
- `config.py`
- `config_store.py`
- `db.py`
- `rd.py`
- `message_utils.py`
- `tool_utils.py`
- `model_metadata.py`
- `static/docs-viewer.html`
- `docs/`

## Tasks

- [x] done: 建立本轮文档计划。
- [x] done: 梳理每个渠道的源码、配置、能力和问题。
- [x] done: 编写 `docs/providers/` 下每个渠道文档。
- [x] done: 梳理系统结构对应模块的职责和问题。
- [x] done: 编写 `docs/modules/` 下模块细分文档。
- [x] done: 更新 `docs/README.md` 和网页查看器入口。
- [x] done: 验证文档可读、路由可访问。

## Decisions

- 2026-05-22: 渠道文档放入 `docs/providers/`，系统模块文档放入 `docs/modules/`。
- 2026-05-22: 每篇文档都包含“当前问题和改进点”，避免问题只集中在总 backlog 中。

## Verification

- 2026-05-22: `python -m py_compile main.py` 通过。
- 2026-05-22: 使用 `.venv\Scripts\python.exe` 和 FastAPI `TestClient` 验证 `/project-docs`、渠道文档 raw 路由、模块文档 raw 路由和本计划 raw 路由均返回 200。
- 2026-05-22: `Get-ChildItem docs -Recurse -Filter *.md` 确认已生成渠道和模块文档。
- 2026-05-22: `rg "当前问题和改进点" docs\providers docs\modules` 确认每个细分文档包含问题和改进点。

## Follow-ups

- 后续可继续补充每个渠道的配置 JSON Schema 和接口字段示例。
