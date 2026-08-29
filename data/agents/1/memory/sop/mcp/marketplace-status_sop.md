# marketplace-status MCP SOP

## Service

marketplace-status

## Invocation

MCP methods are not first-class tools. Call them through `capability_call(name="marketplace-status.<method>", args={...})`.

## Available methods

- `capability_call(name="marketplace-status.marketplace_get_status", args={...})`: Read marketplace availability and configured modules.
    - (no parameters)
- `capability_call(name="marketplace-status.marketplace_list_items", args={...})`: List and search marketplace resources.
    - `q` (string, optional)
    - `kind` (string, optional)
    - `module` (string, required) (one of: mcp, plugins, skills, prompts, channels, node-versions)
- `capability_call(name="marketplace-status.marketplace_get_item", args={...})`: Read one complete marketplace manifest.
    - `item` (string, required)
    - `module` (string, required) (one of: mcp, plugins, skills, prompts, channels, node-versions)
- `capability_call(name="marketplace-status.marketplace_validate_manifest", args={...})`: Validate a proposed MCP, plugin, or Skill marketplace manifest without writing it.
    - `module` (string, required) (one of: mcp, plugins, skills, prompts, channels, node-versions)
    - `manifest` (object, required)
- `capability_call(name="marketplace-status.marketplace_upsert_item", args={...})`: Create or update one validated marketplace manifest in GitHub.
    - `module` (string, required) (one of: mcp, plugins, skills, prompts, channels, node-versions)
    - `manifest` (object, required)
- `capability_call(name="marketplace-status.marketplace_import_items", args={...})`: Import a marketplace export package using merge or replace mode.
    - `data` (object, required)
    - `mode` (string, optional) (one of: merge, replace)
- `capability_call(name="marketplace-status.marketplace_hide_item", args={...})`: Hide a marketplace item without deleting its manifest.
    - `item` (string, required)
    - `module` (string, required) (one of: mcp, plugins, skills, prompts, channels, node-versions)
- `capability_call(name="marketplace-status.marketplace_unhide_item", args={...})`: Restore one hidden marketplace item to published status.
    - `item` (string, required)
    - `module` (string, required) (one of: mcp, plugins, skills, prompts, channels, node-versions)
- `capability_call(name="marketplace-status.marketplace_delete_item", args={...})`: Permanently delete a marketplace item and its manifest.
    - `item` (string, required)
    - `module` (string, required) (one of: mcp, plugins, skills, prompts, channels, node-versions)
- `capability_call(name="marketplace-status.marketplace_export", args={...})`: Export marketplace indexes and manifests for one module or all modules.
    - `module` (string, optional) (one of: mcp, plugins, skills, prompts, channels, node-versions)
- `capability_call(name="marketplace-status.marketplace_list_exportable_channels", args={...})`: List current platform channels that may be published as templates.
    - (no parameters)
- `capability_call(name="marketplace-status.marketplace_import_current_channels", args={...})`: Publish selected current platform channels as marketplace templates.
    - `providers` (array, required)
- `capability_call(name="marketplace-status.marketplace_start_channel_import", args={...})`: Start a background import of selected channel templates.
    - `overwrite` (boolean, optional)
    - `providers` (array, required)
- `capability_call(name="marketplace-status.marketplace_get_channel_import", args={...})`: Read one channel import job state.
    - `job_id` (string, required)
- `capability_call(name="marketplace-status.marketplace_batch_delete_channels", args={...})`: Permanently delete selected channel templates in one batch.
    - `ids` (array, required)

## Experience

None yet. After a verified successful call, use start_long_term_update to distil what mattered here (required argument combinations, preconditions, pitfalls) — not a restatement of the schema above.
