---
name: ui-design-authoring
description: Author UI design artifacts for an approved requirement — Figma frames with layout, states, and tokens created programmatically by the agent, plus a design page on the wiki carrying the AC traceability and Figma links. Use after the human confirms the requirement (or in parallel with technical design).
---

# UI Design Authoring

## Purpose

Turn approved acceptance criteria into implementable UI design: screens,
states, and tokens in Figma; a design page on the wiki so frontend developers
and reviewers can work from one reference.

## Platform

- **Figma 由智能体直接创建**：通过 `figma-mcp-express`（MIT，免费，无官方
  配额）写画布。链路 = MCP(stdio) → 本地 server → Figma Desktop 里运行的
  express 插件；**目标文件必须在 Figma Desktop 中打开且插件运行中**。
- **The project wiki** holds the design page: per-screen sections, state
  matrices, token tables, and stable links to the Figma frames. The wiki page
  is the contract; Figma is the canvas.
- Write the page with `kb.doc.create` / `kb.doc.update`; the human publishes
  it at the gate.

## 工具速查（figma-mcp-express）

读：
- `get_document` / `get_metadata` / `get_node` —— 文件结构、节点、层级
- `get_design_context` —— 帧的结构化上下文（实现用）
- `get_screenshot` / `save_screenshots` —— 渲染校验
- `get_styles` / `get_variable_defs` / `export_tokens` —— 设计 token 清点
- `search_nodes` / `scan_text_nodes` / `scan_nodes_by_types` —— 定点检索

写：
- `create_frame` / `create_text` / `create_instance` / `create_component` /
  `import_svg` / `create_section` / `create_table` —— 建结构
- `set_auto_layout` / `set_padding` / `set_item_spacing` /
  `set_layout_sizing` / `resize_nodes` —— 布局
- `create_variable_collection` / `create_variable` / `create_variable_alias` /
  `bind_variable_to_node` / `import_variable_by_key` —— token 绑定
- `create_text_style` / `create_paint_style` / `create_effect_style` /
  `apply_style_to_node` —— 样式
- `swap_component` / `set_instance_properties` / `import_component_by_key`
  —— 组件复用
- `batch` —— 批量操作（上限 200 ops / 2MB，超限拆批）
- `find_replace_text` / `set_text` / `rename_node` —— 文本与命名

## Process

1. **读需求**：取需求页的 G-、FR-、AC-，标出每个 AC 点名的状态（empty /
   loading / error / no-permission / success）。
2. **清点设计系统**：`get_variable_defs` + `export_tokens` + `get_styles` +
   `get_local_components`（有团队库再 `list_library_variable_collections`）。
   能复用就复用；新 token/组件是待人工确认的决策，不偷偷引入。
3. **建文件/定位文件**：在 Figma Desktop 打开目标文件与 express 插件；多条
   文件各占一个 channel。
4. **逐屏生成**：每屏一个 auto-layout 包裹帧，**每个 AC 点名的状态单独成
   帧**；颜色/间距/圆角走变量绑定（`bind_variable_to_node`），图标走
   `import_svg`（禁止用基础形状拼图标）；可变元素用组件实例。
   每帧标注它服务的 AC 编号。
5. **回读自检**：`get_screenshot` 看整体 → 只修缺陷点，不重画；检查裁切
   文本、重叠、占位文案残留、字号/字体不对。
6. **写设计页**：每屏一节（Figma 帧链接、布局说明、状态矩阵、交互说明）
   + token 表 + 追溯表（每行：AC 编号 → 屏/帧 → 覆盖 / N-A 及原因）。
7. **回报**：把页面 id 与 Figma 文件/帧链接交给队长。

## State discipline

Every AC naming a state must exist as a designed state, not a footnote. An
error state with no frame is a finding at the gate. The state matrix on the
wiki page is what the UI reviewer walks; keep its columns stable.

## Failure handling

- 插件未运行 / 文件未打开 → 明确上报「需操作员在 Figma Desktop 打开文件并
  启动 express 插件」，不要退化成截图或臆造链接。
- 写入报错 → 读画布确认已发生的变更再继续；同一错误第二次不重试，上报。
- 单次 batch 超 200 ops → 拆批后重试。

## Output

Draft wiki page + Figma links, reported back with the AC coverage count.

## Rule

The design consumes the requirement; it never widens scope. A screen or flow
no AC asks for is out — flag it in the page instead of designing it. A needed
requirement change is a subtask back to the requirement squad.

## Handoff

Page id and Figma links go to the UI reviewer, then through gate G-UI; after
approval the frontend squad implements from the page's Figma links and state
matrix.