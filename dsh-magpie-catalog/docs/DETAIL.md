# Magpie 插件目录

在 DSH 的**设置**窗口里开一节，看 Magpie 的插件目录。

## 入口在哪

**设置 →「Magpie 插件目录」**（设置导航里自带一个图标）。插件不再占用侧边栏底部按钮，也不再是主面板里的一个标签页——它是设置窗口里自己的分区。

分区顺序为 220，排在内置分区之后（内置：account -10、general 0、models 10、plugins 15）。

## 这页显示什么

对齐 Magpie 桌面端「插件」页（Discover）的**全部来源**，共 1020 个（2026-12-13 快照；上游每天在涨）：

| 来源 | 数量 | 含义 |
|---|---|---|
| registry 精选 · 官方 | 157 | `community: true`，magpie-community 自己维护 |
| registry 精选 · 三方 | 48 | `community: false`，**作者自己发布到 registry 的包** |
| GitHub 打标 · 未收录 | 815 | 作者在自己仓库打了 `magpie-plugin` 话题、registry 没列的；官方 Discover 页同样收录（`internal/plugin/github.go`），标着「未收录」 |

> 之前这一页只收了 registry（当时 203 条），于是把「Magpie 有上千个插件」误判成「1107 个文件 = 1107 个渠道」——
> 真实的上千量级 = registry 205 + GitHub `magpie-plugin` 打标聚合 873 条（去掉 registry 已有的，新增 815），
> 之外还有 Magpie 内置订阅渠道（读本机 agent 登录凭据，约 18 个）与内置模型目录（`bundled/api.json.gz` 235 个供应商、约 9000 个模型）。

每个插件显示：图标、名称（registry 条目）/ 仓库名（未收录条目）、npm 包名、中文简介、类型（渠道 / 中间件 / 页面 / Agent / 工具）、
来源（官方 / 三方 / 未收录）、star 数（未收录）、provider id，以及**本仓是否已有对应渠道 spec**。
registry 条目才有 provider id 与 spec 对照；未收录条目官方聚合里没有这些字段。

可以按类型、按来源（全部 / 官方 / 三方 / 未收录）筛选，也可以搜索名称、包名、仓库名或 provider。

## 它不做什么

- **不安装**任何 Magpie 插件
- **不同步**任何渠道
- **不把** Magpie 插件注册成 DSH 插件
- **不读**任何凭据、余额或账号信息

它只是一个目录页。数据是构建时的快照，写死在 `client.js` 里。

## 数据从哪来

数据由仓库里的脚本抓两份、合并后写两处产物（必须一起更新）：

```bash
python3 script/build_dsh_catalog.py            # 抓最新数据并重建 catalog.json + client.js
python3 script/build_dsh_catalog.py --check    # 只比对是否过期，不写
```

两份来源：
- **registry.json** —— `magpie-community/plugins` 的精选清单（`community` 标记决定官方 / 三方）；
- **dist/tagged.json** —— 社区仓库定时跑的 GitHub `topic:magpie-plugin` 聚合（官方 `internal/plugin/catalog.go`
  用同一个 URL），与 registry 按 npm 包名去重。

字段只含公开信息：`pkg` / `name` / `kind` / `community` / `src` / `icon` / `zh` / `en` /
`providers` / `specs` / `repo` / `stars`，加上「本仓有没有对应 spec」。不含任何凭据、余额、账号标识。

## 已知限制

- 快照不会自动更新：Magpie 上游新增插件后要重跑生成脚本，再刷新 DSH 页面（client 半热加载）。
- **未收录条目的 data: 图标被丢弃**：392 个 GitHub 仓库的图标是作者贴的 base64，合计约 8MB，塞进 client.js
  会让每次加载页面都背上 8MB；只保留 148 个 https 图标（约 10KB），其余显示名称首字母。
- 未收录条目按**仓库**去重（`owner/repo`），不按 npm 包名合并：同一个 npm 包可能被几个仓库 fork / 重发，官方 Discover 也把它们当作各自独立的「作者打标的仓库」分别成卡。
- 未收录条目只取 `dist/tagged.json` 已聚合的字段（仓库名 / 描述 / star / 图标），没有 registry 那样的中文简介与 provider 列表——它在聚合里就没这些字段。
