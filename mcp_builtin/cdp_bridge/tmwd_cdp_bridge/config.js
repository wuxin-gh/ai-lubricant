const TID = '__cdp_bridge_mcp_request_9b8d7f6a';
// Bridge 连接地址（单一输入框，可填 ws:// 或 wss:// 完整地址）。
// 现在桥接 WebSocket 内置在 MCP Runtime（默认 8003）里，路径 /mcp/cdp-bridge/session。
const DEFAULT_BRIDGE_URL = 'ws://127.0.0.1:8003/mcp/cdp-bridge/session';
// 默认 token（单用户模式用 __default__；多用户鉴权时填入 MCP 用户 token）。
// 可通过 popup 页面修改，会持久化到 chrome.storage.local。
const DEFAULT_BRIDGE_TOKEN = '__default__';
