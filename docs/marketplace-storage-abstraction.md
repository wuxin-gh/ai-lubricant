# 市场存储抽象：统一源模型（源实体 × 模块选择矩阵 × 直链优先）

> 定稿 2026-11-08（同日两次演进：多源抽象 P0~P3 → 统一源模型重构）。目标：
> 市场数据、MCP/Skill 包体、控制程序发行物可以分别绑定到可配置的下载/上传源。
> **最终形态：配置收敛为「源实体 + 模块→源选择矩阵」，读写共用一份配置，
> 读严格不兜底。** 官方源（GitHub 官方市场仓）内置开箱即用，自定义源由管理员添加。
> 早期 P0~P3 的能力（6 类后端、relay 直链优先回落中转、镜像、failover、直链健康度
> 降级、消费端 URL 绝对化、管理 UI）全部保留；zone 语义已被模块矩阵收编为内部投影。

## 0. 已定决策

| 决策点 | 结论 |
|---|---|
| 配置模型 | **源是实体**（官方内置 `official` + 自定义任意多，type 含 github/local/webdav/s3/pan123/pan189/aliyundrive）；**9 个市场模块**（mcp/plugins/skills/channels/prompts/node-versions/mobile-versions/device-control-versions/server-versions）**各自绑一个源**（blob key `marketplace_sources`） |
| 读写共用 | 模块绑哪个源，发布写入、市场拉取、升级下载全走它；不再是写侧/消费侧两套坐标，也不是散的 .env token 配置 |
| 读语义 | **严格按选择，不兜底**：所选源不可用即该模块不可读，不回落官方源 |
| 源选择粒度 | 按模块（用户拍板；非按条目/按区域） |
| 自定义 GitHub 仓 | type="github"：repo_url/token/branch，与官方源同实现不同坐标 |
| SSO/自建源 | S3 兼容对象存储（阿里云 OSS/MinIO/COS/R2 走 `s3`）与网盘类（123/189/阿里云盘） |
| 网盘类下载消费 | **直链优先，失败回落中转**：对外恒为稳定平台 URL，内部 302 到直链（TTL 缓存），失效回落流式中转 |
| 镜像 | 源条目的 `mirror` 字段（写后异步复制；读不用） |

## 1. 现状（被抽象的三条写链路 + 两条读链路）

写侧：
1. 市场数据 JSON（index/items/manifests）→ `MarketplaceGitHub`（`user_platform/marketplace/github.py`）写 market 仓 Contents API；PG `marketplace_items` 是编辑真相源，GitHub 是发布镜像。
2. MCP/SKILL 等内容包体资产 → 与市场数据混在同一 market 仓路径下入仓。
3. 控制程序二进制 → 4 个独立仓 GitHub Releases（`release_repos.py`：nodes/mobile/device-control/server），由 `upload_jobs.py` + `admin_router` 的 `upload_*versions` 路由上传。

读侧：
1. 版本发现：4 个 `*_release_catalog.py` 都用 `urls.consumer_raw_url("<zone>-releases/version.json")` 拉元数据；市场条目经 `consumer_cache.py`。
2. 资产下载：`render_asset_download_url()` 按 `repo_path` 渲染 raw 直链；服务端 `node_release_sync.py` 定时下载节点二进制到 `nodes/dist/`，节点/手机端一律从服务端取（消费端已不直连源）。

**关键事实**：消费端（节点、手机 App、浏览器）已全部收口到服务端。抽象只需替换服务端内部的读源/写源两侧。

## 2. 存储后端接口 `MarketStorage`

所有源实现同一接口（`MarketplaceGitHub` 是第一个实例，其余逐个补齐）：

```python
class MarketStorage(Protocol):
    async def read(self, key: str) -> str: ...            # 文本（JSON 元数据）
    async def read_bytes(self, key: str) -> bytes: ...    # 二进制
    async def write(self, key: str, data: str | bytes) -> None: ...   # 幂等覆盖
    async def delete(self, key: str) -> bool: ...
    async def exists(self, key: str) -> bool: ...
    async def list(self, prefix: str) -> list[str]: ...
    async def resolve(self, key: str) -> str | None: ...  # 稳定直链；无则 None
```

约定：
- `key` 是 zone 内的相对路径（UTF-8、正斜杠），后端各自负责映射到自己的命名空间
  （git 仓库路径 / WebDAV 路径 / bucket key / 网盘文件 ID 映射表）。
- 出站一律走 `providers.proxy_manager`（复用 per-backend `proxy_id`）。
- 错误统一 `StorageError`；异常信息绝不携带凭据。
- 能力差异用 `capabilities` 描述（是否支持 list、直链、乐观锁、分块上传），调用方按能力降级，不做 if-else 后端特判扩散。

### 首批后端清单

| backend | 类型 | 直链 | 说明 |
|---|---|---|---|
| `github` | git 仓 | ✅ raw | 平移现有 Contents API + Releases 逻辑 |
| `gitee` | git 仓 | ✅ raw | 现有消费侧镜像转正式后端 |
| `webdav` | 三方文件管理 | ✅ | Alist/坚果云/自建 NAS 等，最通用 |
| `s3` | 对象存储 | ✅ | MinIO/OSS/COS/R2，endpoint+ak+sk 配置 |
| `local` | 本地目录 | ✅（服务端绝对地址） | 内网部署零依赖兜底 |
| `pan123` | 网盘 | ⏱ 时效直链 | OpenAPI，直链带签名会过期 → 302 + 回落 |
| `pan189` | 网盘 | ⏱ 时效直链 | 天翼云盘，同上 |
| `aliyundrive` | 网盘 | ⏱ 时效直链 | 阿里云盘开放平台，同上 |
| `http_generic` | 只读源 | ✅ URL 前缀 | 纯消费场景：`<base>/<key>` 约定路径 |

## 3. 文件分区（历史）与现行：模块 → 源

早期按 zone（meta / mcp-skill / control）分区绑定；**统一源模型后 zone 降为内部
投影，管理端不再暴露**。现行配置 = 9 个市场模块各自绑一个源：

| 模块 | 内容 | 源内 key 布局 |
|---|---|---|
| mcp / plugins / skills / channels / prompts | 市场条目与包体 | `modules/<module>/index.json`、`items/<id>.json`、入仓包体 |
| node-versions / mobile-versions / device-control-versions / server-versions | 控制程序发行物 | `<kind>-releases/<version>/manifest.json`、`version.json`、`files/<资产>`；二进制在 github 型源落 Release（tag `<kind>-v<version>`），其它型源落 `<kind>-releases/<version>/files/` |
| （全站） | marker | `marketplace.json`——**每个源一份**，modules 集合 = 绑定到该源的模块 |

blob：`marketplace_sources` = `{"sources":[自定义源…], "modules":{9模块: 源id}}`；
official 内置不落库（env 合成）。旧 `marketplace_storage`（backends+zones）读时
一次性迁移，不回写。

## 4. 寻址与校验

manifest/asset 的存储真相从 `repo_path` 升级为后端无关引用：

```json
{ "storage_backend": "<源id>", "zone": "control",
  "storage_key": "node-releases/<ver>/files/<filename>",
  "digest": "sha256:…", "size_bytes": … }
```

- github 型源（官方/自定义仓）不带三字段，manifest 与 P0 逐字节同形态。
- validator：无 repo_path **且无 storage_key** 才要求 HTTPS download_url；
  storage_key 校验安全相对路径。
- 下载地址：后端配 `public_base` → 直链；否则渲染 relay 站内路径
  `/api/v1/public/storage/<backend_id>/<zone>/<key>`，消费端经
  `urls.absolute_download_url` 自动补 origin（**零配置**：请求上下文的
  `request.base_url` 优先——从哪个地址访问平台就从哪下载；后台任务回落
  网关 env 或回环自拼）。

## 5. 下载消费：稳定平台 URL + 302 直链优先 + 回落中转

对外只渲染一种地址：`/api/v1/public/storage/{backend_id}/{zone}/{key...}`。该端点内部流程：

1. **健康度检查**：该 backend 直链滑动窗口（20样本/10min）失败率 >50% 且样本 ≥5
   → 冷却 5min 恒中转，到期自动恢复；
2. 直链解析：`resolve_direct_url()`（网盘 OpenAPI 实时解析，TTL 60s）→
   `direct_url()`（public_base 静态，TTL 120s）→ 命中即 **302**（可选条目级
   `direct_link_probe` HEAD 预检，默认关）；
3. 均无/失败 → 流式中转（local 流文件；s3/webdav 带认证出口流式透传）。

消费端永远只见平台 URL。`direct_health_snapshot()` / `reset_direct_health()` 供管理端。

## 6. 写链路与读链路（统一后）

- **发布**：publisher 按模块走 `module_storage(module)`（写完包 `MirroringStorage`
  异步复制到源条目的 `mirror`）；四条上传线（node/mobile/device-control/server）
  走 `module_release_backend(module)`，asset 上传成功后 `_schedule_control_mirror`。
- **消费读**：`consumer_cache` 按路径推导模块 → `module_storage(module)`；
  四个 release catalog、channels 目录、admin 渠道导入点同款切换；
  **严格按选择不兜底**；marker 回落 official（全站聚合语义）。
- **bootstrap/resync**：按源分组，每源只读绑定到它的模块。
- 并发写：GitHub 有 sha 乐观锁；其它源没有——PG 真相源 + job 队列串行化兜底。
- 网盘大文件：OpenAPI 分块上传（123/阿里云盘/天翼各自实现，md5 秒传判定）。

## 7. 配置与凭据

DB 主配置 blob `marketplace_sources`（旧 `marketplace_storage` 读时迁移，不回写）：

```json
{ "sources": [ { "id": "my-minio", "type": "s3", "name": "自建MinIO",
                  "endpoint_url": "…", "bucket": "…", "proxy_id": "",
                  "direct_link_prefer": true, "mirror": "official" } ],
  "modules": { "mcp": "official", "plugins": "official", "skills": "official",
               "channels": "official", "prompts": "official",
               "node-versions": "official", "mobile-versions": "official",
               "device-control-versions": "official", "server-versions": "official" } }
```

- 凭据只存服务端（DB blob / `.env`），接口一律不回显（`__set__`/`""`）；
  网盘凭据同口径；编辑留空保留旧值。
- official 内置不落库：坐标 `MARKETPLACE_REPO_URL`/`MARKETPLACE_GITHUB_TOKEN`
  从 env 合成，分支 `github_branch` 存 DB 可改。
- 管理端「资源中心 → 存储源」：**模块→源选择矩阵（9 行下拉）+ 源列表
  （官方只读卡 + 自定义卡片/动态字段表单）+ 连通性测试**；旧 zone 概念不暴露。
- 热更新：保存即生效（发布/消费读都按调用时点读配置）。

## 8. 分期落地

| 期 | 内容 | 验收 | 状态 |
|---|---|---|---|
| P0（行为零变化） | `MarketStorage` 接口 + `github`/`gitee` 后端平移全部现有读写；zone 常量与现有路径一一映射；旧 `repo_path` 兼容寻址 | 全量现有测试不改断言通过；发布/下载/升级链路行为不变 | ✅ 2026-11-08：`user_platform/marketplace/storage.py`（接口 + `GitHubContentsStorage` + `GitHubReleaseBackend` + zone 注册表）；四条上传线（node/mobile/device-control/server）改走 `release_backend(kind)`；publisher/bootstrap/routes `_client()` 收口 `meta_storage()`；`routes_resources` 读 manifest 走注册表。测试 `tests/test_marketplace_storage.py` + 既有 142 测试全过。离线脚本（script/*.py）仍直用 github 模块，属运维工具不在运行时链路 |
| P1（第一个非 GitHub 源） | `local` + `webdav` + `s3` 后端；稳定平台 URL 端点（302 直链 + 回落中转）；控制程序 zone 可切换 | 节点包可从 MinIO/WebDAV 发布并安装成功，sha256 校验通过 | ✅ 2026-11-08：三组后端 `storage_local/webdav/s3.py`（S3 手写 SigV4，零新依赖；出站全走 proxy_manager）；配置层 `storage_config.py`（DB blob `marketplace_storage`，凭据对外脱敏 `__set__`/""，编辑留空保留旧凭据，被绑定 backend 拒删，`direct_link_prefer` 缺省 True）；中转端点 `storage_relay.py` 常驻挂载 `GET|HEAD /api/v1/public/storage/{backend_id}/{zone}/{key}`（302 直链 TTL 缓存 120s/512 条 → 回落流中转：local 流本地文件、s3/webdav 走带认证出口流式透传；`..`/反斜杠/空段 → 400）；寻址：非 github 后端 upload_asset 返回 `storage_key`，asset 落库加 `storage_backend/zone/storage_key` 三字段 + relay download_url（public_base 直链优先），github 路径 manifest 逐字节同 P0；validator 放宽「无 repo_path 且无 storage_key 才要求 HTTPS download_url」+ storage_key 安全校验；基类 `ReleaseBackend.backend_id` 注册表注入。测试：test_marketplace_storage{,_backends,_assets}.py + test_storage_relay.py，相关 13 文件 218 测试全过。遗留：消费端按 origin 拼相对 relay URL；直链失败率自动降级恒中转留 P3 |
| P2（网盘源） | `pan123`/`pan189`/`aliyundrive` 后端（分块上传 + 直链解析 + TTL 缓存 + 回落中转） | 123网盘发布节点包 → 手机端经平台 URL 安装成功，直链过期自动回落 | ✅ 2026-11-08：三盘后端 `storage_pan123.py` / `storage_pan189.py` / `storage_aliyundrive.py`（各含 MarketStorage + ReleaseBackend；分片上传、md5 秒传判定、path→fileID 进程内缓存、token 缓存+预刷新+单飞；出站全走 proxy_manager）；`storage_config.py` 注册三类型（必填字段校验 + 新增凭据键映敏：refresh_token/client_secret/app_secret/access_token）；relay 直链升级为两级（`resolve_direct_url` 实时 OpenAPI 解析 60s TTL → `direct_url` 静态 120s → 流中转，解析失败恒回落不 500）；管理 API `storage_admin.py`（backends CRUD + zone 绑定 + 连通性探针，`/api/v1/marketplace/storage/*`，鉴权复用 `_require_admin`）；`_new_storage_for/_new_release_for` 三盘 dispatch 接线。测试 test_marketplace_storage_pan123/pans/test_storage_admin + 全量 storage 套件 **257 全过**。⚠️ 三盘 API 细节按训练知识实现（官方文档本轮无法联网核实）：关键端点/分片上限/响应字段已集中为模块头部常量与注释，**上线前必须用真实凭据联测校准一次**（连通性探针即可验证） |
| P3（运维面） | 镜像复制、failover、存储源管理 UI、连通性测试 | 主源写成功镜像源可见；主源宕机 resync 走镜像源 | ✅ 2026-11-08：镜像+failover（`zones` 绑定值扩为逗号串 `"主源,镜像"`，`storage_config.get_zone_binding`→(primary,mirrors)；`FailoverStorage` 读主源失败（非 404）试镜像、写删恒打主源；`storage_mirror.py`：`schedule_mirror` 内存队列+惰性 drain+失败重试一次，`MirroringStorage` 包装写后入队——publisher 已包、routes 四条上传线 `_schedule_control_mirror` 已挂）；存储源管理 UI（资源中心「存储源」tab：六类后端动态字段表单+凭据 `__set__` 回显留空保留+zone 绑定+连通性测试）；消费端 relay URL 绝对化（`urls.absolute_download_url`，nodes_service 升级帧/脚本 + server 下载侧 + consumer 三视图透出收口）；直链失败率自动降级（relay `_DirectHealth` 滑动窗口 20样本/10min，失败率>50%样本≥5 → 冷却 5min 恒中转，冷却后自动恢复，`direct_health_snapshot`/`reset_direct_health` 导出）。测试 291 全过。遗留：消费端 302 后下载失败服务端不可观测（降级不覆盖，需消费端回报通道）；镜像队列内存态重启即丢；网盘 API 仍需真实凭据校准 |
| R（统一源模型重构） | 配置收敛为「源实体 + 模块→源选择矩阵」，读写共用一份配置，读严格不兜底；官方源内置；**下载地址 origin 自动推导零配置** | 管理端一份配置显示源与矩阵；发布写入/市场拉取/升级下载同源；不新增任何必配 env | ✅ 2026-11-08（四 fork agent 并行 + 主会话合并核对）：R1=配置层重写（blob `marketplace_sources`：sources+modules 矩阵，official env 合成不落库，type=github 自定义仓，旧 zones/backends 读时迁移+双向 shim，凭据脱敏口径沿用）；R2=注册表按模块路由（`module_storage(module)`/`module_release_backend(module)`/`module_source_id(module)`，`GitHubRepoStorage`/`GitHubRepoReleaseBackend` 自定义仓实现，publisher 按模块源发布+marker 按源（每源一份，modules=绑定到该源的模块），mirror 改为源条目 `mirror` 字段 `schedule_mirror_for_source`，bootstrap 按源分组）；R3=消费读侧切换（consumer_cache 按路径推导模块→绑定源、四个 release catalog/channels 目录/admin 渠道导入点同款；读严格不兜底；`consumer_raw_url` deprecated）；R4=管理 API 重构（`GET /config`、`PUT /config/modules/{module}`、`POST/DELETE /sources`、`POST /sources/{id}/test`）+ 前端面板重构（模块→源 9 行矩阵 + 官方只读卡/自定义卡 + 动态字段表单含 github 仓类型）。合并核对：R4 曾自补 storage_config 源模型层、R1 完整重写覆盖——已验证三方签名一致（admin 引用零缺失、storage 探测口命中、official 内置约定对齐）。**321 测试全过** |
| R+（配置全部 UI 热更新） | 用户拍板：**人为配置、保存即生效，不做 env 冷启动**；官方源坐标与平台对外地址都在管理端改 | 不碰任何 env 即可完成全部配置 | ✅ 2026-11-08：`marketplace_sources` blob 增 `official`（repo_url/branch/token 覆盖）与 `public_base`（平台对外地址）；`official_source()/_official_plain()` 读 DB 覆盖优先、env 兜底（零配置开箱不变）；官方源被覆盖时 `storage._builtin_entry` 让注册表按条目实例化（GitHubRepoStorage/GitHubRepoReleaseBackend），未覆盖仍走 env 内置；`urls.storage_public_base()` 优先 DB `public_base`；`absolute_download_url` 无请求上下文时依次回落网关 env / 回环自拼（node_release_sync）；管理端点 `PUT /config/settings`（official+public_base 合并更新，token 留空保留旧值）；前端「存储源」页新增「官方源与平台地址」卡片（仓库地址/分支/token/对外地址 + 保存即生效）。后端 114 测试全过；前端 tsc 新增 0 错、eslint 干净 |

## 9. 风险与对策

- 网盘 OpenAPI 频控/上传上限 → 分块上传 + job 队列串行 + 失败退避（对齐 `node_release_sync` 退避语义）。
- 直链探测抖动 → HEAD 预检（可选）+ TTL 缓存 + 失败率超阈值自动降级恒中转。直链解析失败**不缓存否定结果**——刚配凭据/刚上传完不会被旧失败挡住。
- 读严格不兜底 → 所选源不可用该模块不可读。这是用户拍板的语义（可控、不猜）；缓解手段是源条目配 `mirror`（写冗余）与部署前连通性测试。
- 网盘 API 版本漂移 → 三盘的端点/分片上限/字段名集中为模块头部常量；上线前用管理端连通性探针（`POST /api/v1/marketplace/storage/sources/{id}/test`）做真实凭据校准。
- 并发写无乐观锁（非 github 源）→ 发布 job 串行 + PG 真相源兜底（现状机制不变）。
- 存量部署迁移 → 旧 `marketplace_storage` blob 读时一次性迁移；未配置任何源时 9 模块全绑 official，行为与旧 github 默认一致。
