# Browser SOP

## Purpose

Keep HTTP page reading and live-browser execution separate. Use the least powerful path that can finish the task.

## Tools

- `web_scan(url)`: sends a normal HTTP request and returns compressed visible/semantic text. It does not open or control a browser.
- `web_execute_js(...)`: executes an operation in the Agent's authorised CDP browser service. It requires a bound, available CDP MCP service.

1. For public/static content, start with `web_scan`. Do not launch a browser merely to read text.
2. Use `web_execute_js` only when the task needs a live session, JavaScript-rendered state, navigation, login state or page interaction.
3. Before changing a live page, observe its current URL/state.
4. Keep JavaScript small and reversible. After an action, inspect the returned result/page change before issuing the next action.
5. Record stable successful browser procedures as a separate SOP only after they have been verified.

## Safety

- Never enter secrets, passwords, payment data or tokens without explicit user direction and an authorised context.
- Do not bypass authentication, anti-bot protections or access controls.
- Do not browse unrelated pages.
- If CDP is not bound or unavailable, report that browser execution is unavailable; `web_scan` may still work for public pages.

## Limitations

- CDP browser execution is unavailable when no CDP service is bound.
- `web_scan` does not execute JavaScript or access authenticated browser state.

