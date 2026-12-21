# 网页版工具渠道（Web-Tool Channel）设计草案

> 状态：草案，待拍板（2026-12-11）
> 起因：利用 ChatGPT 网页版 / meoo 网页版这类「网页版能力」去做 Figma 等重工具的事，
> 把重工具放云端跑，本地只收结果；希望把它做成一种「渠道能力」。
>
> 文档依据：仓库内没有 `PLAN.md` / `WHITEPAPER.md` / `docs/RISK_REGISTER.local.md` /
> `docs/MISTAKES.local.md`（AGENTS.md 提到的四份都不存在）。本文的代码事实来自
> `providers/code_spec.py`、`specs/SPEC_GUIDE.md`、`docs/providers/code-channel.md`、
> `docs/cdp-door-cross-process.md`、`server/attachment_store.py`、`agent/tools.py`。

## 0. 结论

这个想法成立，而且大部分地基已经有了；**缺的不是「能不能驱动网页」，而是「渠道的输出物不是聊天」**。

- 网页版渠道已经跑通：`specs/channels/meoo2api.py`、`chatgpt_web_code_channel.py`、
  `gemini_web_code_channel.py` 都是「网页版 → 渠道」，但产物仍是 **chat completion**。
- 浏览器门已经常驻在渠道实例上：`p.run_js / p.cdp_route / p.open_tab / p.capture_*`
  （`docs/providers/code-channel.md` 场景 Q），spec 可以直接驱动 CDP。
- 真正缺的三件事：
  1. **渠道契约只有 chat**：没有「一次任务 → 一批产物」的出口；
  2. **Agent 侧没有入口**：`capability_call` 只路由 MCP 服务与 workflow，渠道方法外面调不到；
  3. **产物没有回传面**：聊天响应带不了大文件，必须落到已有的附件库并回签名 URL。

建议的落法：**复用代码渠道（spec）+ 新增能力钩子 + 新增任务/产物层 + 把渠道能力投影进
`capability_call`**。浏览器分两步走：先用现有 CDP 池验证契约，再把「专用云端浏览器」
做成第二阶段——那才是「重工具上云」的完整形态。

## 1. 需求拆的是两件事

| 动机 | 具体指什么 | 对能力的要求 |
|---|---|---|
| 用网页版的能力 | ChatGPT web 的 Agent/Deep Research/生图/文件、meoo web、Figma web 的导出与插件 | 能力要能表达「动作 + 输入 + 产物」，不是只有 prompt |
| 重工具上云 | 浏览器、渲染、大文件、长任务都在云端；客户端只收结果 | 任务要能异步跑、断线不丢、产物要能取 |

本质：**channel = 云端执行器 + 账号态 + 产物**，不是「模型对话」。所以不能硬塞进
`stream_chat` 的返回里，否则产物会以 base64 进上下文，既贵又容易截断。

## 2. 现状锚点（能直接复用的东西）

| 已有能力 | 位置 | 复用方式 |
|---|---|---|
| 代码渠道 spec（加载/下发/热更） | `providers/code_spec.py`、`providers/code_loader.py`、`script/deploy_spec.py` | 能力渠道仍然是一个 spec 类，沿用整套治理 |
| 账号/鉴权/授权步骤/签到 | `account_schema`、`init_auth`、`perform_action` | 云端账号登录态复用同一套 |
| 浏览器门（CDP） | `p.run_js / cdp_route / open_tab / capture_*` | 网页操作直接用，不新造浏览器层 |
| CDP 跨进程 | `docs/cdp-door-cross-process.md` | 拆分部署下 gateway/scheduler 也能驱动 |
| 附件库（存储 + 签名 URL + TTL） | `server/attachment_store.py`、`server/attachment_signing.py` | 大产物落这里，回 `attachment_id` + 下载 URL |
| 二进制落盘（不进上下文） | `agent/tool_spill.py`、`agent/tools.py::_spill_binary_dict` | 截图/文件类结果先落盘再回引用 |
| Agent 能力入口 | `agent/tools.py::_capability_call` | 扩展一个 `channel.` scope |
| 完成通知 | `user_platform/notify_dispatch.py` | 异步任务完成推给用户渠道 |
| 云端执行载体 | `specs/carriers/`（modelscope_studio / autoclaw_sandbox） | 第二阶段跑云端浏览器的宿主 |

先例：`meoo2api.py` 已经是「网页版 → 渠道」的完整实现（设备授权、项目 AK、签到、模型目录），
证明这条链路在框架里不是空想；它只是把出口停在 chat 上。

## 3. 缺口（为什么现在直接做不了）

1. **契约缺口**：spec 钩子全是聊天语义（`stream_chat` / `non_stream_chat` / `parse_chunk`），
   没有「执行一个动作」的位置。
2. **入口缺口**：渠道是「模型网关」的一部分，Agent 只能经 `capability_call` 调 MCP 服务；
   渠道能力没有投影，等于只有管理端能点。
3. **产物缺口**：chat 响应是文本流；把 PNG/PDF/设计稿塞进去会爆 body、爆上下文，
   也拿不到可长期访问的链接。
4. **运行缺口**：现在的 CDP 池是**用户自己的 Chrome**（扩展接入）。用户关机/关浏览器，
   任务就断——这不叫「云端」。
5. **计量缺口**：网页任务按「次/时长/产物」计，和 token 计费不是一套口径。

## 4. 设计

### 4.1 三层概念

- **渠道（channel）**：一个上游网页应用 + 账号池 + 浏览器绑定 + 授权范围。
- **能力（capability）**：渠道声明的一个动作，例如 `figma.export_frame`、
  `chatgpt.generate_image`、`meoo.build_app`；带输入 schema、产物类型、超时、是否危险。
- **任务（task）**：一次能力调用，有 `task_id`、状态机、事件流、产物列表、审计记录。

### 4.2 spec 侧契约（新增钩子，不动聊天钩子）

```python
class FigmaWebChannel:
    """网页版工具渠道：一个渠道可以同时是模型渠道，也可以只是工具渠道。"""

    CHANNEL_KIND = "tool"          # 缺省 model；tool 渠道可以没有模型
    CAPABILITIES = [
        {
            "id": "export_frame",
            "label": "导出画板",
            "summary": "把指定 Figma 画板导出为 PNG/PDF 并返回下载链接",
            "input_schema": {       # JSON Schema，前端可直接渲染表单
                "type": "object",
                "properties": {
                    "file_key": {"type": "string"},
                    "node_id": {"type": "string"},
                    "format": {"type": "string", "enum": ["png", "pdf", "svg"]},
                },
                "required": ["file_key", "node_id"],
            },
            "output": "artifact",   # artifact | json | text
            "mode": "sync",         # sync | async
            "timeout_seconds": 300,
            "dangerous": False,     # True 走审批卡
            "idempotent": True,
        },
    ]

    @staticmethod
    async def init_auth(p, is_check=False): ...
    @staticmethod
    async def run_capability(p, capability_id, params, ctx):
        """执行一次能力，yield 事件；框架负责落任务、存产物、推状态。"""
        cid = await p.cdp_route()
        tab = await p.open_tab(cid, "https://www.figma.com/file/...")
        ...
        yield {"type": "progress", "text": "已打开文件"}
        yield {"type": "artifact", "path": "/tmp/frame.png",
               "name": "frame.png", "mime": "image/png", "persist": True}
        yield {"type": "result", "data": {"frames": 1}}
```

事件协议（框架侧统一处理，spec 不用关心存储）：

| type | 字段 | 框架行为 |
|---|---|---|
| `progress` | `text`, `percent?` | 写任务事件表，SSE 推给前端/Agent |
| `artifact` | `path` 或 `bytes`, `name`, `mime`, `persist` | `register_attachment` 落库，回 `attachment_id` + 签名 URL |
| `result` | `data` (JSON) | 作为任务结果，随状态一起返回 |
| `error` | `code`, `message`, `retryable` | 任务失败，按 code 分类（登录失效/浏览器离线/上游改版/超时） |

### 4.3 框架侧

- **新模块 `providers/tool_capability.py`**：能力注册/发现、任务状态机、并发锁
  （按账号 + 按浏览器，防同一 tab 互相踩）、超时与取消、事件总线。
- **任务表 `channel_tasks`**（PG）：`id / provider / account / capability / params(脱敏) /
  status / artifacts / error / created_at / started_at / finished_at / owner`。
  状态机：`queued → running → succeeded | failed | canceled | timeout`。
- **产物**：统一走 `register_attachment(persist=True, owner_user_id=...)`，
  返回 `attachment_id` + `sign_attachment_url`；Agent 只拿引用，不拿 base64。
- **观测**：复用请求日志，`request_id = task_id`；记录排队/执行/下载/入库四段耗时。
  失败原因必须区分「浏览器在线」与「页面真的可用」——这是已经踩过的坑
  （NPS 工具曾把两者混成一个绿灯）。
- **审批**：`dangerous=True` 的能力走审批卡，参考 `agent/workflow_approval.py` 的预扫模式。
- **计量**：`task_count + duration` 单独记账，不混 token 计费；支持 `UNMETERED`。

### 4.4 Agent 侧入口

两个方案，建议先 A：

| 方案 | 形态 | 优点 | 代价 |
|---|---|---|---|
| A. 扩 `capability_call` | `channel.<provider>.<capability>` | 复用现有调用面、授权、SOP、错误口径 | 需在 `_capability_index` 增加一类能力 |
| B. 新 builtin MCP 服务 | `web-tool.<capability>`，动态 schema | 外部编辑器也能接（`/mcp/web-tool/sse`） | 能力是动态的，schema 生成与授权更复杂 |

调用形态（A）：

```python
capability_call(
    name="channel.figma_web.export_frame",
    args={"file_key": "...", "node_id": "1:2", "format": "png"},
)
# → {"task_id": "...", "status": "succeeded",
#    "artifacts": [{"attachment_id": 123, "name": "frame.png",
#                   "download_url": "/agent/attachments/123/content?exp=...&sig=..."}]}
```

长任务：能力声明 `mode="async"`，调用立即返回 `task_id`，Agent 用
`channel.task_status` 轮询，或由框架在完成时经 `notify_dispatch` 推送。
不要把「所有调用都同步等 10 分钟」做成默认，会占死 Agent 的回合。

### 4.5 云端浏览器（第二阶段，决定这套东西是否真的「上云」）

- 现状：CDP 池 = 用户自己的 Chrome（扩展接入），`p.cdp_route()` 选的是它。
- 目标：在 **execution 节点** 上跑专用 Chrome（headless 或虚拟屏）+ 同一个 MV3 扩展 →
  注册成 CDP client（`client_id` 带 `cloud:` 标签）→ 渠道账号绑定这台，
  `p.cdp_route()` 自然选到，浏览器门协议完全不用改。
- 新增：节点侧浏览器运行时包（启动/守护/多账号 profile 隔离/登录态持久化/截图回传）、
  健康上报（心跳 + 页面级探活，不能只看进程）。
- 备选（不推荐）：服务端容器里跑 Playwright。会分裂出第二套浏览器治理——
  tab 托管、抓包、授权、扩展能力全对不上，已有的 CDP 门等于白做。

### 4.6 典型链路（Figma 例子）

1. Agent 收到「把这版设计稿导出成 PNG，给我链接」。
2. `capability_call(channel.figma_web.export_frame, {...})`。
3. 框架选账号 → `p.cdp_route()` 选浏览器 → `open_tab(figma.com/file/...)` →
   `run_js` 触发导出/等下载 → `capture_*` 抓产物。
4. 下载到临时文件 → `register_attachment(persist=True)` → 回 `attachment_id` + 签名 URL。
5. Agent 回复下载链接；任务表留审计（谁、哪个账号、哪台浏览器、多久、多大）。

## 5. 关键判断（需要拍板）

| 问题 | 选项 | 建议 |
|---|---|---|
| 渠道类型 | 复用 code channel / 新 entity | **复用 code channel**，加 `CHANNEL_KIND` + `CAPABILITIES` + `run_capability` |
| 产物投递 | base64 / 附件库 / 对象存储直链 | **附件库**（已有签名、TTL、认领、清理） |
| 调用形态 | 全同步 / start+poll | 能力声明 `mode`，默认 sync，长任务 async |
| 浏览器 | 用户 Chrome / 云端节点 / 服务端 Playwright | 先用户 Chrome 验证契约，再云端节点；不做 Playwright |
| 计费 | token / 任务 / 免费 | 任务 + 时长，独立计量 |
| 权限 | 渠道级 / 能力级 | 能力级；危险能力单独审批 |
| 能力市场 | 是否随渠道模板分发 | 先不做，能力声明跟在 spec 里 |

## 6. 风险

- **ToS / 封号**：网页版自动化普遍违反服务条款；账号要隔离、限速、可替换，别拿主账号试。
- **脆**：上游改版即失效。每个能力要有选择器/接口的探测与自愈（参考 magpie 巡检的做法）。
- **登录态**：Cookie 过期、验证码、2FA 都需要人工介入通道；产品化要设计通知，而不是静默失败。
- **数据安全**：云端浏览器里是真实账号，产物可能含敏感数据；附件 TTL、owner 认领、下载权限要按最小可见。
- **不接管用户浏览器**：已有硬约束（不移动指针、不抢焦点）。云端浏览器必须是独立 profile，
  不能把用户日常 Chrome 当执行器。
- **成本**：云端浏览器常驻很贵；按需启停 + 闲置回收，别一上来做池化。
- **静默失败**：必须把「浏览器在线 / 页面可用 / 能力成功」分成三个信号，不能一个绿灯糊过去。

## 7. 分期

| 阶段 | 内容 | 验证什么 |
|---|---|---|
| P0（1–2 天） | spec 里加 `run_capability`，做一个真实能力（Figma 导出 或 ChatGPT web 生图），先用现有 CDP 池，产物直接落工作区文件 | 网页版能力是否值得做成渠道 |
| P1（约 1 周） | 能力注册 + 任务状态机 + 附件库 + `capability_call(channel.*)` + 审批 + 审计 | 闭环能不能被 Agent 稳定调用 |
| P2（2–3 周） | 云端浏览器运行时（节点侧 Chrome + 扩展 + profile 隔离 + 健康心跳） | 是否真的「重工具上云」 |
| P3 | 能力随渠道模板分发、SOP 自动沉淀、失败自愈巡检 | 规模化 |

## 8. 不做（先划边界）

- 不做通用 RPA 录制器（网页操作仍由 spec 手写，可控）。
- 不做跨渠道能力编排（需要编排就交给已有 workflow）。
- 不做「所有网页应用自动变渠道」（先做 1–2 个真实能力，证明模式）。
- 不在 P0/P1 做云端浏览器池（先验证价值，再投基础设施）。

## 9. 待确认

1. 第一个要落地的网页工具/能力是哪个：Figma 导出？ChatGPT web 生图/文件？meoo 建应用？
2. 产物以文件为主，还是也要链接/结构化数据？
3. 云端浏览器的宿主：已有 execution 节点，还是先在你自己的 Chrome 上验证？
4. 这类任务是否计入用户账单？按次还是按时长？
5. 是否允许「危险能力」（删除/发布/发消息）走审批，还是先只做只读/导出类？
