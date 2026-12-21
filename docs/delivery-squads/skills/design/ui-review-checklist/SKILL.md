---
name: ui-review-checklist
description: Review UI design against the requirement — state completeness, AC traceability, design-system conformance, Figma links integrity; verdict with findings pinned to screen ids.
---

# UI Review Checklist

## Purpose

Catch design gaps before implementation: a missing error state or an
untraceable screen costs a full development cycle later. The reviewer checks;
the reviewer never redesigns.

## 工具（figma-mcp-express，只读）

- `get_metadata` / `get_node` —— 核对帧存在与层级结构
- `get_screenshot` —— 逐帧看视觉与状态
- `get_design_context` —— 对照实现所需信息
- `get_variable_defs` / `export_tokens` —— 核对是否走了设计系统 token
- `search_nodes` / `scan_text_nodes` —— 找缺失状态帧、占位文案残留

审核员只读：不调用任何写工具，不修改 Figma 文件或设计页。

## Process

1. Open the design page and the requirement page side by side.
2. **State completeness**: walk the state matrix — every AC-named state
   (empty, loading, error, no-permission, success) has a designed frame;
   verify each frame by id with `get_metadata` + `get_screenshot`.
   Missing states are findings.
3. **Traceability**: every AC has a design row; every row cites a real Figma
   frame link that resolves; no silent N/A.
4. **Design-system conformance**: colors, typography, spacing, and components
   use existing library tokens (`get_variable_defs` / `get_styles`); new
   tokens/components are flagged as decisions for the human, not silently
   introduced.
5. **Figma link integrity**: every link resolves to the named frame; stale
   links from earlier iterations are findings.
6. **Scope honesty**: the design covers the AC set and nothing extra.

## Output

Verdict in the task comment: approve with the checked items, or reject with
numbered findings pinned to screen ids and state names. Findings name the gap;
they never propose replacement designs.

## Rule

Two review loops, then escalate to the human. The reviewer never edits the
Figma file or the design page.

## Handoff

Verdict to the UI leader; on approve the design page goes through gate G-UI
(publish) and the frontend squad implements from it.