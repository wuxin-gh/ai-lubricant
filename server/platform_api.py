"""平台对外接口（/platform/v1）：渠道配置、上游模型与账号信息的受限读写。

鉴权用平台接口密钥（server/platform_api_keys.py），与 /admin 的会话鉴权完全隔离：
这里不认 admin 会话 cookie、也不认 Bearer admin token。权限作用域：

* channels:read            — GET /channels、GET /channels/{name}、GET /channels/{name}/models
* channels:write           — PUT /channels/{name}（基础配置窄写 + 代码渠道源码替换）
* providers:create         — POST /channels（新增供应商；代码渠道需叠加 channels:write）
* models:upstream           — GET /channels/{name}/upstream-models（拉上游全量模型）
* accounts:read            — GET /channels/{name}/accounts（受限账号视图，只读）
* accounts:test            — POST /channels/{name}/accounts/test（发送测试，会打上游）
* accounts:actions         — POST /channels/{name}/accounts/{account}/actions/{action_id}
                              与 .../refresh-auth（签到 / 刷新账号信息等单账号动作）
* accounts:write           — PUT /channels/{name}/accounts/{account}、POST /channels/{name}/accounts
                              （修改 / 新增账号；账号视图返回**全量内容**，含凭据）
* channels:delete          — DELETE /channels/{name}（删除渠道，不可恢复）

安全边界：
* 账号接口只吐「状态 / 限额 / 脱敏账号名 / 刷新信息 / 签到 / 额度」，凭据字段一个不出；
* 账号名按 ``mask_username`` 脱敏（最多保留前 2 位，其余 ***），备注名同样处理；
* 账号寻址用不透明 ``ref``（``acct_<sha256>`` 截断），也接受调用方自持的明文 username；
  响应里不回显明文账号名（错误文案里的账号名同样替换成脱敏形态）；
* 测试与动作接口会**打上游并改变账号状态**（签到领额度 / 刷新换票 / 解除冻结），
  因此各自独立 scope，不与只读的 accounts:read 合并；
* 渠道详情按白名单返回字段，运行时/调度内部明细不对外；
* 写接口复用 admin 的归一化与热更新逻辑。
"""
from __future__ import annotations

import hashlib
import re

from fastapi import APIRouter, Depends, HTTPException

import admin as _admin
from platform_api_keys import require_platform_key, require_scope, scope_catalog

router = APIRouter(prefix="/platform/v1", tags=["platform-api"])

# 详情接口的白名单字段：只吐「渠道配置」本身，不吐源码 / 运行时 / 调度内部明细。
_CHANNEL_DETAIL_FIELDS = (
    "id", "name", "enabled", "remark", "tags", "website_url", "icon",
    "type", "custom_channel", "builtin_type",
    "base_url", "models_path", "image_path", "video_path", "speech_path", "embeddings_path",
    "chat_protocols", "chat_protocols_error",
    "account_priority", "account_weight", "auto_update_models",
    "model_id_rewrite_rules", "timeout", "retry_count", "extra_retry_status_codes",
    "health_check", "scheduled_test", "task_schedules", "channel_config",
    "rate_limit", "billing_mode", "price_remark",
    "cdp_client_mode", "cdp_fixed_client_id", "cdp_scope_mode",
    "cdp_scope_user_ids", "cdp_scope_client_ids",
    "models_synced_at", "models_updated_at", "models",
    "code",  # 代码渠道源码回读（编译校验/下发核对用；明文，与 admin 贴码页同面）
)


def _channel_summary(name: str, cfg: dict, models: list[str]) -> dict:
    """列表条目：渠道配置摘要，不含账号数量/凭据/源码。"""
    summary = _admin._provider_lite_response(name, cfg, models)
    summary["base_url"] = cfg.get("base_url")
    summary["website_url"] = cfg.get("website_url", "")
    summary["auto_update_models"] = cfg.get("auto_update_models", True)
    summary["updated_at_ts"] = _admin._provider_updated_at_ts(cfg)
    return summary


def _channel_detail(name: str, cfg: dict) -> dict:
    """详情：从 admin 的基础配置响应里按白名单裁剪。"""
    full = _admin._provider_base_response(name, cfg)
    return {key: full.get(key) for key in _CHANNEL_DETAIL_FIELDS}


@router.get("/scopes")
async def list_scopes(key: dict = Depends(require_platform_key())):
    """当前平台支持的全部权限作用域（用于对接方自检与文档生成）。"""
    return {"scopes": scope_catalog()}


@router.get("/channels")
async def list_channels(key: dict = Depends(require_scope("channels:read"))):
    """渠道列表（只读）。"""
    provider_configs = await _admin.config.Config.get_providers()
    models_map = _admin._build_provider_models_map()
    names = sorted((provider_configs or {}).keys())
    return {
        "channels": [
            _channel_summary(name, provider_configs.get(name, {}), models_map.get(name, []))
            for name in names
        ]
    }


@router.get("/channels/{name}")
async def get_channel(name: str, key: dict = Depends(require_scope("channels:read"))):
    """单个渠道的配置详情（不含账号与源码）。"""
    cfg = await _admin._read_provider_base_config(name)
    return _channel_detail(name, cfg)


@router.get("/channels/{name}/models")
async def get_channel_models(name: str, key: dict = Depends(require_scope("channels:read"))):
    """渠道的模型目录（只读）。"""
    await _admin._read_provider_base_config(name)  # 不存在则 404
    return {"name": name, "models": _admin._provider_models(name)}


# 渠道源码写入的护栏（2026-12-08 起允许 channels:write 带 code）：
#   1. 只允许替换**已存在的代码渠道**（builtin_type == "code"），不能新建；
#   2. 下发前必须通过 providers.code_loader.load_code_provider_class 编译校验，
#      不通过直接 400、不落库——坏代码进不了运行池；
#   3. 长度上限（与 admin 贴源码同量级）；
#   4. 写入照旧落 provider_code_revisions（可回滚）+ 审计日志（actor=platform-key:…）。
# 注意：放开等于持 write 密钥可改服务端执行的 Python；这把密钥要按「能登录服务器」
# 的级别保管。若要更窄的授权面，管理页可以单独发不带 write 的 read 密钥。
_CODE_MAX_BYTES = 4 * 1024 * 1024



@router.post("/channels")
async def create_channel(
    data: dict,
    key: dict = Depends(require_scope("providers:create")),
):
    """新增供应商（内置模板或自定义渠道）。

    凭据不通过平台密钥写入：payload 里的 accounts 一律剔除（响应里 accounts_dropped=true）。
    创建代码渠道（builtin_type=code + code）需要**同时**具备 channels:write（与「可替换
    已有代码渠道源码」同一道门），且源码先过编译校验与 4 MiB 体积上限，失败不落库。
    """
    if not isinstance(data, dict):
        raise HTTPException(status_code=400, detail="供应商配置必须是对象")
    payload = dict(data)
    dropped_accounts = payload.pop("accounts", None) is not None
    source = payload.get("code")
    if source is not None:
        if "channels:write" not in (key.get("scopes") or []):
            raise HTTPException(
                status_code=403,
                detail="创建代码渠道需要同时具备 channels:write（源码会在服务端执行）",
            )
        if str(payload.get("builtin_type") or "") != "code":
            raise HTTPException(status_code=400, detail="只有 builtin_type=code 的供应商才允许带 code")
        if not isinstance(source, str) or not source.strip():
            raise HTTPException(status_code=400, detail="code 必须是非空字符串")
        if len(source.encode("utf-8")) > _CODE_MAX_BYTES:
            raise HTTPException(status_code=413, detail="code 超过 4 MiB 上限")
        from providers.code_loader import load_code_provider_class, CodeChannelError  # noqa: PLC0415
        try:
            # 用占位名做编译校验：真正落库名由 admin 的自动命名决定，先拦语法/加载错误，
            # 避免写进一条坏渠道再回滚。
            load_code_provider_class("platform_create_preview", source)
        except CodeChannelError as exc:
            raise HTTPException(status_code=400, detail=f"渠道源码编译失败，未创建：{exc}")

    actor = f"platform-key:{key.get('id')}:{key.get('name') or ''}"
    result = await _admin._create_provider_from_config(
        payload, token=actor, is_admin=True, user_id=None, log_action="platform_create_provider"
    )
    if dropped_accounts:
        result = {**result, "accounts_dropped": True}
    return result

@router.put("/channels/{name}")
async def update_channel(
    name: str,
    data: dict,
    key: dict = Depends(require_scope("channels:write")),
):
    """更新渠道基础配置（窄写，不影响账号池）；带 ``channels:write`` 的密钥可替换代码渠道源码。

    复用 admin 的归一化 / 校验 / 热更新逻辑。``code`` 字段（仅限已存在的代码渠道）
    下发前先经 ``load_code_provider_class`` 编译校验，失败 400 不落库；成功走 admin
    同一条热更新链路（换 Provider 类 + EVENT_CHANNEL 广播 + 60s 对账）。
    """
    if not isinstance(data, dict):
        raise HTTPException(status_code=400, detail="渠道配置更新必须是对象")

    allow_code = False
    if "code" in data:
        cfg = await _admin._read_provider_base_config(name)  # 不存在则 404
        if str(cfg.get("builtin_type") or "") != "code":
            raise HTTPException(status_code=400,
                                detail="只有已有的代码渠道（builtin_type=code）才允许替换源码")
        source = data.get("code")
        if not isinstance(source, str) or not source.strip():
            raise HTTPException(status_code=400, detail="code 必须是非空字符串")
        if len(source.encode("utf-8")) > _CODE_MAX_BYTES:
            raise HTTPException(status_code=413, detail="code 超过 4 MiB 上限")
        from providers.code_loader import load_code_provider_class, CodeChannelError  # noqa: PLC0415
        try:
            load_code_provider_class(name, source)
        except CodeChannelError as exc:
            raise HTTPException(status_code=400, detail=f"渠道源码编译失败，未下发：{exc}")
        allow_code = True

    actor = f"platform-key:{key.get('id')}:{key.get('name') or ''}"
    return await _admin._apply_provider_config_update(
        name, data, actor=actor, allow_code=allow_code
    )

# ────────────────────────── 账号信息受限视图 ──────────────────────────
# 渠道账号接口只吐「状态 / 限额 / 脱敏账号名 / 刷新账号信息 / 签到 / 额度」，
# 凭据类字段一个都不出；账号名统一走 mask_username 加 *** 处理。

# 凭据类字段的键名特征：命中即整体剔除（含嵌套）。
_ACCOUNT_SECRET_KEY_PATTERN = re.compile(
    r"password|passwd|secret|token|cookie|session|api_key|apikey|credential|authorization"
    r"|access_key|private_key|signing_key|bearer|oauth|passphrase|\bkeys?\b|jwt",
    re.IGNORECASE,
)

# 额度相关字段：从刷新账号信息里挑出来单列，方便对接方直接读额度。
_QUOTA_KEY_PATTERN = re.compile(r"quota|credit|balance|remaining|remain", re.IGNORECASE)


def mask_username(username: str) -> str:
    """账号名脱敏：最多保留前 2 位，其余整体替换为 ***；长度 <= 4 则整体 ***。

    只保留前缀而不是首尾，是为了让短账号名（如 abc / abcd）不被同时暴露头尾而
    仍能被还原；长账号名也最多露出 2 位，避免按尾号区分账号时泄露尾段。
    """
    text = str(username or "").strip()
    if not text:
        return ""
    if len(text) <= 4:
        return "***"
    return f"{text[:2]}***"


#: 账号对外的稳定不透明标识前缀（`acct_<sha256 截断>`）：让只拿到脱敏账号名的
#: 调用方仍能精确寻址，又不必在响应里回显明文 username。
_ACCOUNT_REF_PREFIX = "acct_"


def account_ref(provider: str, username: str) -> str:
    """账号的对外标识：provider + username 的 SHA-256 截断，稳定且不可逆。

    同一渠道同一账号在任意次调用里得到同一个 ref；不同渠道的同名账号 ref 不同。
    ref 只用于寻址，不是凭据——但也不要拿它当密码用。
    """
    text = str(username or "").strip()
    if not text:
        return ""
    raw = f"{str(provider or '').strip()}\x00{text}".encode("utf-8")
    return _ACCOUNT_REF_PREFIX + hashlib.sha256(raw).hexdigest()[:16]


def _resolve_account(cfg: dict, provider: str, account: str) -> dict | None:
    """按 ref 或明文 username 在渠道配置里找账号行；找不到返回 None。"""
    text = str(account or "").strip()
    if not text:
        return None
    for row in cfg.get("accounts") or []:
        if not isinstance(row, dict):
            continue
        username = str(row.get("username") or "").strip()
        if not username:
            continue
        if text == username or (text.startswith(_ACCOUNT_REF_PREFIX) and text == account_ref(provider, username)):
            return row
    return None


def _scrub_identity(value, *names: str):
    """把响应里出现的明文账号名替换成脱敏形态（递归处理 dict / list / str）。

    只替换长度 >= 3 的名字：太短的名字做全文替换会把正常文案打碎，而这类账号名在
    视图里本来就已经整体 `***`。
    """
    targets = [n for n in names if isinstance(n, str) and len(n.strip()) >= 3]
    if isinstance(value, str):
        text = value
        for name in targets:
            text = text.replace(name, mask_username(name))
        return text
    if isinstance(value, dict):
        return {key: _scrub_identity(item, *names) for key, item in value.items()}
    if isinstance(value, list):
        return [_scrub_identity(item, *names) for item in value]
    return value


def _drop_account_secrets(value):
    """递归剔除账号字典里的凭据类字段（键名命中即整键移除）。"""
    if isinstance(value, dict):
        return {
            key: _drop_account_secrets(item)
            for key, item in value.items()
            if not _ACCOUNT_SECRET_KEY_PATTERN.search(str(key))
        }
    if isinstance(value, list):
        return [_drop_account_secrets(item) for item in value]
    return value


# 身份类字段：值一律按账号名脱敏（备注/邮箱/手机等同样可能等于账号名）。
_IDENTITY_KEY_PATTERN = re.compile(
    r"^(username|user_name|display_name|price_remark|remark|email|phone|mobile|login|account|nickname)$",
    re.IGNORECASE,
)


def _mask_identity_values(value):
    """把身份类字段的值按账号名脱敏（递归；只动命中键名的字符串值）。"""
    if isinstance(value, dict):
        return {
            key: (
                mask_username(item)
                if _IDENTITY_KEY_PATTERN.match(str(key)) and isinstance(item, str)
                else _mask_identity_values(item)
            )
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_mask_identity_values(item) for item in value]
    return value


def _quota_projection(info: dict) -> dict:
    return {key: value for key, value in info.items() if _QUOTA_KEY_PATTERN.search(str(key))}


def _account_full_projection(row: dict, provider: str = "") -> dict:
    """accounts:write 视角的全量账号投影：凭据保留、账号名/身份不脱敏。

    与受限视图 (`_account_projection`) 的差异：
    * username / display_name 等身份字段**明文返回**（修改账号要回显原值）；
    * 凭据类字段**不剔除**（调方要拿凭据做表单回显与迁移）；
    * 其余结构（状态 / 限额 / 签到 / 额度 / ref）与受限视图同键。
    """
    row = dict(row or {})
    username = str(row.get("username") or "").strip()
    display_name = str(row.get("display_name") or "").strip()
    row["display_name"] = display_name
    info = dict(row)
    quota = _quota_projection(info)
    return {
        "ref": account_ref(provider, username),
        "name": username,
        "display_name": display_name,
        "switch": row.get("switch"),
        "disabled": row.get("disabled"),
        "disable_reason": row.get("disable_reason"),
        "state": row.get("state"),
        "auth": row.get("auth"),
        "auth_error": row.get("auth_error"),
        "auth_checked_at": row.get("auth_checked_at"),
        "condition_kind": row.get("condition_kind"),
        "condition_reason": row.get("condition_reason"),
        "cooldown": row.get("cooldown"),
        "cooldown_reason": row.get("cooldown_reason"),
        "cooldown_remaining": row.get("cooldown_remaining"),
        "cooldown_scope": row.get("cooldown_scope"),
        "is_frozen": row.get("is_frozen"),
        "priority": row.get("priority"),
        "weight": row.get("weight"),
        "limits": {
            "rpm": row.get("rpm_limit"),
            "tpm": row.get("tpm_limit"),
            "concurrent": row.get("concurrent_limit"),
            "rpd": row.get("rpd_limit"),
            "rpm_used": row.get("rpm_used"),
            "tpm_used": row.get("tpm_used"),
            "rpd_used": row.get("rpd_used"),
        },
        "checkin": {
            "last_checkin": row.get("last_checkin"),
            "last_checkin_status": row.get("last_checkin_status"),
            "runs": row.get("checkin_runs") or {},
        },
        "quota": quota,
        "refresh_info": info,
        "full": True,
    }


def _account_projection(row: dict, provider: str = "") -> dict:
    """把 admin 的账号全量行投影成受限账号视图。

    ``refresh_info`` 是去掉凭据后的账号信息（不是账号详情）——非凭据字段由渠道
    spec 自行定义，这里保留除凭据外的全部键，避免白名单漏掉某个 spec 的新字段，
    同时又保证凭据一个都不出。
    """
    username = str(row.get("username") or "").strip()
    display_name = str(row.get("display_name") or "").strip()
    info = _mask_identity_values(_drop_account_secrets(row))
    # 派生字段里可能内嵌明文账号名（Capy 的 account_id=邮箱、device_name 形如
    # `ai-lubricant-<邮箱>`）：只看键名会漏，必须再按值做一次替换。
    info = _scrub_identity(info, username, display_name)
    info["username"] = mask_username(username)
    info["display_name"] = mask_username(display_name) if display_name else ""
    return {
        "ref": account_ref(provider, username),
        "name": mask_username(username),
        "display_name": info["display_name"],
        "switch": row.get("switch"),
        "disabled": row.get("disabled"),
        "disable_reason": row.get("disable_reason"),
        "state": row.get("state"),
        "auth": row.get("auth"),
        "auth_error": row.get("auth_error"),
        "auth_checked_at": row.get("auth_checked_at"),
        "condition_kind": row.get("condition_kind"),
        "condition_reason": row.get("condition_reason"),
        "cooldown": row.get("cooldown"),
        "cooldown_reason": row.get("cooldown_reason"),
        "cooldown_remaining": row.get("cooldown_remaining"),
        "cooldown_scope": row.get("cooldown_scope"),
        "is_frozen": row.get("is_frozen"),
        "priority": row.get("priority"),
        "weight": row.get("weight"),
        "limits": {
            "rpm": row.get("rpm_limit"),
            "tpm": row.get("tpm_limit"),
            "concurrent": row.get("concurrent_limit"),
            "rpd": row.get("rpd_limit"),
            "rpm_used": row.get("rpm_used"),
            "tpm_used": row.get("tpm_used"),
            "rpd_used": row.get("rpd_used"),
        },
        "checkin": {
            "last_checkin": row.get("last_checkin"),
            "last_checkin_status": row.get("last_checkin_status"),
            "runs": row.get("checkin_runs") or {},
        },
        "quota": _quota_projection(info),
        "refresh_info": info,
    }


@router.get("/channels/{name}/upstream-models")
async def get_channel_upstream_models(
    name: str,
    account: str | None = None,
    key: dict = Depends(require_scope("models:upstream")),
):
    """拉取渠道上游的全量模型列表（只读，会打上游）。响应里的账号名脱敏。"""
    if not await _admin._ensure_provider_runtime(name):
        raise HTTPException(status_code=404, detail=f"渠道 '{name}' 不存在")
    data = await _admin.ModelClientPool.fetch_provider_upstream_models(name, account or "")
    if data.get("account"):
        data["account"] = mask_username(str(data["account"]))
    if data.get("account_display"):
        data["account_display"] = mask_username(str(data["account_display"]))
    return {"ok": True, **data}


@router.get("/channels/{name}/accounts")
async def list_channel_accounts(name: str, key: dict = Depends(require_scope("accounts:read", "accounts:write"))):
    """渠道账号视图：状态 / 限额 / 账号名 / 刷新账号信息 / 签到 / 额度。

    `accounts:read`（默认）：受限视图——账号名脱敏、凭据剔除、身份字段打码。
    `accounts:write`：**全量视图**——凭据保留、账号名/身份明文（修改账号需要原值），
    这是平台接口里唯一会吐凭据的面。两个 scope 都能列账号；拿到哪个就按哪个投影。
    每个账号带不透明 `ref`（测试 / 动作接口的寻址键）；响应另附 `actions`（该渠道
    可执行的账号动作 id / 名称），方便调用方发现「签到」「刷新账号信息」等按钮对应的动作。
    """
    cfg = await _admin._read_provider_config(name)
    rows = await _admin._provider_accounts_response(name, cfg)
    full = "accounts:write" in (key.get("scopes") or [])
    try:
        actions = [
            {
                "id": str(meta.get("id") or ""),
                "label": str(meta.get("label") or ""),
                "manual": bool(meta.get("manual", True)),
            }
            for meta in _admin._account_actions_meta(name, cfg)
            if meta.get("id")
        ]
    except Exception:  # noqa: BLE001 - 动作清单求值失败不能拖垮账号视图
        actions = []
    project = _account_full_projection if full else _account_projection
    return {
        "full": full,
        "accounts": [project(row, name) for row in rows],
        "actions": actions,
    }


# ────────────────────── 账号测试 / 账号动作（会打上游）──────────────────────
# 与只读的 accounts:read 分开授权：这两个 scope 会打上游、改变账号状态
# （测试成功解冻；签到领额度；刷新账号信息换票），不能由一枚只读密钥顺手触发。


def _platform_actor(key: dict) -> str:
    """审计操作人：platform-key:{id}:{name}。"""
    return f"platform-key:{key.get('id')}:{key.get('name') or ''}"


def _test_result_item(item: dict, provider: str) -> dict:
    """把 admin 测试结果项投影成对外形态：账号名换 ref + 脱敏，其它字段保留。"""
    username = str(item.get("username") or "").strip()
    out = {key: value for key, value in item.items() if key != "username"}
    out["ref"] = account_ref(provider, username)
    out["name"] = mask_username(username)
    return _scrub_identity(out, username)


@router.post("/channels/{name}/accounts/test")
async def test_channel_accounts(
    name: str,
    data: dict,
    key: dict = Depends(require_scope("accounts:test")),
):
    """发送测试：向渠道账号发一次真实请求（账号检测按钮）。

    body 与 admin 的 `POST /admin/providers/{name}/accounts/test` 同构：
    `username`（ref / 明文 / 数组 / 留空=全部）、`model`、`test_type`、`client_type`、
    `protocol`。会打上游、消耗额度；测试成功会解除该账号的运行时冻结（不改 switch /
    enabled）。响应里的账号名脱敏，并附 `ref` 供后续动作寻址。
    """
    if not isinstance(data, dict):
        raise HTTPException(status_code=400, detail="测试参数必须是对象")
    cfg = await _admin._read_provider_config(name)
    payload = dict(data)
    raw = payload.get("username")
    if isinstance(raw, list):
        resolved: list[str] = []
        for item in raw:
            if not isinstance(item, str) or not item.strip():
                continue
            target = _resolve_account(cfg, name, item)
            if target is None:
                raise HTTPException(status_code=404, detail="账号不存在或不属于该渠道")
            resolved.append(str(target.get("username") or "").strip())
        payload["username"] = resolved
    elif isinstance(raw, str) and raw.strip():
        target = _resolve_account(cfg, name, raw)
        if target is None:
            raise HTTPException(status_code=404, detail="账号不存在或不属于该渠道")
        payload["username"] = str(target.get("username") or "").strip()
    if not await _admin._ensure_provider_runtime(name):
        raise HTTPException(status_code=404, detail=f"渠道 '{name}' 不存在")
    pool = _admin.ModelClientPool.get_provider_pool(name)
    if not pool:
        raise HTTPException(status_code=404, detail=f"渠道 '{name}' 不存在")
    result = await _admin._run_provider_test(name, pool, payload)
    items = [
        _test_result_item(item, name)
        for item in (result.get("results") or [])
        if isinstance(item, dict)
    ]
    await _admin._log_operation_by_actor(
        _platform_actor(key), "platform_account_test", "provider", name, None,
        {"accounts": len(items), "model": str(payload.get("model") or ""),
         "test_type": str(payload.get("test_type") or "chat")},
    )
    return {"ok": True, "results": items}


async def _run_platform_account_action(name: str, account: str, action_id: str, key: dict) -> dict:
    """执行单账号动作的共享实现（动作端点与 refresh-auth 别名共用）。"""
    cfg = await _admin._read_provider_config(name)
    target = _resolve_account(cfg, name, account)
    if target is None:
        raise HTTPException(status_code=404, detail="账号不存在或不属于该渠道")
    known = {str(m.get("id") or "") for m in _admin._account_actions_meta(name, cfg)}
    lookup = _admin._REFRESH_TASK_ID if _admin._is_refresh_task_id(action_id) else str(action_id or "").strip()
    if lookup not in known:
        available = ", ".join(sorted(item for item in known if item)) or "（该渠道未声明任何账号动作）"
        raise HTTPException(
            status_code=404,
            detail=f"渠道 '{name}' 不支持动作 '{action_id}'；可用动作：{available}",
        )
    username = str(target.get("username") or "").strip()
    result = await _admin._run_account_action_once(name, lookup, target, cfg)
    actor = _platform_actor(key)
    if not result.get("ok"):
        error = _scrub_identity(str(result.get("error") or "动作执行失败"), username)
        await _admin._log_operation_by_actor(
            actor, f"platform_account_action:{lookup}", "account", username, None,
            {"provider": name, "error": error[:500]},
        )
        status = result.get("status") or 500
        # 401/403 在本接口里是「密钥/权限」语义，不能拿来表达账号凭证失效——否则调用方
        # 会误以为自己密钥被吊销。账号侧的上游拒绝统一按 502 回。
        if status in (401, 403):
            status = 502
        raise HTTPException(status_code=status, detail=error)
    merged = result.get("merged") if isinstance(result.get("merged"), dict) else target
    projection = _account_projection(merged, name)
    run = ((projection.get("checkin") or {}).get("runs") or {}).get(lookup)
    await _admin._log_operation_by_actor(
        actor, f"platform_account_action:{lookup}", "account", username, None,
        {"provider": name, "action_id": lookup},
    )
    return {"ok": True, "action_id": lookup, "account": projection, "checkin_run": run}


@router.post("/channels/{name}/accounts/{account}/actions/{action_id}")
async def run_channel_account_action(
    name: str,
    account: str,
    action_id: str,
    key: dict = Depends(require_scope("accounts:actions")),
):
    """执行单账号动作：「签到」「同步额度」以及渠道声明的其它动作。

    `account` 用 accounts 视图里的 `ref` 或调用方自持的明文 username。
    `action_id` 必须在该渠道的动作清单里（见 accounts 视图的 `actions`；刷新槽位
    两个 id 同义：`refresh_token` / 旧 `refresh_auth`）。会打上游并改变账号状态。
    """
    return await _run_platform_account_action(name, account, action_id, key)


@router.post("/channels/{name}/accounts/{account}/refresh-auth")
async def refresh_channel_account(
    name: str,
    account: str,
    key: dict = Depends(require_scope("accounts:actions")),
):
    """「刷新账号信息」按钮：等价于执行动作 `refresh_token`（纯换票，不做复合签到）。"""
    return await _run_platform_account_action(name, account, _admin._REFRESH_TASK_ID, key)

# ──────────────── 账号信息维护（accounts:write，全量视图）────────────────
# 这是平台接口唯一会吐凭据 / 明文账号名的 scope；修改 / 新增也只开在这里。


@router.put("/channels/{name}/accounts/{account}")
async def update_channel_account(
    name: str,
    account: str,
    data: dict,
    key: dict = Depends(require_scope("accounts:write")),
):
    """修改渠道账号（窄写合并，走 admin 的 apply_account_update）。

    `account` 用 ref 或明文 username。body 为账号字段子集：凭据字段留空时**保留旧值**
    （与 admin 编辑账号同一语义）；不允许改 username（换名请删除后重建）。
    响应返回修改后的**全量账号**（含凭据）。
    """
    if not isinstance(data, dict):
        raise HTTPException(status_code=400, detail="账号更新必须是对象")
    cfg = await _admin._read_provider_config(name)
    target = _resolve_account(cfg, name, account)
    if target is None:
        raise HTTPException(status_code=404, detail="账号不存在或不属于该渠道")
    username = str(target.get("username") or "").strip()
    actor = _platform_actor(key)
    await _admin.apply_account_update(name, username, dict(data), log_token=None)
    # 审计只记字段名，不记值——凭据明文不进日志。
    await _admin._log_operation_by_actor(
        actor, "platform_account_update", "account", username, None,
        {"provider": name, "fields": sorted(k for k in data.keys())},
    )
    fresh = await _admin._read_provider_config(name)
    row = _resolve_account(fresh, name, username)
    if row is None:
        raise HTTPException(status_code=500, detail="账号更新后读取失败")
    return {"ok": True, "account": _account_full_projection(row, name)}


@router.post("/channels/{name}/accounts")
async def add_channel_account(
    name: str,
    data: dict,
    key: dict = Depends(require_scope("accounts:write")),
):
    """新增渠道账号（走 admin 的 add_account 同一条落库 + 热加载链路）。

    body 至少要带 `username` 与该渠道要求的凭据字段（password / api_key / cookie …，
    以渠道 account_schema 的 fields 为准）。
    """
    if not isinstance(data, dict):
        raise HTTPException(status_code=400, detail="账号数据必须是对象")
    username = str(data.get("username") or "").strip()
    if not username:
        raise HTTPException(status_code=400, detail="username 不能为空")
    cfg = await _admin._read_provider_config(name)
    if _resolve_account(cfg, name, username) is not None:
        raise HTTPException(status_code=409, detail=f"账号 '{mask_username(username)}' 已存在")
    actor = _platform_actor(key)
    await _admin.add_account(name, dict(data), token=None)
    await _admin._log_operation_by_actor(
        actor, "platform_account_add", "account", username, None,
        {"provider": name, "fields": sorted(k for k in data.keys())},
    )
    fresh = await _admin._read_provider_config(name)
    row = _resolve_account(fresh, name, username)
    if row is None:
        raise HTTPException(status_code=500, detail="账号创建后读取失败")
    return {"ok": True, "account": _account_full_projection(row, name)}


# ──────────────────────── 删除渠道（channels:delete）────────────────────────

@router.delete("/channels/{name}")
async def delete_channel(name: str, key: dict = Depends(require_scope("channels:delete"))):
    """删除渠道（不可恢复）。

    复用 admin 的 delete_provider：删除前落整份备份（deleted_backups/），并清理路由 /
    API Key 过滤引用、释放运行池。审计操作人记 platform-key:{id}:{name}。
    """
    cfg = await _admin._read_provider_config(name)
    if not cfg:
        raise HTTPException(status_code=404, detail=f"渠道 '{name}' 不存在")
    actor = _platform_actor(key)
    await _admin.delete_provider(name, token=None)
    await _admin._log_operation_by_actor(
        actor, "platform_delete_provider", "provider", name,
        {"remark": cfg.get("remark") or "", "builtin_type": cfg.get("builtin_type") or ""}, None,
    )
    return {"ok": True, "deleted": name}


