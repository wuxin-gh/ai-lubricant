const TID = '__cdp_bridge_mcp_request_9b8d7f6a';
// Bridge 连接地址（单一输入框，可填 ws:// 或 wss:// 完整地址）。
// 现在桥接 WebSocket 内置在 MCP Runtime（默认 8003）里，路径 /mcp/cdp-bridge/session。
const DEFAULT_BRIDGE_URL = 'ws://127.0.0.1:8003/mcp/cdp-bridge/session';
// 客户端 token 必须由 CDP Bridge 客户端配置生成。
const DEFAULT_CLIENT_TOKEN = '';
