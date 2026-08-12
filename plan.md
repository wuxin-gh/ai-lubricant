# Review Config Dialog Refactor — Implementation Plan

## Context

This is a frontend UI + backend data-model refactor for the `AutoReviewDialog` and its surrounding plumbing. The current design stores `review_editor_id` (singular), `review_node_ids` (candidate pool), and `review_max_concurrency` (per-project cap) — but per the user's instructions, these three concepts should be collapsed into one unified "编辑器" (editor) selection with "自动" (auto) mode, and concurrency should be moved out of the webhook config into the environment (default 2). `review_framework` should also be removed from the config page since review is now a skill, not a framework gating requirement.

The desired flow is: configure → GitHub callback → project-scoped review task pool → dispatch to editor as normal task. Review tasks differ from normal tasks only by review status/result management and exactly one review skill (no "review framework" gating).

## Decision: Multi-select Editors + Auto Mutually Exclusive

**User confirmation:** The editor selection is now a multi-select list, with "自动" (auto) as a sentinel that picks any available editor and excludes all other choices.

This means:
- `review_editor_ids` becomes a `string[]` field (was singular `review_editor_id`).
- `review_auto` is a `boolean` (true when auto mode is selected).
- Backend keeps `review_editor_id` for backward compatibility (null → auto resolved by the worker).
- UI: auto-row at top of editor list, mutually exclusive with any manual editor selection.

## Architecture Impact

### Backend Changes (6 files)

| File | Change | Purpose |
|---|---|---|
| `monkeycode_compat/models_webhook.py` | Add `review_editor_ids: list[str]` field; add `review_auto: bool = False` | New multi-select editor + auto sentinel; keep `review_editor_id` for legacy |
| `monkeycode_compat/config.py` | Add `review_project_max_concurrency: int` to `MonkeyCodeCompatSettings`; read from env `MONKEYCODE_REVIEW_PROJECT_MAX_CONCURRENCY` (default 2) | Replace per-webhook concurrency with env-driven global default |
| `monkeycode_compat/review_node_service.py` | Add `list_ready_editors(user_id, project_id)` | Resolve editor IDs to their node, returns editors with ready node |
| `monkeycode_compat/webhook_review_worker.py` | `execute_claude_delegate`: when `review_editor_id == "auto"` (or multi-select auto) → pick any available editor from `list_ready_editors`; emit exactly `_OCR_SKILL` as sole review skill (not merged editor skills); skip `review_node_ids` lookup, use `review_editor_ids` | Remove `review_node_ids` usage; auto mode picks any editor from ready list; exactly one skill |
| `monkeycode_compat/webhook_service.py` | `enable_webhook` / `update_webhook`: ignore `review_node_ids` and `review_max_concurrency`; only accept `review_editor_ids`, `review_auto`, `review_framework` (default), `review_api_key_id`, `review_model_id`, `review_model_limits`, `review_latest_only`, `review_enabled` | New: no node pool; framework is now just a display name (not a precondition) |
| `monkeycode_compat/routes_webhook.py` | `EnableWebhookReq`/`UpdateWebhookReq`: `review_editor_ids` as `list[str]` (optional), `review_auto: bool` (default false), remove `review_node_ids`, `review_max_concurrency`, `review_framework` (ignore for update) | Updated request shape |

### Frontend Changes

| File | Change |
|---|---|
| `auto-review-dialog.tsx` | Complete rebuild: single unified editor list with "自动" row, merge of framework+editor+node-pool into one editor panel; remove `review_framework` RadioGroup; remove `nodePool` section; remove `maxConcurrency` input; show parent API key label; move limits to `Collapsible`; update `latestOnly` default to `false`; update `enabled` default to `true`; add callback URL update button in Manage panel |
| `api/reviewClient.ts` | Add `resyncProjectWebhookCallback(projectId)`, drop `review_node_ids` / `review_max_concurrency` from save payload, drop `review_framework` save |
| `api/nodes.ts` | Add `editorSelectable(editor, nodes)` helper (single source of truth for editor availability, reuse `editorNodeHealth`) |
| `create-task-dialog.tsx` | Editor select now uses `editorSelectable` instead of `eligibleEditors` (which was framework-based). Same multi-select pattern; "自动" option also in this dialog |
| `task-input.tsx` | Same editor selector upgrade to `editorSelectable` |
| `i18n` | Rename/update keys: `parentApiKey`, `autoEditor`, `frameworkInstalled`, `frameworkMissing`, `perReviewLimitHint`, `updateCallback`, `callbackUpdated` |
| `editorClient.ts` | Update `ParentKeyItem` docstring, `listParentKeys` response shape (if changed) |

### Migration

- **No new database columns** needed (concurrency now env-driven).
- **Existing webhook rows**: `review_editor_id` stays; `review_auto` defaults `false`; `review_node_ids` and `review_max_concurrency` remain in the DB but are ignored on save and read from `review_editor_ids` / `review_auto` on read (worker handles auto-sentinel). The `review_latest_only` and `review_enabled` defaults flipped (new rows only; no retro-fit). The UI fallback for saved values preserves existing behavior.

## Change Order

1. `config.py` — add env-based concurrency default (default 2)
2. `models_webhook.py` — add `review_editor_ids`, `review_auto` fields; keep `review_editor_id` legacy
3. `review_node_service.py` — add `list_ready_editors`
4. `webhook_review_worker.py` — auto mode logic; drop `review_node_ids`; single review skill
5. `webhook_service.py` — ignore old fields, new shape
6. `routes_webhook.py` — new request shapes
7. `auto-review-dialog.tsx` — full rebuild
8. `api/reviewClient.ts` — new `resyncProjectWebhookCallback`, trimmed payload
9. `api/nodes.ts` — `editorSelectable` helper
10. `create-task-dialog.tsx`, `task-input.tsx` — editor selector upgrade
11. `i18n` — update keys

## Verification

```bash
cd user-frontend && npm run build
pytest tests/test_webhook_service.py tests/test_review_node_service.py tests/test_webhook_review_worker.py
```

## Questions for the User

1. **Multi-select vs single editor**: The plan assumes multi-select with auto sentinel. You confirmed this choice.
2. **Auto mode behavior**: When auto is selected, the worker picks any ready editor (from `list_ready_editors`) and dispatches. The worker does NOT re-query at dispatch time for editor status.
3. **MCP/plugin propagation**: The worker currently merges `editor.get("skill_config")` + `_OCR_SKILL` into `_session_skills`. This stays as-is. No changes needed.
4. **Review result MCP**: Still emitted per review; no change.
5. **Callback URL update**: New endpoint `POST /{project_id}/webhook/resync-callback` — the user's requested "回调地址更新按钮".