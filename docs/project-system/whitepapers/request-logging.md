# 请求日志白皮书

## 背景

请求日志是排查路由、重试、渠道调用、耗时、token 和管理端展示问题的核心事实来源。过去相关规则分散在计划、spec、代码和聊天上下文中，导致“一个用户请求”和“多次渠道请求”的关系容易被误解。

## 问题

旧设计容易把请求关系表达成父子 ID 或前端拼接路径，维护者难以判断哪条记录是真实渠道调用，哪条记录只是用户请求视角。请求 ID、数据库 ID、重试路径、渠道尝试和详情展示之间缺少稳定说明。

## 原则

- 渠道请求必须逐条记录到现有请求日志表格。
- 请求日志表是请求观测的事实来源。
- 一次用户请求使用一个用户可见 request ID。
- 渠道尝试之间的关系通过后端真实记录表达，不由前端伪造。
- 详情页应显示请求路径，让用户能看懂每次渠道尝试。
- 请求日志展示必须能区分请求模型、实际模型、渠道、账号、状态、耗时和 token。
- 管理端账号测试失败时应输出脱敏诊断信息，包含客户端测试请求、渠道请求路径、渠道请求体、上游响应和状态码。

## 决策

- 渠道请求逐条写入日志表，而不是只记录最终成功或失败结果。
- **一个客户端请求 = 一条日志**：同账号重试与换候选/换账号重试不再单独成行，每轮真实上游调用的请求与返回都落在该行的 `channel_retry_attempts`（2026-12-18）。
- 请求路径应由后端保存的真实日志行或路径字段展开。
- 管理端详情页展示请求路径，不把请求关系只藏在原始 JSON 里。
- 请求统计和渠道调用统计不能混为一谈：用户请求数按用户请求口径统计，渠道调用按实际日志行或路径统计。
- **供应商请求体由出站收口兜底，不依赖每个渠道自觉调用回调**（2026-12-12）。

### 供应商请求体的采集口径（2026-12-12）

背景：框架只在 `providers/custom.py` 的标准出站路径里调 `record_router_request_body/headers/path`；
代码渠道（spec）自己出站，只有少数 spec 会主动调这些回调。没调的渠道在详情页「供应商请求体」整块为空——
用户实报「很多渠道请求部分没有请求体，渠道请求日志不全」。

口径：

1. **唯一收口**：`ProxyManager.request()` 是所有 provider 出站的必经点，在这里采集（`providers/outbound_log.py`）。
   采集只在该 attempt 调过 `reset_outbound_capture()` 后生效——四个渠道重试循环（chat / media / tts / embedding）
   在每次 attempt 开头调；模型列表、签到、OAuth 等非 attempt 出站不会进日志。
2. **渠道记录优先**：渠道自己 `record_router_request_body` 的值原样保留（可能已做签名/编码加工），
   只在缺失时用采集值补；`routing_detail.router_request_source` 标明 `channel` / `outbound`。
3. **三件套必须同源**：body / headers / path 取同一条出站请求（优先最后一条带正文的），
   不能拿刷新 token 的辅助 POST 顶替正文请求。
4. **完整链路**：`router_request_steps` 记录本次 attempt 的全部出站（method/path/status/头/body，
   最近 6 条、body 总量 48KB 上限，单条超过 32KB 标 `body_truncated`）；
   `channel_retry_attempts[].request_steps` 记录内层每轮的真实请求（不带 body，标 `body_in_main_log`）。
5. **安全**：headers 在采集时就用 `security.sanitize_header_value` 脱敏；body 与既有口径一致，
   ClickHouse payload writer 再按敏感键名遮一次。
6. **不经 ProxyManager 的两类渠道**：
   - 浏览器渠道（CDP）：请求在用户浏览器里由页面 JS 发出。框架在 `run_js` 门按脚本内容补一条
     （含 `fetch(`/`XMLHttpRequest` 才记，`via=browser`，body 记脚本原文）——读 localStorage 之类的不记。
   - WebSocket 渠道：facade 没有 `ws_connect`，spec 只能裸建连。这类 spec 在发用户消息处调
     `outbound_log.record_manual_step(method="WS", path=..., body=payload)` 即可（`via=ws`）。
7. **不做的事**：不逐个改 spec 补回调；不在 provider 层重复实现采集。

### 重试明细口径（2026-12-18）

背景：用户要求「重试只在请求明细保留返回，不要再做单独的一条」。

1. **单行**：`attempt_key`/`attempt_no` 在一个客户端请求内固定，内层同账号重试与外层换候选重试
   都只追加 `channel_retry_attempts`，不新增 `request_logs` 行，也不再中途 finalize。
2. **每轮一条**：明细的 `attempt_no` = 本请求内真实上游调用的单调序号；条目带
   `provider_name`/`account_username`/`model`/`status`/`upstream_status`/`error`/耗时。
3. **每轮返回**：`response_body`（失败轮取错误响应体，成功轮取该轮响应）+ `response_headers`；
   进 Postgres JSONB 前按 payload writer 口径遮凭据键、限长 8000 字符（超限标
   `response_truncated`/`response_chars`）。完整正文仍由主日志字段（ClickHouse）承载。
4. **请求骨架**：`request_steps` 仍不带正文（标 `body_in_main_log`），避免明细撑大主表。
5. **最终渠道身份**：finalize 同时更新 `provider_name`/`account_username`，单行日志的主表行
   按「最后一次真实上游调用」归档；`channel_retry_attempts` 保留全过程。

## 非目标

- 不把请求日志改成独立的全新观测系统。
- 不让前端通过猜测生成请求路径。
- 不把历史计划中的临时字段名自动提升为长期规则。

## Plans

- [`../plans/2026-06-01-project-documentation-system.md`](../plans/2026-06-01-project-documentation-system.md)
