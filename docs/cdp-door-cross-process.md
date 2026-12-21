# 浏览器门跨进程（CDP door over split deployment）

> 2026-12-04。起因：拆分部署下 zcode 领取周末包恒报「验证码求解器不可用」，前端改
> 「CDP 浏览器 / 自动调度」也不生效。根因不是浏览器掉线，而是执行进程看不见浏览器。

## 1. 现象与根因

拆分部署（docker-compose.product.yml）有四个常驻角色：main（数据/控制面）、
llm-gateway（请求面，3 worker）、llm-scheduler（时间驱动）、mcp-runtime（MCP/SSE/CDP）。

真实 CDP 连接只活在 mcp-runtime 进程：

- 浏览器驱动的唯一初始化点：mcp_runtime/builtin_plugins/cdp_bridge_plugin.py -> init_driver；
- server/mcp_runtime_state.py 开头就写明：拆分后 CDP/设备的真实连接只在 MCP runtime 内存里；
- 但 mcp-runtime 不加载渠道 spec，claim/签到在 scheduler、聊天在 gateway。

而渠道侧的浏览器门（p.list_clients / p.run_js ...）是进程内实现：
SiteServer.list_clients 的在线态取自 cdp_server.driver。非宿主进程里 driver 为 None
-> 授权集里的浏览器全部 connected=False -> zcode 的池为空 -> _NoCaptchaBrowserError
-> 回落本地求解器 -> 报「未找到验证码求解器目录」。

run_js 侧同样断：非宿主进程取不到常驻 tab，SiteServer.run_js 静默返回 None（不抛错，
更难查）；真走到 _call 也会因 get_driver() 抛 CDP bridge is not initialized by MCP runtime。

## 2. 修法：门变双模，选路交给 MCP

调用方（渠道/账号）保留业务语义：owner、允许的 client 池、优先钉位（账号绑定）。
MCP runtime 保留连接真相：哪台在线、tab 在不在、JS 能不能跑。选路不跨进程重复实现。

    providers/code_spec.py   _cdp_door(self, verb, **kwargs)
            |  owner = 渠道 creator
            v
    providers/cdp_door_client.call(owner, verb, **args)
            |
            +-- is_mcp_host() -> mcp_runtime.cdp_door_host.dispatch      （单体内嵌：本地直调）
            +-- 否则 -> POST /mcp/admin/cdp/rpc（x-internal-token）      （拆分部署：转发）
                            |
                            v
                 mcp_runtime/cdp_door_host.dispatch
                     +-- list_clients(owner)            <- SiteServer + 本进程 driver
                     +-- run_js / open_tab / find_tab / set_default_tab / close_tab
                     +-- navigate / list_tabs / default_tab / browser_batch
                     +-- capture_start / wait_capture / capture_stop

- _pick：调用方给 client_id 就按它执行；没给就在 owner 授权集 ∩ 允许池里挑一台在线的，
  优先 prefer_client_id（账号绑定）。
- 端点鉴权走 AGENT_INTERNAL_TOKEN（与 /mcp/admin/runtime-state 同口径），不暴露到宿主机。
- 超时：CDP_DOOR_TIMEOUT（默认 30s）。scheduler 是单循环进程，浏览器调用必须短超时，
  否则会冻住整轮定时任务。

## 3. 错误语义（调用方据此决定是否回落）

| code | 含义 | 调用方行为 |
|---|---|---|
| no_available_browser | 授权范围内没有在线浏览器 | 可回落本地路径（zcode 回落本地求解器） |
| exec_failed | 有浏览器但执行失败 | 不回落，照实上抛（避免真实错误被换成「求解器没装」） |
| unavailable | MCP runtime 连不上 / 未配置地址 | list_clients 降级为空池；执行类照实上抛 |

p.list_clients() 刻意保持「不抛」的老语义（DB 不成就空、driver 空就全离线），所以连接层
问题在这里降级为空列表并打 warning，而不是让枚举 500。

## 4. 影响面

- 拆分部署下所有用浏览器门的渠道：zcode（验证码）、doubao / duckai_v2 / gemini_web /
  qwen_web（定时 keepalive）、gateway 里按请求跑 run_js 的网页渠道。
- 单体内嵌（不配 MCP_RUNTIME_URL）时 main 就是 MCP 宿主，走本地分支，行为不变。
- 未覆盖：main 内嵌但把 gateway/scheduler 拆成子进程的拓扑——此时 mcp_url() 为空，
  非宿主子进程没有回环入口。product compose 不受影响（显式配了 MCP_RUNTIME_URL）。

## 5. 验证

    pytest tests/test_cdp_door_cross_process.py -q     # 双模 / 错误码 / 选路 / token
    pytest tests/test_site_server.py tests/test_cdp_routing.py -q

上线后确认：

1. 管理端改「CDP 浏览器绑定 / 自动调度」-> 下一次 claim/keepalive 即生效（不再看进程本地缓存）；
2. 日志出现 [cdp-door-host] 才说明真的经 MCP 执行；
3. mcp-runtime 容器内可见 POST /mcp/admin/cdp/rpc 访问日志。
