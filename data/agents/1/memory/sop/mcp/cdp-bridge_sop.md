# cdp-bridge MCP SOP

## Service

cdp-bridge

## Available methods

- `cdp-bridge.browser_get_tabs`: List all connected browser tabs with their IDs, URLs, and titles.
- `cdp-bridge.browser_scan`: Return optimized HTML/text of the active browser tab plus the tab list.
- `cdp-bridge.browser_execute_js`: Execute JavaScript in the browser and capture results plus DOM changes.
- `cdp-bridge.browser_switch_tab`: Switch the active MCP browser tab without changing the visible Chrome tab.
- `cdp-bridge.browser_focus_tab`: Bring a Chrome tab to the foreground: activate the tab and focus its window.
- `cdp-bridge.browser_batch`: Run multiple extension/CDP commands in one request.
- `cdp-bridge.browser_wait`: Wait until a JavaScript condition returns a truthy value.
- `cdp-bridge.browser_navigate`: Navigate the active tab to a URL.
- `cdp-bridge.browser_screenshot`: Take a screenshot of the active tab (returns base64 PNG).
- `cdp-bridge.browser_network_start`: Start capturing network requests on a tab. Attaches the debugger and keeps it attached, buffering every request (URL, method, headers, status, timing, response body). A 'capturing' banner is shown at the top of the page until stopped. Use browser_network_get to read captured requests and browser_network_stop to finish.
- `cdp-bridge.browser_network_get`: Return the network requests captured so far on a tab without stopping the capture. Each request includes URL, method, request/response headers, status, MIME type, timing, and response body (truncated to 1MB).
- `cdp-bridge.browser_network_stop`: Stop capturing network requests on a tab, detach the debugger, hide the banner, and return all captured requests.

## Experience

暂无。成功使用后用 start_long_term_update 沉淀经验到本 SOP。
