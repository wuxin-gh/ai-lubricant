# 手机版视图与「切换到电脑版」

> 需求沿革：
> - 2026-12-11：「优化前端，让手机只显示部分页面。比如：设置里面除了用户这一块之外的，同时支持让他切换到电脑版。」
>   → 手机版=「我的 Issue / Issue / 聊天 / 收件箱 / 设置」。
> - **2026-12-16（现行口径）**：「手机版本没有抓住重点，我要的是渠道管理相关，而不是个人相关的，
>   同时可以增加一些 ddns，全局配置，模型相关，模型服务相关的功能。」
>   → 手机版从「看与聊」改成**渠道 / 模型运维台**，个人页移出手机版。

## 结论先行

- **手机版**（窄屏 <768px 且未选电脑版）= 渠道 / 模型运维台，一级菜单四组：

  | 分组 | 菜单项 | 落到哪个设置子页 |
  |---|---|---|
  | 渠道 | 供应商 | `/settings/channels`（渠道列表 / 账号授权 / 模型 / 渠道日志） |
  | 模型 | 模型元数据 / 模型策略 / 模型使用 | `/settings/models`、`/settings/routing`、`/settings/model-usage` |
  | 服务 | 请求日志 / 密钥 | `/settings/request-logs`、`/settings/keys` |
  | 网络与系统 | DDNS 解析 / 系统配置 | `/settings/ddns`、`/settings/system-config` |

  「系统配置」就是原来的「全局配置」（`GlobalConfig` 页：公网 IP 探测、日志保留、异常输出拦截、
  思考体系、tokenizer 策略等整机开关）。
- **个人页不再出现在手机版**：我的 Issue / Issue / 聊天 / 收件箱一律被手机版守卫拦下，兜底卡给
  「切换到电脑版」。要恢复只需把它们加回 `MOBILE_ALLOWED_PREFIXES`。
- 登录落地页：手机版进渠道页（`MOBILE_HOME_PATH = /settings/channels`），电脑版仍进「我的 Issue」。
- **电脑版**（手机上一次点击的开关）展示全部页面与全部设置分组，并把页面 viewport
  切成 `width=1280`——按桌面断点排版再整体缩放，而不是把 390px 的排版硬塞进桌面布局。
- 偏好是**本机**的（localStorage key `lubricant-viewport-mode`），不随账号同步；随时可切回手机版。

## 口径表

| 位置 | 手机版（2026-12-16 起） | 电脑版（窄屏强制） |
|---|---|---|
| 一级侧栏 | 渠道 / 模型 / 服务 / 网络与系统 四组（见上表） | 我相关 / 工作 / AI团队 / 研发 |
| 个人页（我的 Issue / 聊天 / 收件箱） | 不出现，直链撞兜底卡 | 全部 |
| 一级侧栏底部 | 设置 + 「切换到电脑版」 | 设置 + 「切换回手机版」 |
| 设置页 chips | 上述 8 项在前 + 「用户」分组（账号 / 通用 / 通知中心 / 我的密钥 / Git 管理）在后 | 用户 / 网络 / 运维 / 模型配置 / 成员与角色（再按管理员权限过滤） |
| 白名单外页面直链 | 说明卡 + 「切换到电脑版」+「回到渠道管理」 | 正常渲染 |
| 登录落地 | `/settings/channels` | `/my/tasks` |
| viewport meta | `width=device-width, initial-scale=1.0` | `width=1280` |
| 侧栏形态 | 抽屉（真实窄屏） | 常驻（1280 缩放后约占 1/6 宽） |

## 实现

| 文件 | 职责 |
|---|---|
| `user-frontend/src/config/mobile-ia.ts` | 唯一事实源：路径白名单 `MOBILE_ALLOWED_PREFIXES`、落地页 `MOBILE_HOME_PATH`、一级菜单 `MOBILE_NAV_GROUPS`、设置分组 `MOBILE_SETTINGS_GROUPS` / 例外项 `MOBILE_SETTINGS_ITEM_KEYS`、底部项过滤 |
| `user-frontend/src/config/viewport-mode.ts` | 纯逻辑：断点 `MOBILE_BREAKPOINT`、偏好类型、三态推导 `resolveViewportState`（不碰 window，可直接单测） |
| `user-frontend/src/hooks/use-viewport-mode.ts` | 偏好读写（useSyncExternalStore + localStorage + 自建事件）；`isNarrow` 取 `min(innerWidth, screen.width)`，电脑版改了 viewport 也不会把切换按钮弄丢 |
| `user-frontend/index.html` | React 挂载前按偏好先改一次 viewport，避免电脑版刷新时先手机排版再跳 1280 |
| `user-frontend/src/components/viewport-mode-sync.tsx` | 偏好 → viewport meta（`width=1280` / `width=device-width`） |
| `user-frontend/src/components/console/nav/region-nav.tsx` | 电脑版渲染 `REGIONS`；手机版渲染 `MOBILE_NAV_GROUPS`（图标键→lucide 的映射也在这里，配置模块保持零依赖）；底部挂切换入口 |
| `user-frontend/src/components/console/nav/mobile-view-switch.tsx` | 顶栏按钮 + 侧栏底部项两个切换入口 |
| `user-frontend/src/components/console/mobile-page-guard.tsx` | 白名单外页面的兜底卡（不 404、不空白，给一键切电脑版 + 回渠道页） |
| `user-frontend/src/components/console/sub-nav.tsx` | `variant="bar"`：手机版设置页二级菜单改成横向 chips，并把当前项滚动到可视区 |
| `user-frontend/src/pages/console/settings-page.tsx` | 手机版按项收窄；chips 顺序跟一级菜单一致（渠道在前、账号沉底）；窄屏单列 |
| `user-frontend/src/App.tsx` | 登录落地 `RootGate` 按视图分流；`AdminOnlyRoute` 在手机版回退到 `/settings` |
| `user-frontend/src/pages/manager/platform/Channels.tsx` | 渠道页窄屏：顶部主操作下沉到内容区一行、过滤器收进「筛选」展开面板、卡片单列、弹框全屏 |
| `user-frontend/src/pages/manager/platform/GlobalConfig.tsx` | 「模型规则模版」tab 的两栏（230px 列表 + 编辑器）在 `<768px` 改上下堆叠、列表限高可滚 |
| `user-frontend/src/pages/console/app-shell.tsx` | 内容区套 `MobilePageGuard`；顶栏挂切换按钮 |
| `user-frontend/src/pages/console/settings/general-settings-panel.tsx` | 设置 → 通用 → 「访问方式」，用户主动找的地方 |
| `user-frontend/test/mobile-view-scope.test.ts` | 白名单 / 菜单 / 落地页 / 分组与项 / 三态 / 接线回归测试（14 项） |

## 设计取舍（为什么不那样做）

1. **白名单放在路由守卫之外的一层壳里做**：这是「视图范围」，不是权限。路由与页面组件保持
   可用，深链不会 404；管理员在手机版也只是看到说明卡，切电脑版即可继续。
2. **解锁页面 + 改 viewport 必须成对**：只改 viewport 不解锁页面，页面依旧打不开；只解锁
   页面不改 viewport，桌面版断点仍按 390px 命中，等于「多了几个入口」而不是电脑版。
3. **`isNarrow` 用 `screen.width` 兜底**：电脑版把 innerWidth 变成 1280 后，只按 innerWidth
   判断会让「切换回手机版」按钮消失，用户被关在电脑版里——这是最容易踩的坑。
4. **后台页不另起路由**：手机版菜单项直接指向设置子页（`/settings/:section`），与桌面共用
   一套路由、面包屑和深链；不发明「手机专用页面」。
5. **手机版页面用一条 `/settings` 前缀**：具体哪一项能进由设置项白名单决定，直链
   `/settings/security` 会被设置页回落到第一项可见项，不会漏出来。
6. **「用户」分组留在手机版**：非管理员进设置页时后台分组全被角色过滤掉，不留本组会得到一张
   空页；且「切换到电脑版」的入口之一就在「通用 → 访问方式」。它在 chips 里被排到末尾，不再抢占第一屏。
7. **放行的页面要能在 390px 用**：渠道页单独做了窄屏布局（见 `Channels.tsx`）；
   新放行的后台页（模型元数据/策略、请求日志、密钥、DDNS、系统配置）以「表格横向滚动 +
   卡片视图 + 弹框自适应」为主，只有系统配置的两栏布局必须改堆叠，改了。
8. **非管理员在手机版只剩「设置」**：手机版菜单全是后台 admin 页，角色过滤后没有可见项是
   预期行为——非管理员需要这些页面就切电脑版。

## 扩展方式

- 想让手机多开一个页面：把它加进 `MOBILE_NAV_GROUPS`（菜单）+ `MOBILE_ALLOWED_PREFIXES`
  （路径）；设置子页还要加进 `MOBILE_SETTINGS_ITEM_KEYS`。三处都在 `config/mobile-ia.ts`，
  不要在页面里散写 `isMobile` 判断。
- 想恢复个人页：把 `/my/tasks`、`/tasks`、`/task`、`/chats`、`/inbox` 加回
  `MOBILE_ALLOWED_PREFIXES`，并在 `MOBILE_NAV_GROUPS` 里补一组菜单项。
- 再放行一个操作密集的后台页：照 `Channels.tsx` 的模式——`isMobileView` 分支里把
  主操作下沉到内容区、过滤器收进抽屉/面板、表格/卡片单列、弹框全屏。
- 电脑版的桌面宽度：`viewport-mode-sync.tsx` 的 `DESKTOP_VIEWPORT`。

## 验证

```bash
cd user-frontend
node --test test/mobile-view-scope.test.ts   # 14 项通过
npx tsc --noEmit -p tsconfig.app.json         # 改动文件无新增类型错误（仓库存在既有错误；tsc -b 有增量缓存，不可靠）
npx eslint <改动的文件>                       # 0 error
pnpm exec vite build --mode online             # 重建 dist（随库发布，部署免构建）
```

未做的验证：真机/模拟器视觉确认（本机约束不接管用户浏览器），只做了类型检查、lint、
生产构建与纯逻辑单测；模型元数据/策略、请求日志、密钥、DDNS 在 390px 的细节没有逐个调，
表格靠横向滚动兜底。
