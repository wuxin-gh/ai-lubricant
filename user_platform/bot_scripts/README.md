# 微信群 Bot 主脚本（系统脚本 v1）

Rhino-JS 脚本，跑在 device-control App 的无障碍脚本运行时上，把微信 UI 变成 bot 通道。
服务端（`user_platform/bots` 框架 + `wechat_a11y` 通道）通过 `script_deploy`/`script_start`
把它部署到绑定的 Android 设备并拉起；脚本自带设备链路 WS，直连服务端跑业务。

## 文件

- `wechat_group_bot.js` — 脚本本体（deploy 时以 `source_b64` 内联下发）
- `wechat_group_bot.manifest.json` — 清单（deploy 时随 manifest 参数下发，`id` 必须与 `script_id` 一致）

## 设备链路协议

服务端端点：`GET /api/v1/users/bots/wechat_a11y/link?token=<bot_token>`（WebSocket）。

| 方向 | 帧 | 说明 |
|---|---|---|
| 脚本→服务端 | `{"type":"hello"}` | 连接后第一帧 |
| 脚本→服务端 | `{"type":"status","state":"running"}` | 状态上报（可选） |
| 脚本→服务端 | `{"type":"inbound","peer":"<群名>","text":"<发送者>: <消息>"}` | 入站消息 |
| 脚本→服务端 | `{"type":"ack","id":"<send.id>","ok":true\|false,"error":"..."}` | 出站发送回执 |
| 服务端→脚本 | `{"type":"config","params":{...}}` | 连接后下发/热更参数（覆盖 start args.params） |
| 服务端→脚本 | `{"type":"send","id":"<唯一id>","peer":"<群名>","text":"<文本>"}` | 出站发送指令 |

断线重连：指数退避 1s→60s；断连期间**暂停扫描**（扫到的消息无法上报，先不扫）。
@mention 保留在 `text` 原文里不上报时剔除——让 agent 看到">@谁"的上下文。

## 桥接 API 假设（与 device-control 实现核对过）

- `dc.args()` → **JSON 字符串**（不是全局 args 对象）；`dc.log/now/sleep`
- `dc.serverUrl()` → **字符串**：设备已配对时返回纯 origin（`ws://` 或 `wss://` 开头，不含路径），未配对返回空串（app 端并行实现，函数名/语义钉死）
- `dc.screen.state()` → `{"screen":{w,h,density,orientation},"tree":"<CompactTreeFormatter TSV>"}`
- `dc.action.tap/tapNode/swipe/typeText/setText/pressKey/back/home`；`setText` 走节点 action，不依赖 IME
- `dc.action.showKeyboard() → bool`（**新桥接，app 并行实现**）：恢复 showMode AUTO+点聚焦框+等 IME 窗口，返回是否真的唤起系统键盘；旧 app 无此函数 → 脚本按 `show_keyboard=false` 忽略
- `dc.action.paste(text) → bool`（**新桥接，app 并行实现**）：写剪贴板+对聚焦/指定节点 ACTION_PASTE+校验；旧 app 无此函数 → `paste` 通道报「bridge not available」走回退
- `dc.app.open(pkg)`（阻塞等前台，失败抛异常）、`dc.app.foreground()` → `{"package":...}`
- `dc.net.wsConnect(url, headers) → id`；`wsSend(id, text) → bool`；`wsPoll(id, ms) → null | {"msg":...} | {"closed":true,"code":N}`；`wsClose(id)`——**id 型句柄**，不是对象
- `dc.events.poll(ms)` → JSON 数组串或 null（本脚本 v1 未用，纯轮询）

## 启动参数（script_start.args）

```json
{
  "server_url": "ws://host[:port]",
  "bot_token": "<bot token>",
  "params": {
    "groups": ["群名A", "群名B"],
    "trigger": "mention",
    "bot_name": "小助手",
    "poll_interval_ms": 1500,
    "send_rate_limit_ms": 1500,
    "full_scan_interval_ms": 120000,
    "input_mode": "auto",
    "show_keyboard": false
  }
}
```

- **连接地址（`server_url` 可选）**：优先级 `args.server_url`（非空 = 显式覆盖）→ `dc.serverUrl()`
  （设备侧现成 origin，未配对为空串）。拼接前统一规范化：去尾斜杠、`http://`→`ws://`、
  `https://`→`wss://`，已是 ws/wss 不动；两者都空才干净退出。服务端一般不再配置地址，
  环境变量 `AI_LUBRICANT_A11Y_SERVER_URL` 只作服务端侧覆盖（下发到 `args.server_url`）
- `groups` 空 = 只处理**有未读角标**的群；非空 = 额外按 `full_scan_interval_ms` 全量轮巡（兜静音群无角标）
- `trigger`：`mention` 只转发含 `@bot_name` 的消息；`all` 全部
- **`input_mode`（默认 `auto`）**：输入通道策略。
  `auto` = `settext → paste → ime` 三级回退；`settext` / `paste` 单通道（失败可回退 `ime`，日志说明）；
  `ime` 单通道。每个通道都做**回显校验**（输入框里看到文本前缀才算成功）——
  微信部分输入框接受 ACTION_SET_TEXT 但界面不回显，不校验会把假成功当成功
- **`show_keyboard`（bool，默认 `false`）**：每个输入动作前先调 `dc.action.showKeyboard()`
  唤起系统键盘，日志记录是否真的起来；旧 app 无该桥接函数时自动忽略（兼容）
- **boot 续跑传空 args**（`ScriptRuntimeManager.autostartInstalled` 用空 JsonObject start）：
  此时脚本打日志后**干净退出**（status=exited），服务端对账层连接后带 args 重新 start

## 去重策略（两级）

1. **快照后缀比对**：每群保存上次可见消息的指纹序列（`sender|text#出现序号`），本轮从末尾
   向前回溯，直到命中上一快照——滚动窗口整体位移时不会漏报/重报
2. **近期指纹 TTL**（10 分钟，每群 300 条 LRU）：兜「窗口被整体替换导致回溯 miss」的重复上报

首访基线：优先找「以下为新消息」分隔线，分隔线之后的才上报；否则按列表未读角标数取最后
N 条；都没有则全部当已读（不回历史消息）。

## 已知限制（v1）

- 屏幕树单节点文本 **100 字符截断**（`...truncated`）——超长消息只能拿到截断文本
- 纯文本：图片/语音/文件在树里无文本，当前直接跳过（不上报占位符）
- 自识别靠**右对齐启发式**（气泡 left > 40% 屏宽 = 自己的消息）+ 120s 近期发送文本回声过滤
- 发送者昵称识别靠「短文本紧贴下一条消息上方」启发式，同发送者连发短消息时可能错挂昵称

## 真机校准清单（上线前必测）

1. **消息气泡结构**：微信 8.x 各版本里，发送者昵称与消息体是否为独立 TextView、父层级关系；
   `contentDescription` 是否带「发送者: 消息」全文（如有，`nodeText` 的 desc 回退已覆盖）
2. **发送按钮**：输入非空后「发送」节点是 text 还是 desc、是否 clickable；`tapNode` 失败时
   坐标兜底是否命中
3. **未读角标**：数字角标的 res_id/位置（脚本假设 left > 70% 屏宽的 1-3 位数字）；**静音群**
   红点是否在树里完全不可见（是 → 只能靠 `full_scan_interval_ms` 轮巡）
4. **@mention 文本格式**：`@小助手` 与消息文本之间是空格拼接还是两个节点
5. **滚动行为**：会话列表 `swipe` 步进是否触发加载更多；聊天页回溯窗口多大
6. **搜索链路**：搜索结果行是否可点击、是否先落群资料页（脚本已带「发消息」二跳）
7. **风控**：发送频率上限实测（`send_rate_limit_ms` 起步 1500ms，观察是否有「操作频繁」提示）；
   长时间驻留+自动操作是否触发安全提醒
8. **`app.open` 后台拉起**：ROM 的后台弹出权限（脚本依赖 `ensureForeground`，失败会跳过扫描）
9. **未配对设备**：`dc.serverUrl()` 返回空串 → 脚本打日志后干净退出（status=exited）；先完成设备
   配对，服务端对账后重新 start 即恢复（`args.server_url` 显式覆盖时不受影响）
10. **目标微信版本对各输入通道的接受度**：分别用 `input_mode=settext/paste/ime` 实测输入是否
    回显、是否落进输入框、中文/emoji 是否正常；重点看 `paste`（剪贴板+ACTION_PASTE）在聊天框与
    搜索框的差异，以及 `show_keyboard=true` 时键盘是否真的弹起（日志 `showKeyboard -> true/false`）
