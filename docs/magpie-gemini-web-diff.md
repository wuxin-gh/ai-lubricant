# magpie-gemini-web vs 本方 gemini-web 渠道：差异与处理口径

> 2026-12-12 核对。对象：<https://github.com/BUKOWSKIREAL/magpie-gemini-web>（npm `magpie-gemini-web` **0.21.1**，2026-12-10 发布）。
> 我方现状：`specs/channels/gemini_web_code_channel.py`（1719 行，基线来自官方 registry 里
> `@magpie-community/opencode-gemini-web-auth` 0.1.0 的 `packages/gemini-web`，2026-11-28 快照）。

## 0. 结论先行

1. **这仓库不是我们移植过的那条线。** 官方 registry（`magpie-community/plugins`）里的
   「Gemini 网页版」仍是 `@magpie-community/opencode-gemini-web-auth`（v0.1.0，纯文本、直接打
   `StreamGenerate`）；这个仓库是**独立 npm 包** `magpie-gemini-web`（0.21.1，276 stars），
   架构已经变成「插件壳 + 本机 Go 后端」。
2. **真正干「转文本 + 打 StreamGenerate」的代码不在这仓库里**，在它托管的两条 Go 后端：
   `gemini-web2api-go`（pinned `4.34.1-magpie.1`）和 `AIStudio2API`（`studio`）。这仓库里
   的 `index.mjs`/`lib/*` 只做 OpenAI 兼容转发 + 后处理 + 后端生命周期/账号管理。
3. **文本折叠协议已经换代**：我们跟的还是 0.1.0 的 `<tool_call>` + `[user]/[assistant]/
   [tool result of x]`；上游现在是```tool_call``` 三反引号围栏 + `[System instruction]/
   [Assistant]/[Tool result for x]` + 一大段“抗漂移”的尾部锚定/few-shot/工具结果压缩。
4. **我方落后的是「行为面」不是「协议面」**：模型目录（4 Hydrogen/Carbon/Neon + thinking 孪生 +
   媒体模型）、图片/附件输入、引用标记剥离、迟到思考丢弃、额度卡片、付费号防挂槽位、
   OSID/账号索引、代理池。这些大多能在我们现有单文件 spec 里补齐，不需要改成 Go sidecar。

---

## 1. 仓库解剖（它到底怎么处理）

| 层 | 文件 | 职责 |
|---|---|---|
| 插件入口 | `index.mjs` | 两个 provider：`gemini-web`、`ai-studio`；登录流（粘贴 cookie → 装后端 → 导账号） |
| OpenAI 转发 | `lib/backend.mjs` | 只允许 `/chat/completions` 与 `/models`；注入 Bearer key 转发给本地后端；模型目录/thinking 孪生映射 |
| SSE 后处理 | `lib/cite.mjs` | 剥离 `[cite: n]`/`[cite_start]`；丢弃「正文之后才到的思考」 |
| 后端管理 | `lib/native.mjs` | 从 GitHub Release 下载平台二进制、SHA-256 校验、启动/停止/锁/自动更新回滚、数据目录 `~/.local/share/magpie-gemini-web` |
| 额度卡片 | `lib/usage.mjs` | 读 `gemini.google.com/usage` 的 GraphQL（5 小时 + 每周两池），页面 `data-bg3-relay-preload` 兜底 |
| AI Studio | `lib/studio.mjs` | `ai-studio` provider：原生 Function Calling、Deep Research、Nano Banana 出图、成本估算 |
| 真协议 | 不在本仓 | `gemini-web2api-go`（`/internal/app/`：`gemini.go`/`messages.go`/`upload.go`/`conversation.go` 等） |

关键事实：`lib/backend-release.json` 钉死 `gemini-web2api-go` 为 `4.34.1-magpie.1`（上游
commit `579d5d6`，patch SHA `aa3c17bc…`，六平台二进制各自 SHA-256）。默认端口
`http://127.0.0.1:8083/v1`（gemini-web）、`http://127.0.0.1:2048/v1`（ai-studio）。

---

## 2. 「转文本协议」逐项对照

上游 Go 后端的 `buildPrompt`（`gemini-web2api-go/internal/app/messages.go:69`）vs 我方
`_flatten_request`（`specs/channels/gemini_web_code_channel.py:813`）。

| 环节 | 上游（v4.34.1 Go） | 我方（0.1.0 系） | 差异性质 |
|---|---|---|---|
| system 前缀 | `[System instruction]: <content>` | `# Instructions from the client\n\n<content>` | 措辞不同，语义等价 |
| 工具定义 | 一条系统指令内放**紧凑 JSON 数组** `[{"name","description","parameters"}]`（省体积） | 每个工具一段 markdown `## name` + 全文 JSON Schema | 格式不同；上游省 token |
| tool_choice=none | 工具不进 prompt | 同 | 一致 |
| tool_choice=required / 指定名 | 「You MUST call … and nothing else — do not answer yourself, even if you know the answer.」+ 只放进指定工具 | 「must call at least one / must call X」 | 上游更硬，防模型“能答就不调工具” |
| user 轮 | 无标签（`content` 原样） | `[user]\n<content>` | 不同 |
| assistant 轮 | `[Assistant]: <text>` + ```tool_call {...}``` | `[assistant]\n<text>` + `<tool_call>{...}</tool_call>` | 围栏字符不同 |
| tool 结果 | `[Tool result for <name>]: <text>` | `[tool result of <name>]\n<text>` | 标签不同 |
| 工具结果压缩 | **有**：`formatToolResult`（messages.go:252）识别 Codex 包装的 `Output:` / `exit 0`，压成 `✅ 命令成功（exit 0）…无输出是正常的，不要重跑`，防弱模型 exit 0 无输出 → 反复重跑（26→27 命令不收敛实例） | 无，原样塞回 | **关键行为缺失** |
| 尾部锚定 | 有工具时在 prompt **末尾**追加「highest priority」系统指令 + 一段 few-shot，强调 `ONE block, not more than one, do not add prose, stop when done` | 只有开头一段 `_TOOL_INSTRUCTION`，无尾部锚定、无 few-shot | **关键行为缺失**（上游实测：agentic 客户端 40KB developer 提示会冲掉顶部指令 → 模型“已读乱回”；只加规则 0/4，加 few-shot 3-4/4） |
| 围栏解析 | `parseToolCalls`（messages.go:438）：容忍 inline 围栏、坏 JSON 先 `repairToolJSON`（把围栏内外 `[cite:…]` 剔掉再修）再严格解析；解析不出的块从正文去掉并记 dropped；只有坏围栏时报错带字节偏移 | 我方 `_parse_reply` + `{"tool_calls"}` 信封兜底；**只转发本次声明过的工具名，未知名整块丢弃** | 各有取舍：我方“不转发幻觉工具”更严；上游“repair cite 进 JSON”是新增坑 |
| 流式工具调用 | `toolFenceGate`（messages.go:303）：只发“确定不在围栏里”的正文，围栏内扣住，收尾统一转 tool_calls | 我方同样 hold 未完成信封 | 思路一致 |
| 超长判据 | **按 UTF-8 字节**（实测阈值约 129,950 字节），`PromptTooLongError` → `context_length_exceeded`；有 cookie 时超长转 `message.txt` 文本附件 | `MAX_PROMPT_CHARS = 600_000` **字符**，超了就 400 | **口径不同** |
| 代码运行产物 | 后端 `cleanGeminiText` + `trimUnstableTrailingLink` | 我方 `_clean_artifacts` 剥 ```python?code_reference``` | 相近 |

> 判断：“转文本协议”两处的**替换格式**（围栏字符、标签、工具结果压缩、尾部锚定/few-shot）是
> 纯 Python 可搬、价值又最高的部分。其余（字节上限换算口径）也应在对齐时一并改。

---

## 3. 模型目录与 wire 槽位（我方已过期）

上游 Go `Models` 表（gemini.go:152）是**硬编码 hex+mode 表**，不是实读 `otAQ7b`；且把
`batchexecute?rpcids=otAQ7b` 当“存在性”校验（gemini.go:148 注释：服务端清单里没有的别名
一律删除）。对照我方 `_STATIC_MODELS`（gemini_web_code_channel.py:153，只有 3 条）：

| 模型 | 上游（登录） | 上游（匿名） | 我方 |
|---|---|---|---|
| `gemini-3.6-flash` | 4 Hydrogen（hex `fbb127…`, mode 1） | 网页 Auto（mode 6，按问题在 4 Hydrogen / 3.5 Flash-Lite 之间挑） | 有（mode 1，匿名也 mode 1） |
| `gemini-3.5-flash-lite` | 免费号回 4 Hydrogen；匿名 mode 1 = 3.5 Flash-Lite | mode 1 | 无 |
| `gemini-3.1-pro` | **4 Neon 别名**（mode 3，付费/Ultra） | 不暴露 | 有（mode 3，当成独立模型） |
| `gemini-4-hydrogen` / `-thinking` | 4 Hydrogen（mode 1），`-thinking` = inner[80]=2 | 不暴露 | 无 |
| `gemini-4-carbon`（旧名 4 Argon） | mode 8，付费/Ultra；`-thinking` 现因 49=40 关 High 按普通档回答 | 不暴露 | 只有 4 Carbon 的 header 槽位，无模型行 |
| `gemini-4-neon`（3.1 Pro 后继） | mode 3，付费/Ultra | 不暴露 | 无 |
| `gemini-4-argon-thinking-medium` | think wire=4（中档，服务端内部思考、不吐 reasoning） | — | 无 |
| 媒体 `gemini-image/music/video/canvas` | inner[49]=tool → hNvQHb 取产物 | 不暴露 | 无 |
| `gemini-auto` | 已删除（服务端无条目） | 已删除 | **我方仍提供**（静态兜底） |

wire 槽位差异（gemini.go:801 vs 我方 `_inner_request`/`_generate_headers`）：
- `inner[79]`=mode、`inner[80]`=think（1 普通 / 2 高 / 4 中）、`inner[96]`=是否有思考档。
  我方只发模型选择头，没有 think 档。
- **付费号防挂 `inner[49]=40`**（`applyNoHangSlots`, gemini.go:253）：mode 8（Carbon）一律补；
  付费号 mode 1/6 普通档补（思考档不补）；mode 3（Neon）登录态一律补。我方只有 4 Carbon（mode 8）
  的 `CARBON_SLOTS`，**缺付费 Hydrogen/Auto/Neon 防挂**，且没有 tier 探测（上游用 `jSf9Qc`
  档位判断是否付费，查不到当免费处理）。
- 临时对话 `inner[45]=1`：上游 `temporaryChatFor` 在“视频/音乐生成”时**不发**（产物下载链在
  会话历史 `hNvQHb` 里，临时对话只回空壳）；且 49=40 会让临时对话失效。我方一律 `inner[45]=1`
  （我们无视频/音乐，无此坑）。

---

## 4. 其余能力差异（行为面）

| 能力 | 上游 | 我方 | 结论 |
|---|---|---|---|
| 图片输入 | 支持（附件上传，最多 10 个；超长 prompt 占 1 个 `message.txt` 槽；`fitGeminiWebImages` 去重/占位裁剪；需登录） | `_part_text` 替换为 `[image omitted: only text reaches this model]` | **完全缺失** |
| 引用标记 | 上行修 JSON 前剔、下行 SSE 逐帧跨帧剥（cite.mjs） | 无 | 缺失 |
| 迟到思考 | `dropLateReasoning` 丢正文之后的思考，避免客户端折叠 | 无 | 缺失 |
| `<Steps>` 渲染 | v4.34.1 把 `<Steps>` 按步骤渲染 | 无 | 缺失 |
| 额度卡片 | GraphQL 持久化查询 + 页面兜底，5h/每周两池 | 无；框架有 `sync_quota` action 可显示文本额度 | 可补（口径不同） |
| 账号索引 /u/N | `authuser` + `X-Goog-AuthUser` + 多账号池 | 无 authuser | 可补 |
| OSID 校验 | v4.31.1 起缺 `OSID` 会 302 登录页；一键登录拒绝 | `_has_session_cookies` 只看 1PSID/1PSIDTS | **坑** |
| 代理池 | 后端自管池 + 账号↔出口绑定 + 熔断 | 单 `p.proxy` | 不搬 |
| 多账号调度 | 后端选号、坏号轮换、strict_model 判静默降级 | 框架账号隔离 | 不搬 |
| 心跳/看门狗 | 60s 心跳熬排队；180s 连续无数据才弃；已输出不重试 | 我方超时 + 浏览器轮询窗较短 | 部分可搬 |
| 生成媒体 | 图片/音乐/视频/Canvas | 无 | 不搬 |
| AI Studio provider | 原生 Function Calling、Deep Research、成本估算、image model | 无 | 另一条渠道，不搬 |

---

## 5. 处理建议

### A. 值得搬、且单文件可做（建议先做）
1. **文本协议换代**：围栏改 ```tool_call```、标签改 `[System instruction]/[Assistant]/
   [Tool result for]`、加尾部锚定命令 + few-shot、加 `formatToolResult` 的 exit 0 压缩。
   - 冲突点：我方「只转发声明过的工具名、未知名丢弃」更严，应保留；上游没有这层。
2. **超长判据改字节口径**：`MAX_PROMPT_CHARS` 换成字节预算（上游 128000 默认，实测 129,950 墙），
   超限按有无 cookie 回不同文案。
3. **模型目录更新**：静态表换上游 `Models` 表，删 `gemini-auto`，补 4 Hydrogen/Carbon/Neon 与
   thinking 孪生；`otAQ7b` 仍实读覆盖。
   - ⚠️ 冲突点：我方「fetch_models 失败只许报错、禁止静态兜底」口径已定，真机读不到就报错，不臆造。
4. **付费号防挂**：补 `inner[49]=40` 对 mode 8/mode 3 恒补；付费 mode1/6 待档位探测（`jSf9Qc`）。
5. **引用/迟到思考/Steps**：`strip_cites` + `dropLateReasoning` 移植；`<Steps>` 真机观察到再补。
6. **OSID 校验**：登录/收割时校验 cookie 含 `OSID`，缺了提示重摘。

### B. 中等成本、需框架配合
- 图片输入：`image_url` 走附件上传（ref 形状见 gemini.go:801 抓包注释），引用到 `inner[0]` refs；
  失败退回现有占位文本。
- 额度读取：`perform_action("sync_quota")` 读 `usage` GraphQL 两池，账户行 `format: value` 显示。

### C. 不建议搬
- Go sidecar、二进制自动下载/更新/SHA、代理池熔断、账号池调度、AI Studio 双 provider。
  引入常驻本地后端进程与端口管理违反当前「单文件 spec + CDP 浏览器 + 本地直连」归档；
  除非同时要做 Gemini 出图/AI Studio 渠道。

---

## 6. 风险与验证

- **协议换代必须真机验证**：上游经历过「已读乱回」「免费/付费号静默降级」「49=40 关思考档」等
  大量实测反例；换格式后必须真机跑通：工具调用必达、无循环重跑（写文件→exit 0→停）、长 prompt
  不丢最新一句、引用标记不打断 tool JSON。
- **模型目录 gating**：没 cookie 时绝不暴露 Hydrogen/Carbon/Neon/thinking/media（否则静默降级
  成 3.5 Flash-Lite 还给“成功”）。
- **tier 探测未实现前**：mode1/6 的 49=40 不要无脑补（免费号补了会让临时对话失效、匿名补了
  0.2s 空响应）。

## 7. 待确认
- 我方平台是否已有「额度窗口」show 5h/每周的另一条路（非 `sync_quota` 文本）——未查全。
- 上游 `Models` 表 hex/模式随 Google 改版变动，本次基准 `4.34.1-magpie.1`（Go commit `579d5d6`），
  port 前应以 npm `magpie-gemini-web@latest` 对应 binary 版本再核一次。


---

## 8. 落地记录（2026-12-12 本次已做完）

改的是 `specs/channels/gemini_web_code_channel.py`（1719 → 约 2400 行）与
`specs/channels/tests/test_gemini_web_code_channel_spec.py`（67 → 90 条）。

| 第 5 节条目 | 状态 |
|---|---|
| A1 文本协议换代（围栏 / 标签 / 尾部锚定 / few-shot / exit 0 压缩） | ✅ 已做 |
| A2 超长判据改 UTF-8 字节 | ✅ 已做（128000） |
| A3 模型目录更新（删 gemini-auto，补 Hydrogen/Carbon/Neon + thinking 孪生） | ✅ 已做 |
| A4 付费号防挂 inner[49]=40 | ✅ 部分（mode 3/8 恒补；付费 mode1/6 要档位探测，未做） |
| A5 引用标记剥离 / 迟到思考丢弃 | ✅ 已做（`<Steps>` 渲染未做，无真机观察） |
| A6 OSID 校验提示 | ✅ 已做（只在报错文案里，未硬拦） |
| B1 图片输入（附件上传） | ✅ 已做（本地 HTTP 路径） |
| B2 额度（sync_quota 读 5h/每周） | ✅ 已做 |
| C 不建议搬的部分 | 未动 |

**顺带修掉的既有违规**：`fetch_models` 失败时回静态目录（违反 2026-12-07 的「失败只许
报错、禁止静态兜底」），现改为写 `p._last_fetch_models_error` + 返回空表。

**仍然没做的（有意）**：
- `message.txt` 超长文本附件（超限仍明确报错，不静默截断）；
- 付费号 mode 1/6 的 `inner[49]=40`（需要 `jSf9Qc` 档位探测；无脑补会让免费号临时对话失效）；
- 媒体生成（图片/音乐/视频/Canvas）、AI Studio 双 provider、Go sidecar、代理池、账号池调度；
- `<Steps>` 渲染、`strict_model` 的强制拦截（上游默认也是关的，本 spec 只记 warning）。

**验证口径**：90 条离线测试全绿；`script/spec_capability_audit.py`（gemini-web 1 缺项 =
不声明签到，属正常）与 `script/spec_security_scan.py` 通过。**全部未真机验证**，风险与待验
点见 §6 与 `docs/magpie-alignment.md` §4.34。

