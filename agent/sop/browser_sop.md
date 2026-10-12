# Browser SOP

## Purpose

Use the least powerful web path that can finish the task. The single `web` tool aggregates public HTTP reading and live-browser operations.

## Tool

`web` takes `operation`:

- `scan`: read a URL and return compressed semantic text. By default it uses plain HTTP and does not open a browser. If `tab` is supplied, it uses the browser-class MCP for rendered DOM/text.
- `execute`: execute JavaScript in the active authorised browser tab through the browser-class MCP.
- `tabs`: list available browser tabs through the browser-class MCP.
- `screenshot`: capture a screenshot through the browser-class MCP.
- `clients`: list the browsers (CDP clients) you may operate — each with `client_id`, name, connection state, its tabs, and which one this conversation is bound to. Read-only; call it before picking a `client_id` for other operations.
- `navigate`: load a URL in the current tab.
- `open_tab`: open a new tab (`url`, `new_window`, `active`).
- `close_tab`: close a tab by id (pass `tab`). Use it to clean up a tab you opened once done with it. Do NOT close the tab this conversation is bound to unless the user asked — operations on a closed tab_id fail afterwards.
- `switch_tab`: retarget the MCP's current tab without moving what the user sees.
- `focus_tab`: bring a tab to the foreground (user-visible).
- `batch`: run several CDP commands in one attached session, so later commands can reference earlier results.
- `wait`: poll until `condition_js` returns a truthy value (background tabs are throttled — prefer this over a `setTimeout` loop).
- `watch_network` / `read_network` / `unwatch_network`: subscribe to everything the tab sends and receives — HTTP requests **and WebSocket frames and SSE messages** (URL, method, headers, status, timing, bodies). **This is how to see what a page actually sends.** Read it before theorising, and **do not hand-write JS in `execute` to hook `fetch`/`XMLHttpRequest`/`WebSocket`** — those hooks miss sockets that were already open and cross-origin traffic. (`network_start`/`network_get`/`network_stop` are accepted aliases of these three.)
- `totp_code`: get the current 2FA (TOTP / Google Authenticator) verification code for a site the user has saved in their authenticator. Pass `url` (the login page — its host is matched against the entry's linked domains) or `domain`. Returns entries with `code` + `secondsRemaining`. **Use it the moment a form asks for a two-factor / verification / authenticator / SMS-style code you do not have** — fetch the code, then fill it with `execute`. An empty result means the user has not linked that site: tell them to add it in the extension popup (🛡 icon) or web console, and **never invent or guess a code**.

`client_id` selects a browser within your authorised set when several are available; `clients` lists the ids you may pass. A scene-bound conversation is pinned to one browser, so you normally do not pass `client_id`. An id outside your authorised set is rejected.

1. For public/static content, start with `web(operation="scan", url="...")`. Do not launch a browser merely to read text.
2. Use `web(operation="execute", script="...")` only when the task needs a live session, JavaScript-rendered state, navigation, login state or page interaction.
3. Use `web(operation="tabs")` to inspect tabs before selecting one when the browser session is ambiguous. **It is also the cheapest way to read the current page's URL and title** — its result carries every tab's `url` / `title` plus `active_tab`. Never write `return {url: location.href, title: document.title}` through `execute` just to learn what page you are on: that pays a whole-page HTML snapshot + diff you did not need. Use `execute` for live DOM state you must actually read (a field's value, a node's text, `document.readyState` on a page not yet registered), and pass `no_monitor=true` when you only want the returned value.
4. Before changing a live page, observe its current URL/state (cheapest: `tabs` already returns the active tab's URL; if you need deeper state, `scan` or `execute` with `no_monitor=true`).
5. To go to another page within the same task/site, prefer clicking an in-page link / element (via `web(operation="execute")`) over directly opening a URL (`web(operation="navigate")`). Directly opening a new URL tears down the chat panel's page context; clicking keeps the page session and referrer intact. Use direct navigation only when no in-page link exists.
6. Keep JavaScript small and reversible. After an action, inspect the returned result/page change before issuing the next action.
7. Browser services are detected dynamically by their browser capability labels/primitives; do not assume a service name.
8. `scan` with no `tab` remains usable without a browser MCP. Every other operation — and `scan` with a `tab` — requires a configured browser-class MCP. If unavailable, the tool returns `browser_mcp_not_configured`; ask the user to bind a CDP-capable MCP.

## New tab vs. in-page navigation

**New task → new tab.** A fresh, independent task — a different site, an unrelated
objective, or anything that should not mutate the page the user is currently on —
starts with `web(operation="open_tab", url=...)` rather than being driven in the
current tab, which would pollute the user's open page session (history, scroll,
form state) and risk losing their context.

`open_tab(url, new_window=False, active=True)` opens a fresh tab (or window) through
the extension's native `chrome.tabs.create`.

- A newly opened tab needs a moment to load and register as a session; its id may not
  appear in `web(operation="tabs")` immediately — wait briefly, then re-list.
- Once the new tab is the working surface, navigate *within its site* by clicking
  in-page elements (rule 5), not by opening further tabs.
- When the task that justified the new tab is finished, clean it up with
  `web(operation="close_tab", tab=...)` — the user's browser should not accumulate
  tabs you opened. Never close the conversation-bound tab unless the user asked;
  operations on a closed tab_id fail. Closing the last tab of a window closes
  the window.
- `web(operation="navigate", url=...)` changes the URL of the current tab only; it is
  not a way to start a new task. Reserve it for same-task URL changes where no in-page
  link exists.
- `switch_tab` retargets which tab the MCP commands act on *without* moving the user's
  view; `focus_tab` is the one that changes what the user sees. Reach for `switch_tab`
  when the user should not be interrupted.

## Verified pitfalls (CDP bridge)

These are measured behaviours of the Chrome-extension CDP bridge, not guesses. Skipping
them is the usual cause of "the script ran but nothing happened".

### JavaScript execution

- **`await` needs an explicit `return`.** The script is wrapped in an async function; an
  awaited expression without `return` yields `null`, not the value.
- `scan` pierces same-origin iframes automatically. Cross-origin iframes need the CDP
  path (below) — `contentDocument` is unreachable.
- **Synthetic events carry `isTrusted=false`.** File inputs and some buttons reject them.
  When a plain JS click does nothing, escalate to CDP input events rather than retrying
  the same click.
- A JS click that should open a new tab but doesn't is usually popup blocking — CDP
  clicking gets through.
- **File upload:** prefer the pure-JS DataTransfer route —
  `new File([content], name, {type})` → `new DataTransfer().items.add(file)` →
  `input.files = dt.files` → dispatch `input` and `change`. Check `input.accept` first,
  and disambiguate multiple inputs by `accept` or container semantics.

### Network capture — watch_network / read_network / unwatch_network

To learn what a page actually sends (endpoint, headers, body, WebSocket frames, SSE
messages), subscribe with `watch_network` instead of writing JS hooks.

- **Why not `execute`:** a `fetch`/`XMLHttpRequest`/`WebSocket.prototype` hook you inject
  only sees sockets created *after* it runs, misses cross-origin traffic that never
  passes through `window`, and is transparent to page code that captures a reference to
  the original function first. `watch_network` attaches the CDP debugger and observes
  the network at the browser level — it sees everything, including connections opened
  before you attach.
- **Summary first, details on demand.** `read_network` returns a **summary** by default:
  one row per request (requestId, method, url, status, mimeType, size) and WS/SSE frame
  summaries (no payloads). Do NOT assume you got bodies. Drill in per need:
  - `read_network(search="api/orders")` — only rows whose URL matches (filter before reading).
  - `read_network(request_id="...")` — the ONE request's full record (headers + body).
  - `read_network(frame_index=12)` — that one WS/SSE frame's payload.
  This keeps tokens bounded: scan the summary to find the interesting request, then
  fetch only that one in full. Never pull every body.
- **Three-step lifecycle:** `watch_network` (starts, keeps the debugger attached and a
  banner on the page) → `read_network` (poll what has arrived) → `unwatch_network`
  (detach and return everything). Always `unwatch_network` when done — an abandoned
  watch leaves the debugger attached and the banner visible to the user.
- **Frame shape:** each summary row has `kind` (`websocket` | `sse`), `event`,
  `requestId`, `url`, `length`; use `frame_index` to fetch the payload of a specific
  frame. Use it to read a chat page's live traffic without touching page JS.
- **Pattern filter:** pass `url_pattern` to `watch_network` to keep only traffic whose
  URL contains that substring — cheap when the tab is chatty.
- **Polling beats `setTimeout`:** background tabs are throttled; `read_network` runs
  outside the page, so its timing is unaffected.

### Navigation

- **Never navigate and then act in the same script.** After `location.href = ...` the
  execution context is destroyed and the rest of the script fails with
  `Inspected target navigated or closed`. Navigate, wait for load, then act in a second
  call.
- Prefer clicking an in-page link over assigning `location.href` (see rule 5).

### CDP click sequence

- A reliable click is **three events**: `mouseMoved` → `mousePressed` → `mouseReleased`,
  50-100ms apart. Omitting `mouseMoved` breaks any hover-dependent component (tooltips,
  dropdown menus) — the click lands but the menu never opened.
- **Coordinates equal `getBoundingClientRect()` once the session is stable — but not on
  first attach.** Attaching the debugger makes Chrome show the "being controlled by
  automated software" infobar (~20px), which pushes page content down. Coordinates
  measured before attach are wrong after it. Send one harmless `mouseMoved(0,0)` to warm
  up, then measure.
- Custom dropdowns need two rounds: click the trigger, *then* measure the option element
  (it doesn't exist in the DOM until the menu opens).
- If the page uses `transform: scale` or `zoom`, multiply by
  `getComputedStyle(document.documentElement).zoom` and `visualViewport.scale`.
- For an element inside an iframe, compose coordinates: `iframeRect.x + elRect.x`.
- `DOM.getBoxModel` returns eight values; take the centre as the **average of all four
  points**, not the diagonal midpoint — a rotated or skewed element is not a rectangle.
- `nodeId` goes stale after any DOM change. Prefer `backendNodeId`, or re-fetch the
  document.

### Tabs and throttling

- Background tabs are throttled: `setTimeout` fires at most about once a minute. Do not
  build polling loops on it.
- Some SPAs only load data in the foreground — `Page.bringToFront` first.
- Screenshots via `Page.captureScreenshot` work on background tabs and need no
  foregrounding; for a captcha canvas, `canvas.toDataURL()` is cleaner still.
- Cross-tab operation needs no foregrounding, only an explicit `tabId`.

### Batched CDP commands

- Batching keeps one attached session and lets later commands reference earlier results.
- **A failed earlier command makes later references silently `undefined`.** Check every
  entry's ok status instead of trusting the last result.
- Keep one lookup path per chain — don't mix selector-based and search-based node lookup
  for the same node.

## Connection troubleshooting

When browser operations fail, work through this checklist in order — most failures
are one of the first three, and you can fix them yourself:

1. Is the browser even running, and on a real page? Extensions do not load on
   `about:blank` and other internal pages.
2. Is the bridge listener up on the host?
3. Is the extension actually installed and enabled?
4. If all three check out and the operation still fails, surface it to the user
   with `ask_user` — include what you checked, the exact error, and what you need
   from them (e.g. open the extension settings, restart the browser).

## Safety

- Never enter secrets, passwords, payment data or tokens without explicit user direction and an authorised context.
- Do not bypass authentication, anti-bot protections or access controls.
- Do not browse unrelated pages.
- Do not steal or expose cookies or session tokens; use the authorised browser session only for the requested task.

## Long-term learning

After a successful, reusable browser workflow has been verified, call `start_long_term_update` with `summary`, `verified_by`, `reuse_reason` and ordered `evidence.steps`. The backend stores the result as an L3 SOP and updates L1.

## Limitations

- All browser operations other than a plain HTTP `scan` are unavailable when no browser-class MCP is bound; the tool returns `browser_mcp_not_configured`.
- Plain HTTP `scan` does not execute JavaScript or access authenticated browser state.
