# NPS 创空间隧道：三段账本（服务端 / 创空间 / 隧道）

> 面向运维/开发者：三段配置怎么建、可用性怎么判、主备怎么切。

## 1. 定位与为什么分三段

用 ModelScope 创空间的容器跑一个 **NPS 客户端（npc）**，拨到客户自己的 NPS 服务端。
服务跑在 **tunnel runtime service（tunnel_server）** 里，不进执行节点/载体体系。

配置分三层，因为要能复用：一台 NPS 下有多条链路（不同 vkey），一个账号下有多个
创空间。把「接入配置」「宿主资源」「链路」拆开，页面才是三个列表 + 建隧道时去选。

| 层 | 表 | 说明 |
|---|---|---|
| NPS 服务端 | mc_nps_servers | 地址 + 端口 + vkey（可带备用一组）+ 面板 auth_key |
| 创空间 | mc_nps_studios | 账号令牌 + 创空间名 + 心跳配置 + 运行状态 |
| 隧道 | mc_nps_tunnels | 服务端 + 主创空间（+ 可选备用创空间） |

**一个创空间只能被一条隧道占用**：容器环境变量（NPS_ADDR / NPS_VKEY / STUDIO_ID /
STUDIO_SECRET）只有一份，两条隧道共用会互相覆盖。建/改隧道时校验互斥（后端 409）。

## 2. 可用性判据：容器内心跳（主）+ 面板（辅）

容器里跑两个进程：**watchdog**（PID 1）和 **npc**。watchdog 占住 7860、监管 npc
（死了重启）、每 N 秒（默认 30s）POST 心跳到 `<心跳地址>/api/v1/nps-studios/heartbeat`，
带 STUDIO_ID + STUDIO_SECRET。

**可用 = 心跳新鲜**（阈值 max(3×间隔, 180s)）。心跳能到 = 容器活着且出网正常；
心跳超时 = 不可用 → 切备用。NPS 面板 IsConnect 只是辅助：心跳新鲜但面板说断线，
说明 npc 挂了（watchdog 会拉起来），仍判不可用。没配心跳地址时退回只看 runtime 状态。

## 3. 主备切换（备用先备不启）

1. 备用创空间只做「预备」：建空间 + 推码 + 写变量，**不调用 deploy**（不烧构建），
   状态 prepared。
2. 主心跳超时 / npc 断线 / 关闭态 → 立刻切到备用并**启动它**（跳过 600s 冷却，
   链路已断不能等）。
3. 切到备用后，若 prefer_primary，顺手唤醒主（deploy = 重启），否则主一直 Sleeping，
   永远等不到「已恢复」。
4. 主恢复且心跳新鲜 → 切回主。

决策是纯函数 `nps_studio_service.decide_role(...)`。

## 4. 收敛循环

`user_platform/nps_studio_scheduler.py`（tunnel_server 启动，主 API 进程不 import）
每 60s 跑 `reconcile_all()` → 对每条启用隧道 `reconcile_tunnel()`：探测 → 决策切换 →
刚切换的立即启动 / 不可用重启 / 备用预制备 / 唤醒主。部署受 600s 冷却保护。

| 变量 | 默认 | 作用 |
|---|---|---|
| NPS_STUDIO_TICK_SECONDS | 60 | 收敛 tick |
| NPS_STUDIO_KEEPALIVE_ENABLED | 开 | 设 0 停掉收敛 |
| NPS_STUDIO_NPC_URL | GitHub 发行版 | npc 二进制下载地址 |

## 5. 部署动作与容器内容

`deploy_studio(tunnel_id, studio_id, start=...)`：解 owner → ensure_studio → push_files →
写环境变量 → （start 时）deploy。

容器（nps_studio_artifacts.py）：alpine + 构建期装 npc；`watchdog.sh` 起 7860 静态页、
拉起 npc、循环打心跳；仓库里零密钥（全部走环境变量）。

## 6. API 与页面

| 方法 | 路径 | 用途 |
|---|---|---|
| GET/POST | /nps-studios/servers | 服务端池列表 / 新建 |
| PUT/DELETE | /nps-studios/servers/{id} | 编辑 / 删除（被隧道占用时 409） |
| GET/POST | /nps-studios/studios | 创空间池列表 / 新建 |
| PUT/DELETE | /nps-studios/studios/{id} | 编辑 / 删除（被占用时 409） |
| GET/POST | /nps-studios/tunnels | 隧道列表 / 新建（选服务端 + 创空间） |
| PUT/DELETE | /nps-studios/tunnels/{id} | 编辑 / 删除 |
| POST | /nps-studios/tunnels/{id}/deploy | 部署/启动某创空间 |
| POST | /nps-studios/tunnels/{id}/prepare | 只预备不启动（备用） |
| POST | /nps-studios/tunnels/{id}/switch | 切活跃创空间 |
| POST | /nps-studios/tunnels/{id}/probe | 人工探测 |
| GET | /nps-studios/tunnels/{id}/proxies | 面板代理列表 |
| POST | /api/v1/nps-studios/heartbeat | 容器内 watchdog 心跳（节点凭据认证） |

前端：user-frontend/src/pages/manager/platform/NpsStudios.tsx，入口 **设置 → 网络 →
NPS 创空间**（/settings/nps-studios，adminOnly），页内三个 Tab：隧道 / NPS 服务端 /
创空间；建隧道时从下拉里选服务端与创空间（被占用的不可选）。

## 7. 已知边界

* 代理列表需要服务端配了面板地址 + auth_key；只有 vkey 读不到面板（NPS 设计）。
* 删除只删平台账本，创空间仓库与容器保留（用户资产）。
* NPS 面板 302 = auth_key 被拒，`nps_api` 会明确报出来而不是当网络故障重试。
