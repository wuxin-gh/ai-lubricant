# Web Search / Fetch API（`/v1/tools/search`、`/v1/tools/fetch`）

最后更新：2026-12-12

## 定位

把「网页搜索」和「网页抓取」作为本平台的两条一等能力暴露出去，供 DSH（DeepSeek
Harness）的 `web_search` / `web_fetch` 工具直接使用。

背景：DSH 的网页搜索端点与聊天端点**完全分离**。`llm-deepseek.baseURL` 只作用于模型
请求；搜索走 `dsh-web` 的提供方，未配 `searchProvider` 时按模型路由选：

| 会话路由 | 选中的搜索提供方 | 默认打哪里 |
|---|---|---|
| `deepseek-official` / `deepseek-account` | `dsh-web-search-deepseek`（legacy，Anthropic Messages + 原生 `web_search_20250305`） | `https://api.deepseek.com/anthropic/v1/messages` |
| 其他路由 / 会话之外 | `dsh-web-deepseek-api`（Search API，无模型轮次） | `<base>/v1/tools/search` |

于是「聊天走中转、搜索仍打官方」成为常态：中转的 key 发给官方必然 401，而中转本身
既没有 `/v1/tools/*`，也不在服务端执行 `web_search_20250305`（`server/message_utils.py`
把它当普通 function tool 转成 OpenAI 格式，响应返回 `tool_use` 而不是
`web_search_tool_result`）。两个提供方都打不通。

本模块补齐**第一类**：实现 DeepSeek Search / Fetch API 的对外契约，让
`dsh-web-deepseek-api` 能指向中转。第二类（在 Anthropic 兼容路径里真执行 server tool）
不在本模块范围内，见文末「未做」。

## 端点契约

两个端点都同时注册 `/v1/tools/*` 与裸 `/tools/*`（与本项目其余 `/v1` 端点一致，
客户端 `base_url` 不带 `/v1` 是刻意支持的形态）。

### `POST /v1/tools/search`

请求：

```json
{
  "query": "python asyncio tutorial",
  "count": 10,
  "need_content": false,
  "ori_question": "触发这次搜索的用户问题（可选，≤128 字符）"
}
```

响应：

```json
{
  "results": [
    {
      "url": "https://example.com/a",
      "title": "标题",
      "snippet": "摘要",
      "summary": "可选的模型向摘要",
      "date": "2026-01-02 或 null"
    }
  ]
}
```

字段约束来自 DSH 的 `mapSearchResponse`（`dsh-web-deepseek-api/src/search.ts`），**任一
条不满足都会让 DSH 把整次调用判为无效响应**：

- `url`、`title`、`snippet` 必须是非空字符串；
- `summary` 可缺省，存在时必须是字符串；
- `date` 必须是字符串或 `null`（不能是数字、不能缺字段）。

本实现在返回前逐条校验：缺 `url`/`title`/`snippet` 的条目**直接丢弃**，不伪造占位；
`summary`/`date` 类型不对降级为缺省/`null`。

`count` 会被夹到 1–50（DSH 侧上限即 50），`need_content` 目前只接受 false 语义（本端点
不返回全文，传 true 也按 false 处理）。

### `POST /v1/tools/fetch`

请求：`{"url": "https://example.com"}`

响应：`{"content": "页面纯文本"}`

抓取走**本地 HTTP**，不依赖搜索后端：跟随最多 5 次重定向、正文上限 4 MiB、返回文本
上限 200000 字符，HTML 会剥掉 `script`/`style`/`noscript`/`svg`/`template` 后取文本并
折叠连续空行。

## 鉴权与限流

与其余 `/v1` 端点同源：`Authorization: Bearer <key>` 或 `x-api-key`，由
`llm/gateway/endpoints.py::_extract_api_key` → `validate_api_key` 统一校验（启用
`api_keys` 时缺失/无效 401、禁用/过期 403），并复用 `_acquire_api_key_limit` 的 Key 级
RPM/RPD 预占。

**不计 token、不写 `request_logs`**：这不是模型请求，写进去会把「请求数/用量」统计与
模型调用混在一起。搜索后端自身的调用费用（若选了商业后端）不进入本平台计费。

## 搜索后端（可插拔）

由 `WEB_TOOLS_SEARCH_BACKEND` 选择，**默认 `bing`（零 key）**。

| 后端 | 行为 | 依赖 |
|---|---|---|
| `bing`（默认） | 抓 `https://www.bing.com/search` 结果页 HTML，用 bs4 解析 `li.b_algo` | 出网可达 `www.bing.com` |
| `searxng` | `GET <WEB_TOOLS_SEARXNG_URL>/search?q=…&format=json`，可选 Bearer | 自建/公共 SearXNG 实例 |
| `deepseek` | 转发到 `WEB_TOOLS_DEEPSEEK_BASE_URL` 的 `/search` | 一把真的官方 DeepSeek key |
| `channel` | 把查询派给平台内的**搜索模型**（渠道 `web_search` 能力），不是外部搜索 API | 至少一个「模型元数据 `auto_search=true` 且渠道实现了 `web_search`」的模型 |

为什么默认 `bing`：本机实测（2026-12-12）DuckDuckGo HTML 与 Google 都连不通，只有 Bing
可达；且 `bing` 不需要任何 key，部署零配置即可用。代价是 HTML 抓取本身不稳——Bing 改版
会让解析失效，被限流时会返回 0 条。要稳定性请切 `searxng`。

**失败一律报错，不静默返回空结果**（与渠道侧「`fetch_models` 失败只许报错、禁止静态
兜底」同口径）：后端未配置 → 503 + 指名缺哪个环境变量；上游非 200 → 502 + 状态码；
响应不可解析 → 502。空 `results` 数组只在「上游确实返回 0 条」时出现。

### `channel` 后端：用「搜索模型」而不是外部搜索 API

前三个后端都在**网关进程外**找一个搜索接口。`channel` 换一条路：把查询当成一次**渠道
能力调用**，派给平台自己的账号池——适合「网页版模型本来就会联网搜」的场景，省掉把网页版
协议转换成 chat 的那套脆弱转换。

成为搜索候选需要**渠道实现 `web_search` 钩子**（见第 2 条），模型来源**满足其一**：

1. **是搜索模型**（二选一）：
   - 模型元数据 `auto_search=true` —— 模型级标记；管理端「模型元数据」页有勾选框，
     `GET /v1/models` 也返回这个字段。**没配元数据 = 不是搜索模型**（与媒体能力
     「无元数据不过滤」的常规口径相反：搜索放过会把请求派给不会搜的模型）。
   - 所在渠道声明 `SEARCH_CHANNEL = True` —— **渠道级开关**，整个渠道都是搜索源。
     用于纯搜索 API（Keenable / AnySearch 这类免 key 服务，没有「模型」概念）：
     渠道挂一个占位模型行（如 `web-search`）进候选，不用逐个模型勾元数据。
2. **渠道实现了 `web_search` 能力** —— code channel 的 spec 钩子
   `web_search(p, query, count=10, **kw) -> [{url,title,snippet,summary?,date}]`；
   选路层用「方法是否被 override」判定（`_provider_supports_operation`），没实现的渠道
   直接不出现这个方法，不会被选中。

候选顺序：`WEB_TOOLS_SEARCH_CHANNEL_MODELS` 显式白名单（逗号分隔）优先；留空则扫
`auto_search=true` 的模型并按 id 排序。逐个试，第一个返回合规结果的即用；全失败 → 502 +
前三条错误。搜索请求会把**调用方的 API Key 带进选路**，渠道白/黑名单与聊天同口径。

**为什么不让框架「用 prompt 让 chat 模型编结果」兜底**：实测（2026-12-13，meoo 的 `auto`）
模型确实能吐出格式完全正确的 `[{url,title,snippet}]`，但 3 条 URL 里 2 条是编的
（404 / 打不开的占位页）。搜索端点宁可不返回，也不能把编造的来源交给模型当依据——所以
没有 `web_search` 能力的渠道一律不选，不做 chat 兜底。

### `channel` 搜索的两种落地形态（spec 都在 `specs/channels/`）

| 形态 | spec | 适用 | 说明 |
|---|---|---|---|
| 纯搜索 API 渠道 | `keenable_search_channel.py` / `anysearch_search_channel.py` | 免 key 搜索服务 | 端点与字段映射移植自 magpie-websearch（npm 0.7.3）。`SEARCH_CHANNEL=True`，无账号，走渠道级实例（`ProviderPool.tool_client()`） |
| 网页版渠道（当搜索源） | `chatgpt_web_code_channel.py`（已内置） | 想复用网页版账号的联网搜索 | **不加 `SEARCH_CHANNEL`**——渠道主体仍是聊天，搜索是附加能力，靠模型元数据 `auto_search` 选中；每搜一次消耗一轮网页对话（10–60s） |
| 自定义网页版渠道 | 在自己的 spec 上加 `SEARCH_CHANNEL = True` + `web_search` 钩子 | 整个渠道就是拿来搜的 | 走账号池，享受冻结/限流/选号 |

chatgpt_web 已是搜索源：把渠道部署上线后，把 `WEB_TOOLS_SEARCH_BACKEND=channel` 即可，
它那些 **模型元数据 `auto_search=true` 的模型**（上游 `enabled_tools` 含 `search` 的才标）
会自动成为搜索候选。注意两点：

- 它的 `web_search` 每次会「开 browser 工具 → 搜一轮 → 关回去」，靠上游私有区 URL 标注
  取真实来源；**一条标注都没有就 502**，绝不返回模型凭记忆写的链接。
- init_auth 原本就会「关搜索」，那是为普通聊天不意外联网服务的；搜索钩子开完必还原，
  不与聊天路径冲突。

部署步骤（以 Keenable 为例）：管理端「添加渠道」→ 代码渠道 → 贴入
`keenable_search_channel.py` 全文 → 渠道地址留空（有默认值）→ 保存；**不需要加账号**。
然后把 `WEB_TOOLS_SEARCH_BACKEND=channel`。模型同步会拉出占位行 `web-search`，
`/v1/tools/search` 即可用（占位行只用于进候选，聊天不会选到它）。

### 抓取的 `channel` 后端（`WEB_TOOLS_FETCH_BACKEND=channel`）

抓取默认在本进程直连（`local`，带 SSRF 守卫）。切 `channel` 后派给声明 `TOOL_CHANNEL=True`
且实现了 `web_fetch(p, url, **kw) -> {content}` 的工具渠道（参考 `web_fetch_http_channel.py`）：

- 与搜索不同，**抓取不筛模型元数据**——能实现 `web_fetch` 就能用，不挑模型；
- SSRF 守卫仍由网关在派发前统一做（含每次重定向），渠道只负责取回正文；
- 没有工具渠道 → 503 `web_fetch_channel_no_channel`；候选全失败 → 502 附前几条原因。

## 错误响应

全部走 OpenAI 错误信封（`{"error": {"message", "type", "code"}}`），客户端读
`error.message` 展示：

| code | 状态 | 含义 |
|---|---|---|
| `web_tools_bad_request` | 400 | 请求体不是 JSON / 缺 `query`/`url` / `count` 非整数 |
| `web_fetch_invalid_url` | 400 | 非 http(s)、缺主机名、端口不在 80/443/8000/8080/8443 |
| `web_fetch_ssrf_blocked` | 400 | 目标是回环/私网/链路本地/CGNAT/组播/保留地址 |
| `web_search_searxng_unconfigured` / `web_search_deepseek_unconfigured` | 503 | 选了该后端但没配 |
| `web_search_backend_unknown` | 503 | `WEB_TOOLS_SEARCH_BACKEND` 取值不认识 |
| `web_search_channel_no_model` | 503 | `channel` 后端但平台里没有搜索模型（无人标 `auto_search=true`） |
| `web_search_channel_unavailable` | 503 | `channel` 后端但当前进程没有渠道账号池（独立部署形态不对） |
| `web_search_channel_failed` | 502 | `channel` 后端的候选全部失败（附前几条原因） |
| `web_fetch_channel_no_channel` | 503 | `WEB_TOOLS_FETCH_BACKEND=channel` 但没有工具渠道实现 `web_fetch` |
| `web_fetch_channel_unavailable` | 503 | 抓取渠道后端但当前进程没有渠道池（独立部署形态不对） |
| `web_fetch_channel_failed` | 502 | 抓取渠道候选全部失败（附前几条原因） |
| `web_search_upstream_error` | 502 | 搜索后端请求失败 / 非 200 / 响应不可解析 |
| `web_fetch_upstream_error` | 502 | 目标非 2xx / 3xx 缺 Location |
| `web_fetch_dns_error` | 502 | 域名解析失败或无可用地址 |
| `web_fetch_too_many_redirects` | 502 | 重定向超过 5 次 |

## SSRF 守卫

`fetch` 只允许 http/https，且**目标与每次重定向的解析地址**都必须是公网地址：

- 拒绝：`0.0.0.0/8`、`100.64.0.0/10`（CGNAT）、`127.0.0.0/8`、`169.254.0.0/16`、
  `172.16.0.0/12`、`192.0.0.0/24`、`192.168.0.0/16`、`198.18.0.0/15`、
  `224.0.0.0/4`、`240.0.0.0/4`，以及 `is_loopback`/`is_link_local`/`is_multicast`/
  `is_reserved`/`is_unspecified`/`is_private`；
- IPv6 的 IPv4 映射地址（`::ffff:127.0.0.1`）按内嵌 IPv4 判；
- 端口白名单：80/443/8000/8080/8443；
- `getaddrinfo` 在 executor 里跑（不阻塞事件循环），**所有**解析结果都要过检查。

**已知边界**：这是「解析后再连」的检查，DNS 重绑定理论上仍可绕过（解析时给公网、连接时
给内网）。本端点面向受信 API Key、默认只抓公网页面，风险按此口径接受；要彻底封堵需要
固定解析结果后直连 IP，代价是丢 SNI/Host 语义，暂不做。

## 部署

端点随 `/v1` 一起挂载：内嵌部署由 `main.py` 的 `register_gateway_routes(app)` 挂，独立
网关进程由 `llm/gateway/app.py` 的 `register_on(app)` 挂；拆分模式（`LLM_GATEWAY_REMOTE`）
下 `main` 的 `register_forward_on` 枚举表已包含 `tools/search` / `tools/fetch`，两条路径
都转发到网关。

## DSH 侧配置

在 `~/.dsh/profiles/desktop/cordis.patch.yml` 把搜索/抓取切到 Search API 并指向本平台：

```yaml
- id: web
  name: "@deepseek-ai/dsh-web"
  config:
    searchProvider: deepseek-search-api
    fetchProvider: deepseek-fetch-api

- id: web-deepseek-api
  name: "@deepseek-ai/dsh-web-deepseek-api"
  config:
    searchBaseURL: http://<中转地址>:8001/v1/tools
    searchApiKeyEnv: DEEPSEEK_API_KEY
    fetchBaseURL: http://<中转地址>:8001/v1/tools
    fetchApiKeyEnv: DEEPSEEK_API_KEY
```

`DEEPSEEK_API_KEY` 就是平时打中转用的那把 `sk-` key（不需要官方 key）。设置页「插件 →
内置插件配置 → 网页搜索与获取」同样可改，两个下拉框分别保存。

注意 DSH 的提供方 `ready()` **只检查凭据是否存在、不校验有效性**，所以错误的 key 不会
让 `web_search` 从工具列表消失，而是每次调用失败一次。

## 未做（明确的范围外）

- **不在 Anthropic 兼容路径里执行原生 `web_search_20250305`**。要让 legacy
  `dsh-web-search-deepseek` 也能用中转，需要拦截 server tool、自己跑搜索、拼
  `web_search_tool_result` 块（含 `max_uses` 语义）。协议细节多、收益低于 Search API，
  暂不做。
- **不做结果缓存 / 限速**。搜索后端自身有 QPS 限制（如官方 5 QPS），本实现不排队；
  并发调用可能触发上游 429，直接透传为 `web_search_upstream_error`。
- **`need_content` 恒按 false 处理**，不返回页面全文；要全文请用 `/v1/tools/fetch`。
