# 需求用例导图（Orca 插件 · MVP）

把 `workbench.db` 里的需求 / 功能需求 / 验收标准 / 独立需求 / 测试用例 / 测试点渲染成可折叠、可搜索的横向思维导图，点击节点打开详情抽屉查看完整详情（默认不渲染抽屉，画布占满）。

- 插件 ID：`req-mindmap`（`pluginKey: local.req-mindmap`）
- 执行模式：`trusted-worker`（`src/worker.ts`）+ HTML 面板 / 自定义编辑器（`src/web/panel.html` + 预构建 bundle）
- 两种打开方式（同一套 bundle / UI）：
  1. **侧栏面板**「需求用例导图」（右侧栏，窄屏紧凑模式）；顶部有「在编辑区打开 ⤢」按钮。
  2. **编辑区全宽标签页**（`.reqmap` 文件 → 自定义编辑器 `req-mindmap-editor`，主编辑区，可最大化 / 分屏），宽屏自动放大卡片与字号、首屏展开到示范分支（root → 模块 → 子模块 → 需求页 → FR → AC）。
- 数据源：只读 SQLite（默认 `/Users/wuxin/Desktop/work/repos/dsh-qa/data/workbench.db`），taxonomy 默认 `/Users/wuxin/Desktop/work/docs/requirements/taxonomy.json`
- 零网络 / 零 CDN：面板 bundle 已在仓库内（`src/web/panel.bundle.js` ≈ 381 KiB + `panel.bundle.css` ≈ 45 KiB）

## 目录

| 路径 | 说明 |
|---|---|
| `orca-plugin.json` | 插件 manifest（capabilities：`settings:own`、`workspace:read`、`workspace:write`；contributions：`panels`、`commands`、`customEditors`、`newFiles`、`settings`） |
| `src/protocol.ts` | 面板帧 API 请求 / 响应类型与统一信封 `{ok:true,...}` / `{ok:false,error}` |
| `src/db.ts` | 只读 SQLite 适配层：`node:sqlite` 只读连接（读 WAL 最新数据）→ `sqlite3` CLI 回退 → 复制 db/wal/shm 到临时目录的快照回退 |
| `src/model.ts` | taxonomy 解析、SPEC→子模块归位、树 / 详情 / 搜索 / 统计纯数据模型 |
| `src/service.ts` | `MindmapService`：配置与文件 mtime+size 签名缓存（TTL 30s）、错误缓存、结构化错误 |
| `src/open-editor.ts` | 「在编辑区打开」逻辑：挑选目标工作区 → 写 `.reqmind.reqmap` 占位（已存在则复用）→ `editor.open` |
| `src/worker.ts` | `activate(orca)` 注册 6 个 `orca.panels.handle` 方法 + 命令 `req-mindmap.openInEditor`，读取 `settings` |
| `src/web/` | React 18 + `@xyflow/react` + `d3-hierarchy` 面板源码、样式、入口与构建产物 |
| `src/*.test.ts` | `orca plugin test` 用的真实 DB 集成测试 + mock host 测试（14 个） |
| `scripts/build.mjs` | esbuild 打包面板到 `src/web/panel.bundle.{js,css}` |
| `scripts/export-preview.mjs` | 用真实 `MindmapService` 导出 `preview/snapshot.json`（只读） |
| `scripts/shot-preview.mjs` | 离线预览截图（自建 harness，仅作离线预览，**不作为配色验收依据**） |
| `preview/` | 预览 harness：`index.html` + mock `window.orca`（回放快照），加载同一份 bundle；`?editor=1` 模拟编辑器 frame |
| `docs/shots/` | 截图：`21-real-light-panel.png` / `22-real-light-editor-1440.png` 为 `orca plugin shot` 真实主题（light）验收截图；其余多为离线预览 harness 产出 |

## 面板帧 API

| 方法 | 入参 | 返回 |
|---|---|---|
| `stats()` | `{refresh?:boolean}` | 统计与数据源信息 |
| `tree.root()` | — | 根节点 + 模块层子节点 |
| `tree.children({id})` | 节点 ID | 直接子节点（懒加载） |
| `node.detail({id})` | 节点 ID | 按 kind 展开的详情 |
| `search({q, limit?})` | 查询串 | 跨 SPEC/FR/AC/REQ/TC 命中，带祖先路径与 snippet |
| `open.editor()` | — | 在编辑区全宽标签页打开：`{ok:true, opened:true, workspaceId, workspacePath, relativePath, path, created}` 或结构化错误 |

每个响应 JSON 均 < 1 MiB；未知 ID 返回 `not_found`，缺参返回 `invalid_request`，DB 缺失返回 `db_missing`，无法打开 / 查询返回 `db_open_failed` / `db_query_failed`。面板会展示错误态与重试按钮。

## 两种打开方式

### 1. 侧栏面板（右侧栏）

`orca plugin open local.req-mindmap --panel req-mindmap`，或在 Orca 侧栏选择「需求用例导图」面板。窄屏（窗口宽 < 1400px）走紧凑尺寸；工具栏右侧有「在编辑区打开 ⤢」按钮。

### 2. 编辑区全宽标签页（推荐大屏）

三种入口，最终都是打开工作区根目录下的 `.reqmap` 文件，由自定义编辑器 `req-mindmap-editor` 渲染同一份面板 bundle：

- **侧栏面板的「在编辑区打开 ⤢」按钮**（或命令面板里的命令「需求用例导图：在编辑区打开（全宽）」，command id `req-mindmap.openInEditor`）：
  worker 依次按 ① 当前聚焦工作区 → ② path 为 `/Users/wuxin/Desktop/work` 的工作区 → ③ 任一本地工作区 选择目标，在该工作区根目录写入隐藏占位文件 `.reqmind.reqmap`（内容 `{"reqMindmap":1}`，已存在则复用、不覆盖），然后调用 `editor.open({ workspaceId, path: '.reqmind.reqmap' })`。没有可用工作区时返回结构化错误并在面板提示。
- **标签栏 + 菜单 / 命令面板** 的「需求用例导图（全宽）」（`newFiles`，extension `.reqmap`，模板 `{"reqMindmap":1}`）。
- **手动打开**任意 `.reqmap` 文件（编辑器匹配 `extensions: [".reqmap"]`）。

编辑区里不读取也不写回文件内容：页面只做一次 `orca.document` 握手（`get` / `onDidChange`），文件内容永远是最小占位。编辑区模式下工具栏不显示「在编辑区打开」按钮，改为显示「⤢ 全宽模式」徽标；窗口宽度 ≥ 1400px 或编辑器 frame 下自动启用宽屏（卡片 `WIDE_SCALE = 1.2`、字号与间距放大；详情抽屉 400px 固定宽并排）。详情抽屉默认不渲染（无空白占位），点卡片才打开：侧栏为覆盖式抽屉（宽 `min(392px, 88%)`，不挤压画布），编辑区为固定宽并排抽屉（关后画布恢复全宽）。抽屉头栏右侧并排两个同款图标按钮：「⌖ 定位」（把当前节点在画布中居中并高亮，折叠时先展开祖先；`aria-label`/`title` 均为「定位到节点」）与「× 关闭详情」（`aria-label`/`title` 均为「关闭详情」），文字标签默认隐藏、靠标题提示。宽屏首屏只做一次简单选择、不再持续调优：只渲染 root + 按 taxonomy 顺序的前 3 个模块（其余收进 root 的「+N」），并把这些首屏模块都展开到子模块层，再在其中一个里选需求页展开到 FR 作为示范分支（FR ≤ 12 才展开 FR，否则只展开到需求页；AC 层默认收起），保证首屏 fitView 缩放 ≥ 60%（1440×900 实测约 89%）；点 root 的 − 可恢复全部模块。注意：首次进入（面板首次打开 / 编辑区首次挂载）才走上述自动展开；点顶部「刷新」（或错误重试）会回到干净概览——只展开到 root 的模块层，不自动展开任何模块的子模块/需求页/示范分支，刷新后点任意模块的 + 仍可正常懒加载展开。

### 画布浮动控件

画布左下 / 右下不再使用 React Flow 默认的纯图标 `Controls` / `MiniMap`，改为带文字标签、带选中高亮的开关（`aria-pressed` + `.is-on` 高亮）：

| 控件 | 位置 | 行为 |
|---|---|---|
| 「⊟ 缩放按钮」 | 左下 | 开 / 关其上方缩放面板（− / 当前百分比 / + / 适应） |
| 「▦ 缩略图」 | 右下 | 开 / 关带颜色的 MiniMap（可拖动、可滚轮缩放） |
| 详情抽屉（点卡片才出现） | 右侧抽屉 | 头栏右上并排两个同款图标按钮：「⌖ 定位到节点」与「× 关闭详情」，关闭后整个抽屉消失、画布恢复宽度 |

所有控件均带 `title` 说明，选中态有底色与高亮边框，避免「只有图标、看不出用途」。

### 新权限说明

| 权限 | 用途 |
|---|---|
| `settings:own` | 读写本插件设置（`dbPath`、`taxonomyPath`） |
| `workspace:read` | `workspace.readContext` / `workspace.list`：定位目标工作区 |
| `workspace:write` | `editor.open`：在工作区里打开 `.reqmind.reqmap` 标签页 |

`workspace:write` 的 grant 描述包含「Open and rename your workspaces … run its built-in commands」，但本插件只调用 `editor.open`，且唯一会写入的路径是目标工作区根目录下的 `.reqmind.reqmap` 占位文件（不覆盖已有文件）。原 `workbench.db*` 始终只读打开，不写入。

## 构建 / 开发

依赖已提升安装在 `orca-plugins/node_modules`（位于插件目录之外），这样 `orca plugin inspect` / `dev load` 不会把构建依赖当成插件内容（插件目录内 `node_modules/` 本来也在 `.gitignore` 中）。若在插件目录内重新 `npm install`，请自行调整 `package.json` 里的 `typecheck` 路径，并在执行 `inspect` / `dev load` 前把 `node_modules` 移出插件目录。

```bash
cd orca-plugins/req-mindmap

node scripts/build.mjs                                 # 构建 bundle
node ../node_modules/typescript/bin/tsc -p .           # 类型检查
orca plugin test . --json                              # 真实 DB 集成测试（14 个）
orca plugin validate . --json                          # 校验 manifest / 产物
orca plugin inspect . --json                           # 查看权限、内容哈希与指纹
orca plugin check . --json                             # 静态检查 custom editor（panels:[]，editors 有 1 项）
```

### 加载到 Orca

`orca plugin dev load` 会要求主人确认插件权限；请由主人执行（不要在自动化里 `--approve`）：

```bash
cd /Users/wuxin/orca/workspaces/ai-lubricant/req-mindmap/orca-plugins/req-mindmap
orca plugin dev load .
# 若输出 approval_required，由主人执行（当前指纹）：
orca plugin dev load . --json --approve ap1-ce97efc5d04becafa7feac21e0834cf3
```

加载后：侧栏打开「需求用例导图」面板，或从面板工具栏点「在编辑区打开 ⤢」，或在命令面板运行「需求用例导图：在编辑区打开（全宽）」。顶部 `刷新` 会在 DB / WAL / taxonomy 文件变化后重新读取，并回到干净的模块层概览（不自动展开）。

> 指纹由 Orca 按当前权限与贡献点计算；如果之后 manifest 的权限 / 贡献点变化，`orca plugin dev load . --json` 会打印新的 `approveFlag` 与 `command`，以 Orca 实际输出为准。

## 验收：以 `orca plugin shot` 真实主题为准

配色 / 布局验收以 Orca 自带渲染命令抓到的**真实主题**截图为准（主人的真实 Orca 是亮色主题）：

```bash
cd orca-plugins/req-mindmap
# 侧栏面板（按当前真实主题渲染，当前是 light）：
orca plugin shot local.req-mindmap --panel req-mindmap --out docs/shots/21-real-light-panel.png --json
# 编辑区全宽（主人说的「全宽模式」，1440×900）：
orca plugin shot local.req-mindmap --editor templates/new-file.reqmap --width 1440 --height 900 --out docs/shots/22-real-light-editor-1440.png --json
# 对照暗色：--theme dark 只在 Orca 窗口隐藏 / 最小化时生效，窗口可见时仍按当前真实主题抓
```

抓完后要打开 PNG 看（真实画布 `#f3f5fa`、卡片统一 `#ffffff`、文字可读、无裁切）。**`scripts/shot-preview.mjs` 只是离线预览 harness（`preview/index.html`），不作为配色验收依据**；它的 `?theme=light` 现在与真实 Orca 亮色一致（画布 `#f3f5fa`、卡片 `#ffffff`），可作快速回归，但不要拿它代替真实 Orca 截图。

> 注意：`orca plugin shot` 刚启动 worker / 首次加载时可能抓到数据尚未返回的空画布（只有顶栏 + 加载态）。连续抓第二次（worker 已热）或 `orca plugin restart local.req-mindmap` 后再抓即可；`--json` 的 `errors` 为空不代表已经渲染出卡片，必须读图确认。

## 预览 harness（不经过 Orca 审批，仅离线预览）

1. 导出真实 worker 快照（只读 `workbench.db`）：

   ```bash
   node --experimental-strip-types scripts/export-preview.mjs
   ```

   快照包含全量层级节点、`tree.children` 懒加载切片、搜索演示查询、非叶子详情，以及演示 SPEC `SPEC-GAP-MINE` 下的 AC / 测试点 / 用例切片；没有编造任何数据。

2. 在插件根目录启动静态服务并打开：

   ```bash
   python3 -m http.server 8765 --bind 127.0.0.1
   # 侧栏面板（紧凑，1280×800 效果最好）：
   #   http://127.0.0.1:8765/preview/index.html?theme=dark&sidebar=1
   # 编辑区全宽（模拟 editor frame：注入 orca.document，显示「全宽模式」）：
   #   http://127.0.0.1:8765/preview/index.html?theme=dark&editor=1
   #   http://127.0.0.1:8765/preview/index.html?theme=light&editor=1
   ```

`preview/mock-orca.js` 实现了面板用到的 `window.orca.plugin.request(name, input)`、`window.orca.on('theme', cb)` 与可选的 `window.orca.document`（`?editor=1` 时注入），按 `snapshot.json` 回放真实 worker 响应，并加载同一份 `../src/web/panel.bundle.{js,css}`。

3. 一键截图（需要本机 Chrome 与仓库根 `node_modules` 里的 `playwright-core`；`CHROME_PATH` 可覆盖浏览器路径）：

   ```bash
   node scripts/shot-preview.mjs
   ```

   生成 `docs/shots/` 下的截图（编辑区 1440×900：首屏、展开到 AC + 详情抽屉、AC 展开用例、搜索浮层、亮色搜索、亮色类型标签/统计可读性；侧栏 1280×800：总览、无选中、点卡片打开抽屉、默认展开到子模块层、收起态 +15 折叠按钮、小宽度统计 chips 横向滚动）。脚本内置交互/布局断言：默认无抽屉且画布占满、点卡片后关闭/定位按钮可见、侧栏覆盖式抽屉不挤压画布、编辑区并排抽屉关后恢复全宽；另新增：侧栏默认展开到子模块层、折叠按钮一位/两位/三位数字不裁切且宽度自适应（含 root 收起态 +15）、卡片徽章不再静默裁切且不溢出卡片、亮色主题类型标签与统计 chip 对比度 ≥ 4.5、小宽度统计 chips 不整行消失（改为横向滚动）。另有本轮三处修改的专项截图与断言：刷新后干净的模块层概览（12）、刷新后模块仍可 + 懒加载展开（refreshLazy）、详情头栏「关闭 + 定位」两图标按钮并排、同尺寸、关闭在右（13）、点定位后节点居中高亮（14，dx/dy 实测 0）、SPEC 详情关联需求显示需求名（15）、TC 详情关联需求显示需求名且点击可跳（16）。

   本轮新增专项截图与断言（配色降艳 + 测试点卡片内容完整）：
   - 17/18：暗色 / 亮色编辑区整体观感；断言所有卡片分支色（`.mm-card-bar`）饱和度 ≤ 45%（旧版最高近 100%）。
   - 19/20：暗色 / 亮色展开到测试点分组及其下测试点卡片（双击 tpgroup 居中到 86%）；断言 tpgroup / tp 卡片的 `.mm-card-head`（类型标签 + 代码 + 圆点）、`.mm-label`、`.mm-sub`、`.mm-badges`、`.mm-card-foot` 均不超出卡片边界、类型标签与代码不重叠、代码不被截断（tpgroup 显示 `TP`，tp 显示完整 `TP-...`）。

## 数据建模要点

- 系统根：`root`；模块：`icc/<DOMAIN>`；子模块：`icc/<DOMAIN>/<GROUP>`；SPEC：`SPEC-...`；FR：`<specId>#<frId>`；AC：`<specId>/<acId>`；REQ：`REQ-...`；用例：`tc:<caseId>`；测试点：`tp:<tpId>` / 分组 `tpgroup:<acOrReqId>`。
- SPEC 归位顺序：① `taxonomy.match` → ② `taxonomy.matchFr` 有效 FR 最多组 → ③ `spec.requirementIds` 对应 REQ 的 `functionDomain/functionGroup` 多数 → ④ `spec.module` 唯一匹配 submodule code → ⑤ 合成 `unmapped`（当前 0 未映射）。
- 只用真实表字段与关系，不推断不存在的关联；taxonomy 缺失时自动回退为未映射并继续可用。

## 已知限制

- 自定义编辑器必须放在主编辑区（Orca 目前没有插件全局浮层 / 独立 OS 窗口 API）；最大化 / 分屏由 Orca 标签页本身提供。
- `orca plugin check` 对 `ui:"html"` 面板不渲染（`panels: []`），但会静态检查 custom editor：当前返回 `ok:true`、`editors: [{editor:"req-mindmap-editor", entry:"src/web/panel.html", files:[...], issues:[], warnings:[]}]`。
- `.reqmind.reqmap` 占位文件只在主人点「在编辑区打开 ⤢」/ 运行命令时写入目标工作区根目录；测试与预览阶段不写 `/Users/wuxin/Desktop/work`。
- 预览快照为了控制体积，仅导出演示 SPEC `SPEC-GAP-MINE` 的 AC / 测试点 / 用例切片；其余模块 / 子模块 / 需求页 / FR / REQ 为全量导出。真实插件内任意节点均可懒加载。
- 侧栏窄屏初始默认展开到子模块层（root → 模块 → 子模块）：按子模块数量从小到大依次展开模块，至少展开 5 个模块、并尽量多展开，同时保证首屏不会缩成一团（15 个模块全展开到 55 个子模块时 fitView 仅约 10%，故其余模块保持收起但仍在首屏可见，点卡片 + 或搜索定位可展开 / 聚焦）；编辑区宽屏首屏聚焦前 3 个模块并展开到子模块层 + 示范分支的 FR，实测缩放约 89%（≥ 60% 可读下限）。
- 卡片徽章不再用 `.slice(0, 4)` 静默裁切，改为 `flex-wrap: wrap` 换行展示全部徽章；卡片高度由布局层按徽章实际行数（`extraBadgeRowsHeight` 估算）加高，多徽章卡片既不丢徽章也不会溢出卡片边界。
- 卡片底色统一：所有卡片（root / module / submodule / spec / fr / ac / req / reqgroup / tc / tp / tpgroup）均用同一个 `background: var(--mm-card)`（亮色 `#ffffff` / 暗色 `#151a24`）。已去掉 `.mm-kind-root` 的蓝渐变背景（含 light 那条）和 `.mm-kind-submodule` 的灰底覆盖（含 light 那条）；层次区分靠左侧色带 `--mm-branch`、边框（root 保留 `border-width: 2px` + 蓝色边框）、字号 / 字重与 kind 标签，不靠不同底色。hover / selected / onPath 统一走 `--mm-card-hover`，不引入新的底色不一致。
- 配色：`PALETTE` 改为低饱和冷调（15 个分支色饱和度 9–30%、亮度 56–65%，另 root/unmapped 也同调），`.mm-card-bar` 加 `opacity: 0.82`；`.mm-kind-chip` 的 `color-mix` 比例降为暗色 18%/30%、亮色 14% 混白 + 52% 混深色（亮色对比度仍 ≥ 4.5）；`.tone-*` / `.mm-kind-tag` 语义色保留但背景 alpha 降到 0.11–0.15、文字改用低饱和色阶。
- 测试点卡片：`NODE_SIZE.tpgroup` 由 186×88 → 236×108（w 加宽 50 避免「测试点」标签 + `TP` 代码 + 徽章 + `+16` 折叠按钮挤在一起），`NODE_SIZE.tp` 由 296×110 → 340×138；`tp`/`tpgroup` 从宽屏叶子压缩集合 `LEAF_KINDS`/`DENSE_LEAF_KINDS` 移除（宽屏下不再走 `WIDE_LEAF_SHRINK` 与 `is-dense` 隐藏 sub/徽章的紧凑样式），`.mm-card-head` 允许 `flex-wrap`，`.mm-kind-tpgroup .mm-label` / `.mm-sub` 与 `.mm-kind-tp .mm-sub` 各 1 行 clamp、`.mm-kind-tp .mm-label` 2 行 clamp，`.mm-kind-tpgroup/tp .mm-code` 取消 `max-width: 170px` 截断。
- taxonomy 中 `SANDBOX` 组存在格式异常的 `matchFr`，解析时已容错忽略。
- 单机只读，无用户偏好持久化；主题跟随 Orca `theme` 帧事件并可手动切换。
