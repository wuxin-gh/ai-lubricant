"""git 绑定能力面方法 —— ``git.*``（成员查自己的仓库绑定）。

设计口径（2026-11-16 用户拍板）：
* 真正干活的成员自己能查自己的绑定（含打码地址/branch/状态/简介）；
  **只能看自己**——agent_id 强制取调用方身份令牌，不接受参数指定别的 agent。
* 凭据永不进任何上下文：不返回 git_identity_id / token；repo_url 打码成
  ``host/repo``（洗掉 userinfo 与 query）。
* 注册表简介（``mc_git_repos.description``）有则带——双轨兼容：repo_id 未回填
  （存量行）或注册表模块未就绪时，description 为空串，其余字段照常返回。

注册机制同 ``collab_methods.py``：``@register_method`` 一处注册，HTTP 与 MCP
双通道生效；本模块被 ``testing_platform.surface`` import 即注册。
"""
from __future__ import annotations

from typing import Any, Mapping

from loguru import logger

from testing_platform.surface.methods import (
    MethodError,
    register_method,
)

_USER_ID_PROP = {
    "type": "string",
    "description": "任务归属用户 id（UUID）；按 owner 隔离（插件层自动注入）",
}


async def _resolve_caller_agent_id(params: Mapping[str, Any]) -> int | None:
    """从调用方身份令牌解析 agent id —— git.repos 的唯一身份来源。

    与 ``collab_methods._resolve_author`` 同构（token → identity → target_type=agent），
    但**忽略任何显式 agent_id 参数**：本方法语义是「看自己的绑定」，传别人的
    agent_id 直接拒绝（防横向窥探其他智能体的仓库配置）。
    """
    try:
        from mcp_runtime.plugin_loader import current_request_token

        token = current_request_token.get().strip()
        if token:
            import builtin_tool_store

            resolved = await builtin_tool_store.resolve_token(token)
            meta = (resolved or {}).get("token") or {}
            if (resolved or {}).get("kind") == "identity" and meta.get("target_type") == "agent":
                target_id = str(meta.get("target_id") or "").strip()
                if target_id.isdigit():
                    return int(target_id)
    except Exception:  # noqa: BLE001 — 身份解析失败交给上层统一拒绝（forbidden）
        logger.exception("[git] caller agent identity resolution failed")
    return None


@register_method(
    "git.repos",
    kind="read",
    description="列出**调用方智能体自己**的 git 仓库绑定：name / 打码地址(host/repo) / "
                "branch / provision 状态 / 注册表简介。只能看自己（不接受指定别的 agent）；"
                "不含本地路径与凭据。",
    params_schema={
        "type": "object",
        "properties": {
            # user_id 只是让插件层 caller 注入有落点（HTTP 面 session 用户可用）；
            # agent 面走 token 解析，agent_id 无参可传。
            "user_id": _USER_ID_PROP,
        },
        "required": ["user_id"],
    },
    returns_schema={
        "type": "object",
        "properties": {"items": {"type": "array"}},
    },
)
async def git_repos(params: Mapping[str, Any]) -> dict[str, Any]:
    from user_platform.service_squad import git_binding_items

    agent_id = await _resolve_caller_agent_id(params)
    if agent_id is None:
        # 非 agent 身份（人 session / 外部 token）没有「自己的仓库绑定」可言。
        raise MethodError(
            "git.repos 只能由智能体身份令牌调用（解析不出调用方 agent）",
            code="forbidden",
        )
    try:
        items = await git_binding_items(agent_id)
    except Exception as exc:  # noqa: BLE001 — 读失败按域错误归一
        raise MethodError(f"git 绑定读取失败: {exc}", code="git_error") from None
    return {"items": items}


#: 智能体回写的简介上限（2-3 句中文足够；防模型把整篇 README 塞进来）。
_DESCRIPTION_MAX_CHARS = 500


@register_method(
    "git.set_repo_description",
    kind="write",
    description="上报仓库简介：写入注册表并置 generated。仅当调用方智能体"
                "绑定了同 URL 仓库时允许；人工填写（manual）的简介永不覆盖"
                "（返回 skipped_manual）。参数 repo_url 用绑定配置里的地址即可"
                "（服务端归一后匹配）。",
    params_schema={
        "type": "object",
        "properties": {
            "user_id": _USER_ID_PROP,
            "repo_url": {
                "type": "string",
                "description": "仓库地址（任意写法；服务端归一后匹配绑定）",
            },
            "description": {
                "type": "string",
                "description": f"2-3 句中文简介（≤{_DESCRIPTION_MAX_CHARS} 字）",
            },
        },
        "required": ["repo_url", "description"],
    },
    returns_schema={
        "type": "object",
        "properties": {
            "ok": {"type": "boolean"},
            "description_state": {"type": "string"},
            "skipped_manual": {"type": "boolean"},
        },
    },
)
async def git_set_repo_description(params: Mapping[str, Any]) -> dict[str, Any]:
    """智能体识别链路的上报落点：写 ``mc_git_repos``（generated + model=agent:<id>）。

    权限：解析调用方 agent 身份 → 校验它确有同归一 URL 的 ``mc_agent_git_repos``
    绑定（否则 forbidden）——不能替别人的仓库/没绑的仓库写简介。
    manual 不覆盖（人写优先），返回 ``skipped_manual=True``。
    """
    from datetime import datetime

    from user_platform.models_environment import (
        DESC_GENERATED,
        DESC_MANUAL,
        AgentGitRepo,
        GitRepoRegistry,
        find_or_create_repo,
        normalize_repo_url,
    )

    agent_id = await _resolve_caller_agent_id(params)
    if agent_id is None:
        raise MethodError(
            "git.set_repo_description 只能由智能体身份令牌调用（解析不出调用方 agent）",
            code="forbidden",
        )
    raw_url = str(params.get("repo_url") or "").strip()
    description = str(params.get("description") or "").strip()
    if not raw_url:
        raise MethodError("repo_url 不能为空", code="invalid_params")
    if not description:
        raise MethodError("description 不能为空", code="invalid_params")
    try:
        normalized = normalize_repo_url(raw_url)
    except Exception:
        normalized = ""
    if not normalized:
        raise MethodError("仓库地址无法归一（需要 http(s)/git@ 形态）", code="invalid_params")

    # 绑定校验：该 agent 必须有同归一 URL 的仓库配置。
    try:
        bindings = list(await AgentGitRepo.filter(agent_id=int(agent_id)))
    except Exception as exc:  # noqa: BLE001
        raise MethodError(f"仓库绑定读取失败: {exc}", code="git_error") from None
    allowed = False
    for row in bindings:
        try:
            if normalize_repo_url(row.repo_url) == normalized:
                allowed = True
                break
        except Exception:  # noqa: BLE001 — 脏行跳过
            continue
    if not allowed:
        raise MethodError(
            "调用方智能体没有绑定这个仓库，禁止上报简介", code="forbidden"
        )

    try:
        reg, _ = await find_or_create_repo(raw_url, trigger_summary=False)
    except Exception as exc:  # noqa: BLE001
        raise MethodError(f"注册表不可用: {exc}", code="git_error") from None
    if str(reg.description_state or "") == DESC_MANUAL:
        return {
            "ok": True,
            "description_state": DESC_MANUAL,
            "skipped_manual": True,
        }
    body = description[:_DESCRIPTION_MAX_CHARS]
    try:
        await GitRepoRegistry.filter(id=reg.id).update(
            description=body,
            description_state=DESC_GENERATED,
            description_at=datetime.now(),
            description_model=f"agent:{agent_id}",
        )
    except Exception as exc:  # noqa: BLE001
        raise MethodError(f"简介写入失败: {exc}", code="git_error") from None
    return {"ok": True, "description_state": DESC_GENERATED, "skipped_manual": False}
