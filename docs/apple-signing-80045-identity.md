# Apple ID 登录 -80045 的真因与修复

> 适用：Apple ID 免费签名（`user_platform/apple_signing/`）。配套
> `docs/anisette-servers.md`、`tools/probe_gsa_identity.py`。

## 一句话结论

**-80045 不是公共 anisette 服务器共享限流**（此前误判，已纠正），而是我们代码里
`X-Mme-Client-Info` 硬编码成了 **Mac+Xcode 身份**——自 2026-10-12 起 Apple 对
这种身份一律第一个请求就回 -80045。**改成 Windows 身份即解**。

## 根因（iPASide CHANGELOG 实锤 + 本仓实测）

iPASide v1.2.x CHANGELOG 记载（`github.com/pwnapplehat/iPASide`，本仓签名引擎
移植自它）：

> 自 2026-10-12 起，Apple 的 sign-in 服务器对**每个账号、每个网络**的第一个请求
> 就回 -80045。原因：anisette 数据由 Apple 的 **Android 库**生成，但请求里
> `X-Mme-Client-Info` 报的却是 **Mac+Xcode 身份**——身份对不上，Apple 拒。
> AltStore / SideStore / iloader 一起中招。iPASide 改成对**所有 Apple 服务**都
> 发 Windows 身份后恢复。

本仓实测（`tools/probe_gsa_identity.py`，用不存在的账号打 `gsa.apple.com`
的 SRP init，与 iPASide 同款安全验证法）：

| X-Mme-Client-Info | 结果 |
|---|---|
| `<Mac15,7> <macOS;27.0;26A5378j> <... akd/1.0>`（**原代码**） | ❌ -80045 |
| `<Windows> <Windows;10.0;19045> <... akd/1.0>` | ✅ -20970「账号信息有误」= 身份被接受 |

## 修复

`user_platform/apple_signing/gsa.py` 定义常量 `CLIENT_INFO_WINDOWS`（Windows
10 build 19045），三处身份（gsa / developer / remote_anisette）统一引用它，
对所有 Apple 请求（gsService / mid provisioning / 2FA / developerservices2）
发同一个 Windows 身份。akd token（`com.apple.akd/1.0`）保持不变——被 Apple
edge drop 的是 `com.apple.dt.Xcode` token，本来就没用。

重启 main 即生效，不用重新打包节点。

## 2026-11-13 更新：规则再次翻转 → 改为身份自适应

同一套探针重测发现风向又变了：`GsService2` 对 **Windows** 身份直接回 WAF 的
HTML 403（不是 GSA plist 应答），而 **Mac** 身份能正常拿到 plist。同时
mid provisioning 端点（`midStart/finishMachineProvisioning`）自这次起**只要
Mac 身份**——Windows 身份被回 HTTP 401 / ec=-29003「environment mismatch」，
直接导致远程 anisette **无法补办**（拿不到 ptm/tk），是 2026-11-13 登录 503
的第二层根因。

因此不再硬编码单一身份：

| 请求域 | 身份 |
|---|---|
| GSA 登录（gsService / 2FA / developerservices2） | **自适应**：Windows 先行，遇 WAF HTML / ec=-80045 自动换 Mac 重试一次并 sticky（`gsa._switch_identity`） |
| mid provisioning（URL bag / midStart / midFinish） | **Mac 固定**（`gsa.CLIENT_INFO_MAC`，见 `remote_anisette._base_request_headers`） |

`developer._headers` 跟随 `gsa._ACTIVE_IDENTITY`（同 session 不换身份），并且
不再透传本地 anisette 库自带的 `X-MMe-Client-Info`（避免同一个请求出现两份身份）。

回归测试：`tests/test_apple_gsa_identity_adaptive.py`（身份切换 sticky / WAF 重试 /
-80045 重试 / 普通错误不重试 / 双 WAF 只重试一次 / -45061 自动补办 / provisioning
用 Mac 身份）。

## 已排除的旧误判

- ~~公共 anisette 服务器 `ani.sidestore.io` 指纹共享被限流~~：实测同一套
  anisette 头，只换身份串，-80045 立刻消失。跟服务器无关。
- ~~后台有进程自动登录~~：GSA 密码登录只在 `routes_ios.py` 两个 HTTP 端点。
- ~~每次请求重新 anisette provisioning~~：有稳定缓存（`anisette.bin` /
  `anisette_v3_state.plist`）。

## 工具

`tools/probe_gsa_identity.py` —— 身份探针。Apple 若再改规则，改它重测即可：
对每个候选 `X-Mme-Client-Info` 打一次 SRP init，-80045 = 该身份仍被拒，
其它错误码 = 身份被接受。

## 2026-11-23：anisette 头必须进 HTTP 头（第三次 WAF 规则变更）

11-16 自动重登成功、11-21 起所有 GSA 登录请求被边缘回 HTML 503/403，且身份
自适应（Windows↔Mac）救不回来。逐头排除法定位根因：

- **Apple 边缘 WAF 对 `POST /grandslam/GsService2` 要求 anisette 三头出现在
  HTTP 请求头里**——只随 cpd 走 body（isideload 1.2.x 之前的做法）会被 503 拦。
  缺 `X-Apple-I-MD-M` 必拦；带齐 MD / MD-M / Device-Id（+RINFO）立刻放行。
- **不是 IP 被封**：裸请求（无 CI 头）能拿 401/403/404 正常应答；lookup 端点
  一直 200；换出口（本机直连 / 代理 108.181.5.105）结果相同。
- 复现矩阵见当日探针：CI 头 + 无 anisette HTTP 头 → 503；加 `X-Apple-I-MD-M`
  → 200 正常 plist。假账号随即拿到 GSA 错误码（-1 / -22410，不再是 WAF HTML）。

修复：`gsa._gs_request` 每次 POST 合入 anisette HTTP 头（`_anisette_http_headers`，
与 `_twofa_headers` 同口径）。真账号 end-to-end 登录验证通过（authenticated）。

同日另外两项加固（防误报）：
- 非 plist 应答 / 网络异常 → 新异常 `GsaTransientError`（GsaError 子类）：
  物化/自动重登按「瞬断」处理——不标 `session_expired`、不发「请重新登录」，
  HTTP 503；自动重登按 5 次 × 30s 退避重试。
- 手动登录端点 GsaTransientError → 503（不再映射成 400 让人误判密码错）。

回归：`tests/test_apple_gsa_identity_adaptive.py`（anisette HTTP 头断言 ×2）、
`tests/test_ios_signing_apple_id.py`（WAF 503 ≠ 会话过期）。
