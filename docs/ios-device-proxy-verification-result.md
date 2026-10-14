# 设备端 Proxy 远程控制 iOS —— 验证结论（一页）

> **状态**：⏳ 待真机验证（2026-10-14 建立骨架）。本文是
> `docs/ios-device-proxy-remote-control.md` 的第 9.3 号产出物：**一页结论**。
> 在真机跑出 V1–V7 之前，所有判定格保持「待验」，任何一方都不该下结论。
> **照着做的操作手册**：[`ios-device-proxy-howto.md`](./ios-device-proxy-howto.md)。

## 0. 结论（真机跑完后填）

| 项 | 结果 |
|---|---|
| **假设 H** | ⏳ 待验 |
| 判定依据 | V2 / V4 是否通过 |
| 一句话 | （真机验证后填写） |

## 1. 交付物清单（已完成，可立即上机）

| # | 产出 | 位置 | 状态 |
|---|---|---|---|
| 1 | 最小 iOS app 源码（Swift，单页，无 entitlement） | `ios-device-proxy/DeviceProxy/` | ✅ 已写 |
| 2 | 可编译的 Xcode 工程（手写 pbxproj + 共享 scheme） | `ios-device-proxy/DeviceProxy.xcodeproj/` | ✅ 已写（结构自检通过，未在 Xcode 打开过） |
| 3 | 服务器侧最小 listener + go-ios 对接 harness（Go） | `ios-device-proxy/harness/` | ✅ 已写，`go test ./...` 通过 |
| 4 | 构建 recipe（archive 下载源 → xcodebuild → unsigned.ipa） | `user_platform/routes_build.py::DEVICE_PROXY_RECIPE` | ✅ 已接 |
| 5 | 本结论页 | `docs/ios-device-proxy-verification-result.md` | ✅ 骨架 |
| 6 | **操作手册（照着做）** | `docs/ios-device-proxy-howto.md` | ✅ |

**V4–V7 的前置缺口（2026-10-14 查 go-ios v1.3.2 源码确认）**：CLI 的
`--address`/`--rsd-port` 路径仍要求设备在 usbmuxd 列表里（无 USB 直接退出），
且配对逻辑（`ManualPair`/`verifyPair`/SRP/TLV，~1200 行）**全部未导出**、入口走 mDNS。
所以 V4–V7 需先给 go-ios 打 ~20 行补丁（`ManualPairAndConnectToTunnelAtAddr`）或把配对
协议移植进 harness——两条路都可行，都不在本轮交付内。**V1–V3 + V4 前置面
（`-probe-pair` 的 RSD checkin）今天即可上机跑。**

## 2. 构建路径（mac 节点）

app 源码随主仓走，**不单独建仓**：recipe 用 `archive` 源从 GitHub codeload 拉主仓
tarball，`source_subdir=ios-device-proxy` 指到子目录。构建节点上：

```
xcodebuild -project DeviceProxy.xcodeproj -scheme DeviceProxy \
  -destination 'generic/platform=iOS' -derivedDataPath build \
  CODE_SIGN_IDENTITY='' CODE_SIGNING_REQUIRED=NO CODE_SIGNING_ALLOWED=NO
mkdir -p Payload && cp -R build/Build/Products/*-iphoneos/DeviceProxy.app Payload/
zip -qry unsigned.ipa Payload
```

产物 unsigned.ipa 由运营方下载后走 go-ios/ASC 路径重签安装（与 WDA runner 同款）。
**触发**：项目页「构建」tab → recipe「设备代理验证 app」→ 选 mac 节点 → 开始构建。

## 3. 验证步骤与实测（真机跑完后逐行填）

| # | 步骤 | 期望 | 判定 | 实测输出 |
|---|---|---|---|---|
| V1 | app 拨号连服务器 | 服务器 accept | ⏳ | （harness 打印 `[V1] app connected from …`） |
| V2 | app 连**本机局域网地址**的 `remoted` 端口 | 连接建立 | ⏳ **关键①** | （`[V2] relay established → device <ip>:<port>` 或 errno） |
| V3 | 服务器经代理完成 RSD 握手 | 拿到服务列表 | ⏳ **关键②** | （`[V3] RSD handshake OK: udid=… services=N`） |
| V4 | 服务器发起 pair（首次） | **手机弹「信任此电脑」** | ⏳ **关键③** | （真机屏幕 / harness 日志） |
| V5 | 用户点信任 → 隧道建立 | 拿到隧道地址+RSD 端口 | ⏳ **关键④** | （tunnel address / rsd port） |
| V6 | 经隧道连 `testmanagerd` → 拉起 DeviceKit | `authorized=true` + 12004 可达 | ⏳ **关键⑤** | （testmanagerd 响应） |
| V7 | 下发一次 `device.io.tap` | 手机屏幕响应 | ⏳ **终判** | （屏幕截图 / 响应） |

**只要 V2 或 V4 失败，H 即证伪，方案终止。**

## 4. 怎么跑（给上机的人）

```sh
# 1) 服务器侧起 harness（探针模式，V1–V3）
cd ios-device-proxy/harness && go build -o harness .
./harness -listen :9999            # 或 -probe-pair 附带 V4 面
# 2) 手机装 app、填 <服务器IP>:9999、点「连接」
# 3) 看 harness 日志：V1→V2→V3 逐级打印；失败点直接给 verdict 与 errno
# 4) V4 起（pair + 隧道 + tap）：-bridge-listen 模式让未改动的 `ios` CLI 走桥接
```

## 5. 已知风险（沿用规格 §8，真机验证时逐条确认）

- **本地网络权限**：连局域网地址会弹「查找并连接本地网络上的设备」，首次必须允许。
- **iOS 18.7**：走的是 18.2+ 的 **TLS-PSK TCP 隧道**（QUIC 已移除），非 17.0–17.3 分支。
- **配对身份**：代理下 host 是**服务器**，设备信任的是「服务器这台 host」——正是 V4 要验的。
- **app 后台**：验证阶段保持前台；产品化才需要 Network Extension。

## 6. 本轮已排除/修正的口头结论

- 规格 §8 已记：此前两次口头结论（「17.4 不行」「app 不行」）都是错的/未验证的，
  以代码事实为准。本页不预设结论。

## 7. 未做（明确不在本轮范围）

- app 后台常驻（Network Extension）。
- 服务器侧「mDNS 发现 + 自动隧道」升级（本轮 harness 是手动端口）。
- 与现有 `nodes/` 的集成点设计。
- **pbxproj 未在真 Xcode 打开过**（本机无 macOS）：上机第一步建议先
  `xcodebuild -list -project DeviceProxy.xcodeproj` 确认工程可解析；若报错，
  用 `xcodegen generate`（`project.yml` 已备）重建工程。
