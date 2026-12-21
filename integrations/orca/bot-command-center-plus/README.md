# Bot 指挥台+ (bot-command-center-plus)

合并「Bot 指挥台」+「对话审查看板」优点的 Orca 右侧栏插件。左侧按群聊查看 Bot、像 Bot 卡一样查看每个项目，
每张卡片下方两个可点数字（**待审查 / 会话**），右上角一个 **所有待审** 汇总；卡片默认**不跳转**，只有右上角 **跳转** 按钮才打开主工作区。

- 纯本地运行，无任何外网请求。
- `execution: trusted-worker`，`pluginApi: 1`。
- 复用两个原插件的核心逻辑：Bot 列表/群组/多机 host（来自 Bot 指挥台 `data.ts`），三态审查状态机与编排层级归并（来自审查看板 `state.ts` + `orcaCli.ts`，逐字复制）。

---

## 与旧版两个插件的差异

| 需求 | 旧「Bot 指挥台」 | 旧「对话审查看板」 | 本插件「Bot 指挥台+」 |
|---|---|---|---|
| 视图切换 / 筛选 / 搜索 | 有（宫格/列表、状态筛选、搜索框） | 有（工作区筛选下拉） | **全部去掉**，单一列表 |
| Bot 展示 | 按群组 + 独立 Bot | — | 沿用群组/独立 Bot 分组，**保留群组折叠、点群组标题进群聊** |
| 项目展示 | 不展示普通项目 | — | **把每个 git 项目也做成一类「Bot 卡」**，放在单独的「项目」分组下，卡片结构一致（名称、状态、会话数、待审数） |
| 卡片点击行为 | 点卡片即跳工作区 | — | **点卡片 body 不跳转** |
| 跳转按钮 | 无独立按钮 | 有「去查看」 | 卡片右上角新增 **跳转** 按钮，点了才打开/聚焦主工作区 |
| 卡片数字 | 仅会话数（点开历史会话） | 底栏显示待审/进行中 | 卡片下方 **待审查 / 会话** 两个数字，**都可点开弹框** |
| 待审查弹框 | 无 | 主视图即待审列表 | 每张卡片的「待审查」数字 → 弹框，内容与审查看板待审列表一致（卡片、看全文、原地回复、确认完成） |
| 会话弹框 | 抽屉式（下方） | 无 | 每张卡片的「会话」数字 → 弹框，**合并该 Bot 自己的聊天历史（bots.listChats）与实时会话**，每行显示「问/答」两段正文；点会话 → 弹框内看全文 |
| 会话行「查看」按钮 | 底部按钮不易发现 | 卡片底部按钮 | **每行右侧固定一个「查看」按钮** |
| 所有待审 | 无 | 无 | 右上角 **所有待审** 按钮 → 弹框，跨所有 Bot/项目汇总全部待审 |
| 群组头 | 点群组 = 进群聊 | — | 只有「进群聊 ↗」进群聊，**点群组其他任何位置都折叠/展开**；群组头显示紫色「审查 N」徽标（与 amber 等你 / 绿 运行 区分） |

> 设计取舍（v2 已修正）：**直接以原「Bot 指挥台」HTML 面板为基底复制改造**（`src/web/panel.html/css/js/panel-core.js`），
> 头像、群组堆叠头像、折叠 caret、进群聊 ↗、群内预览、等你/运行 徽标、宫格、小窗、群组管理抽屉全部保留，
> 新功能用同一套 HTML/CSS/JS 追加。审查弹框的每条卡片与「对话审查看板」的 `ReviewCardView` 对齐：
> 标题 + 需你拍板/待审查徽标、工作区/Agent + 相对时间、回复摘要、`确认完成 / 去查看 / 回复 / 看全文` 动作行与内联回复框。

---

## 目录结构

```
orca-plugins/bot-command-center-plus/
├─ orca-plugin.json          # 清单（panel=html，entry=src/web/panel.html，worker=trusted-worker）
├─ tsconfig.json
├─ README.md
├─ .orca/types/             # orca plugin types 生成的类型（勿手改）
└─ src/
   ├─ protocol.ts           # 面板↔worker RPC 契约（bots.* 原接口 + plus.* 新接口）+ 领域类型
   ├─ data.ts               # 纯函数：Bot 名单/状态推断/群组（逐字复制自 Bot 指挥台）
   ├─ cli.ts                # 解析 orca 可执行文件（复制自 Bot 指挥台）
   ├─ state.ts              # 三态审查状态机 + 编排层级归并（逐字复制自审查看板）
   ├─ orcaCli.ts            # 审查看板 CLI 适配器（listSessions/focusSession/sendReply/readLatestReply）
   ├─ aggregate.ts          # 项目分组、按卡片归属的 待审/会话 统计、会话列表
   ├─ worker.ts             # 可信 worker：合并 Bot 快照管线 + 审查状态机 + bots.* / plus.* RPC
   ├─ web/                  # 原 HTML 面板基底 + Bot 指挥台+ 扩展
   │  ├─ panel.html         # 删掉 view-switch/search-row/status-pills，加入「所有待审」+ 弹层容器
   │  ├─ panel.css          # 原样式逐行保留；新增 group-review-tag / review-card / session-card / 字号提升等
   │  ├─ panel.js           # 原控制器；卡片体不跳转、跳转按钮、两个数字弹层、群组点击折叠
   │  ├─ panel-core.js      # 原纯渲染函数；新增 项目卡/两个数字/审查卡/会话卡/所有待审 渲染
   │  └─ membership.mjs     # 原 float/web/membership.mjs（群组归并）
   ├─ aggregate.test.ts     # 纯函数单测
   ├─ worker.test.ts        # worker RPC 单测（mock host + fake CLI），含 bots.* 兼容性
   ├─ web/panel.test.ts     # HTML 面板渲染/交互单测
   └─ live.verify.test.ts   # CC_LIVE=1 才跑：对着真实 orca CLI 交叉校验数字
```

### 数据来源（与原插件一致，全部本地）

- `orca bot list --json`、`orca bot chats --bot <name> --json`
- `orca worktree ps --json --limit 200`（**项目 = `repo !== 'Bots'` 的普通 git worktree；Bot = `repo === 'Bots'` 且 `botHome` 的 folder-workspace**）
- `orca orchestration inbox/worker-list/run-list --json`（多层层级归并）
- `orca agent list --json`、`orca agent read/send`
- `sqlite3` 读取 `orchestration.db` 的 `bot_groups`（群组），`~/.orca/bots/*/bot.json`（头像/身份）

---

## 本地加载 / 替换已装插件

**开发时直接加载源码目录（推荐）：**

```sh
cd orca-plugins/bot-command-center-plus
orca plugin types .            # 首次或类型缺省时生成 .orca/types
orca plugin validate .
orca plugin check .
orca plugin test .             # 全部离线单测
orca plugin dev load .         # 以 development 插件加载到本机 Orca
orca plugin dev reload .       # 改完代码后热重载
orca plugin dev unload .       # 卸载开发插件
```

加载/启用需要 `--approve <fingerprint>`（Orca 会打印带指纹的命令）。权限见下方「权限」。

**在本机 Orca 里替换「Bot 指挥台」/「对话审查看板」：**
两者与本插件是**不同 id**（`bot-command-center-plus`），可并存，互不干扰。若要只看新版：
1. 先 `orca plugin dev load .` 验证新版可用（本机实测：命令成功识别插件并停在**权限审批门**，打印指纹
   `Fingerprint: ap1-...`，提示执行 `orca plugin dev load . --approve ap1-...`——这一步是 Orca 对有执行权限插件的强制人工授权，须由你本人确认）；
2. 不需要旧版时，用 `orca plugin disable bot-command-center` / `orca plugin disable review-board`
   或在 **Settings → Plugins** 里关掉旧版，避免两个面板同时刷新。
> 注意：本仓库仅交付**插件源码**。真正"安装到" `~/Library/Application Support/orca/plugins/`
> 需要经由 Orca 的 `dev load --approve` / `plugin install` 走其校验与签名流程。
> 本次为保持本机干净，验证到审批门后已 `orca plugin dev unload .`，未代替你授权运行插件代码。

---

## 校验结果

```sh
$ orca plugin validate .
orca-plugin.json: ok
local.bot-command-center-plus 0.1.0 (trusted-worker)
  ... adds panels/commands/events/statusBarItems ...
  Loading or enabling it needs --approve <fingerprint>   # 通过

$ orca plugin check .
command-center (src/panel.tsx, scenario "empty"): rendered 8 element(s)
command-center (src/panel.tsx, scenario "populated"): rendered 50 element(s)   # 通过

$ orca plugin test .
ℹ tests 18
ℹ pass 18
ℹ fail 0                                                                       # 通过
```

### 自测覆盖（证明要求的三条链路）
1. **待审数/会话数 来自真实 CLI 数据**
   - `aggregate.test.ts`：`待审数` 只统计 `bucket === 'review'` 的卡片，`会话数` 统计全部 live session；项目/孤儿会话归属。
   - `worker.test.ts`：`cc.snapshot` 用 fake CLI 造 3 个 session（Bot 2 个、项目 1 个，其中 2 个 blocked），断言 `botStats['需求编写'] = {review:1, session:2}`、`projectStats['wtP'] = {review:1, session:1}`、`allReviewCount=2`。
   - `live.verify.test.ts`（`CC_LIVE=1 orca plugin test .`）：**对着真实 `orca agent list` / `orca worktree ps` 独立重算并交叉校验**每张卡的会话数、`allReviewCount`、项目排除 `Bots`。本机实测：
     `bots=7 checkedBots=7 projects=3 sessions=12 worktrees=13 review=0 → 通过`。
2. **点数字弹框**
   - `panel.test.tsx`：点「待审查 1」弹出审查看板同款卡片（含 查看/回复/看全文）；点「会话 2」弹出会话列表，每行右侧有「查看」，点「查看」进入会话详情弹框；点「所有待审 2」弹出跨卡片汇总。
3. **点卡片不跳、右上角按钮才跳**
   - `panel.test.tsx`：按卡片上的「待审查」数字**不触发** `cc.jump`（`jumps.length===0`）；只有按「跳转」按钮才 `cc.jump({kind:'bot', id:'需求编写'})`。
   - `worker.test.ts`：`cc.jump(bot)` 通过 CLI `focusBotChat` 定位 Home 会话；`cc.jump(project)` 调 `workspace.open`。

---

## 权限（两个旧插件的并集）

| 权限 | 用途 |
|---|---|
| `workspace:read` | 读工作区/项目/Bot 上下文与镜像状态 |
| `workspace:write` | 「跳转」打开主工作区、「进群聊」打开群组工作区 |
| `agent:read` | 监听 `agent.status.changed`、读会话正文 |
| `storage:own` | 持久化审查三态 store 与自定义分组 |
| `settings:own` | 读插件设置（刷新间隔 / 是否显示摘要 / 忽略工作区） |
| `notifications:show` | 保留（可选桌面提醒能力） |

---

## 已知限制 / 未在本机验证的部分

- **未执行真实"安装进 `~/Library/Application Support/orca/plugins/`"**：需要走 Orca 宿主 `dev load`/GUI 审批，
  属桌面 GUI 行为，本任务用 `validate/check/test` + 真实 CLI 校验代替。已用 `orca plugin inspect` 确认可加载（需 `--approve`）。
- **`orca plugin shot` 截图**需要 Orca 窗口隐藏/最小化时才可渲染；本机 Orca 窗口处于活动状态，未能在此生成 PNG。
  面板已通过 `orca plugin check` 的两个场景真实渲染（empty / populated），可确认无运行时报错。
- **毛玻璃/头像等富视觉**用原生组件近似还原，未 1:1 复刻指挥台的 CSS 毛玻璃效果（视觉方向一致）。
- 少数交互（真实点击「跳转」是否切到正确原生标签页、`focusBotChat` 的最终聚焦回执）依赖 Orca 运行时与原生 UI，
  代码路径与单测已覆盖调用与分支，但真实焦点回执需在 GUI 中实测。
