# Browser SOP

## Purpose

Define the safe browser workflow for GenericAgent once `cdp-bridge-mcp` is wired in as the replacement for the original TMWebDriver browser layer.

## Current status

`cdp-bridge-mcp` is currently unavailable in this environment and setup is pending. Do not claim live browser automation works here.

Planned browser tools from the integration design:

- `web_scan`, read an optimized page or DOM snapshot.
- `web_execute_js`, run JavaScript in the active browser context.
- Future MCP operations may include navigate, screenshot, tabs, cookies, wait and batch actions.

Current code status:

- `AgentConfig` has `browser_enabled`, `cdp_bridge_mode` and `cdp_bridge_token` fields.
- `agent/tools.py` does not register `web_scan` or `web_execute_js` yet.
- No `CDPBridgeClient` wrapper is present yet.

## Required setup before use

1. Install and configure `cdp-bridge-mcp`.
2. Install the matching Chrome extension if that mode is used.
3. Set `CDP_BRIDGE_TOKENS` or an equivalent token source.
4. Configure `cdp_bridge_mode` as `stdio` or `http`.
5. Set `browser_enabled=true` only after a local smoke test passes.
6. Add tool registration for `web_scan` and `web_execute_js`.

## Browser operation rules

1. Ask whether browser access is actually needed. Prefer HTTP or static files when enough.
2. Never enter secrets, passwords, payment data or private tokens into pages.
3. Read page state with scan before executing JavaScript.
4. Keep JavaScript small and reversible.
5. Capture enough evidence for the task, such as title, URL, selected text or screenshot reference.
6. Stop after the needed observation or action. Don't browse unrelated pages.

## Failure handling

- If MCP is unavailable, say browser automation is unavailable and continue with non-browser evidence when possible.
- If a page requires login, ask the user for the allowed path. Don't bypass authentication.
- If DOM state changes unexpectedly, rescan before acting again.

## Limitations

- `cdp-bridge-mcp` is currently unavailable in this environment and setup is pending.
- Browser tools are not registered in `ToolRegistry` yet.
- No browser client, connection pool, retry handling or screenshot storage exists yet.
- Browser SOP is guidance for the planned phase-3 integration, not proof that browser capability is active.
