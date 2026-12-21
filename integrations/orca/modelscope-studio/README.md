# ModelScope 创空间（Orca 插件）

把 ModelScope「创空间」当托管宿主：一键部署 **Orca 远端服务器（orcad）**、**网页终端（ttyd）** 或
**两者都要（both，推荐）**，三种模板共用一套**随机令牌鉴权网关**。设计说明与风险见仓库 `docs/modelscope-studio-plugin.md`。

## 安装 / 加载

```sh
# 校验、测试、渲染检查（都不需要 Orca 正在运行）
orca plugin validate .
orca plugin test .
orca plugin check .

# 开发加载：需要主人亲自批准（指纹绑定文件与权限）
orca plugin dev load .              # 打出需要 --approve 的指纹
orca plugin dev load . --approve <指纹>

# 或作为已安装插件
orca plugin install /path/to/orca-plugins/modelscope-studio
```

## 用法

1. 面板顶部粘贴 ModelScope 访问令牌（个人中心 → 访问令牌）。令牌存进插件加密 secrets，不落仓库。
2. 点「新建并部署」：建创空间 → 推 Dockerfile/网关 → 写密文令牌 → 部署 → 后台等运行中。
3. 每个空间卡片有主按钮：运行中是「打开」（浏览器直达网页终端；远端 Orca 则进访问信息取配对链接），休眠是「唤醒」。
   「访问信息」拿地址与令牌：
   - **模板 A（Orca 远端服务器）**：orcad 启动即把 `Pairing URL: orca://pair?...` 打进运行日志
     （面板「日志 → 运行」取）→ 本机 `orca environment add --name studio --pairing-code '<orca://pair?...>'`。
     容器里没有浏览器终端（发行包不带 web client）。
   - **模板 B（网页终端）**：打开带令牌地址（`/?token=<令牌>`）→ 直接进 ttyd 终端（ttyd 的 Basic
     由网关在令牌校验后代填，用户无需再输密码）。
4. 休眠的托管创空间会在刷新时自动 `deploy` 唤醒（设置可关，默认冷却 600s）。

## 容器里发生了什么

7860 只给网关（`src/gateway.js`，随仓库原样推到创空间）；上游只监听 127.0.0.1：

- 模板 A：`orcad`（`orcad-server.js`，用发行包自带 Node）`127.0.0.1:6768`，数据在 `/mnt/workspace/orca-data`
- 模板 B：`ttyd` `127.0.0.1:7681`，tmux 会话在 `/mnt/workspace`
- 模板 both：两个都跑；网关按路径分流——`/orca*` → orcad（剥前缀），其余（`/`、`/ws`）→ ttyd；
  orcad 配对地址为 `https://<域名>/orca`，配对链接 endpoint 即 `wss://<域名>/orca`

所有请求（含 WebSocket）必须带 `ORCA_GATEWAY_TOKEN`（创空间密文）。没有令牌 → 401；
`/?token=<令牌>` 会种 HttpOnly Cookie 并跳转；`/__orca/status` 公开，只回报健康。

## 开发

```sh
orca plugin test .      # 网关（真起子进程）/ 客户端 / 渲染 / 推送 / 业务流 / 面板
orca plugin check .     # 5 个渲染场景
npx tsc -p .            # 类型（需要 @types/node）
```
