"""Task domain service (coding-agent 'conversation' unit).

Storage + orchestration weaving for the task surface. The standalone node
control process owns live NodeService state; this data service persists task
rows and dispatches sessions through :mod:`.node_client`. If the control
address/token is missing or the process is unavailable, dispatch raises
``NodeServerUnavailable`` and the task degrades to storage-only cleanly.

Multi-user isolation: every query is scoped by ``user_id``. Privileged callers
(admin) may read across users via ``is_privileged``.
"""
from __future__ import annotations

import asyncio
import json
import re
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit, urlparse

from loguru import logger
from tortoise.exceptions import IntegrityError

from .models_task import (
    ProjectTask,
    Task,
    TaskEvent,
    TaskStatusHistory,
)
from .node_client import NodeServerUnavailable, get_local_node_client
from .node_client.errors import Code, RPCError
from .nodes_service import NodesServiceError, nodes_service
from . import task_message_store

# cli_name → agent-compose session provider. The dispatch session REQUIRES a
# provider (the node rejects an empty one); map the C-side CLI choice onto the
# provider names the node understands, defaulting to claude.


def _iso_utc(value: Any) -> str | None:
    """naive datetime（use_tz=False 读回的 UTC）→ 带 Z 的 ISO 字符串。

    原样 ``isoformat()`` 输出 ``2026-11-18T16:23:22``（无时区标记），前端
    ``new Date(...)`` 按**本地时区**解析，任务详情页创建时间差 8 小时。补 ``Z``
    显式标注 UTC（与 conversation_store._iso_utc 同款口径）。非 datetime 原样返回。
    """
    if isinstance(value, datetime):
        return value.isoformat() + "Z" if value.tzinfo is None else value.isoformat()
    return value
#
# SYNC POINT: this must stay key-for-key aligned with the provider registry —
# nodes/runtime/javascript/src/runners/registry.ts `DESCRIPTORS` (keys) and its
# Go mirror nodes/common/agent/editorreg.go `editorRegistry` (Provider field).
# Adding a CLI means one row in each of those two tables plus one entry here.
# lubricant：内置运行时（HTTP 服务型）。它不是 C 侧 CLI（派发会话不把它当
# 「起步选择」），但 2026-11 起它可以作为任务 provider 派发到节点（内置智能体
# 绑节点 = 节点上常驻的 GenericAgent 服务）——所以映射表必须有它，否则
# cli_name="lubricant" 会静默回落成 claude。
_CLI_TO_PROVIDER = {
    "claude": "claude",
    "codex": "codex",
    "gemini": "gemini",
    "opencode": "opencode",
    "cursor": "cursor",
    "dsh": "dsh",
    "qwen": "qwen",
    "codebuddy": "codebuddy",
    "qoder": "qoder",
    "qoderclicn": "qoderclicn",
    "pi": "pi",
    "atomcode": "atomcode",
    "codearts": "codearts",
    "lubricant": "lubricant",
}
_DEFAULT_PROVIDER = "claude"

# Claude Code CLI 内置模型别名表（从 claude.exe 二进制 strings 提取）。
# 这些名字经过 Claude Code 时会被静默替换为对应的完整型号名（如 opus →
# claude-opus-4-8），导致网关收到的 model 与用户选择的自定义模型组名不符，
# 路由到错误渠道。provider=claude 的任务必须拒绝这些名字，引导用户改组名
# 或为模型组添加不冲突的别名（如 custom-opus）后选择别名。
_CLAUDE_RESERVED_EXACT = frozenset({"opus", "sonnet", "haiku", "fast", "cheap", "fable", "mythos"})
_CLAUDE_RESERVED_RE = re.compile(
    r"^(opus|sonnet|haiku|fable|mythos)\s+(\d+(\.\d+)?|preview)$",
    re.IGNORECASE,
)

# 用户可见的错误文案。routes_task 把 ValueError("claude_reserved_model_alias")
# 映射成 400 + 这个 detail。
_CLAUDE_RESERVED_MODEL_HINT = (
    "该模型名「{name}」是 Claude Code 内置别名，经过 Claude Code 会被自动替换为"
    " claude-opus/sonnet 等完整型号名，导致请求路由到错误渠道。"
    "请将该自定义模型组改名为不冲突的名字（如 custom-opus），"
    "或为该模型组添加一个不冲突的别名后在任务中选择该别名。"
)


def _is_claude_reserved_model_alias(name: str) -> bool:
    """Return True when ``name`` collides with a Claude Code builtin model alias.

    Covers bare aliases (opus/sonnet/haiku/fast/cheap/fable/mythos) and
    version-qualified variants (opus 4.8, sonnet 4.6, haiku 4.5, …).
    Full model IDs like ``claude-opus-4-8`` or ``glm-5.2`` are NOT affected.
    """
    n = (name or "").strip().lower()
    if not n:
        return False
    if n in _CLAUDE_RESERVED_EXACT:
        return True
    return bool(_CLAUDE_RESERVED_RE.match(n))


# 新映射形状（{main, slots}）里 claude 的 main 是档名别名（opus/sonnet/haiku/fable），
# 由任务自己带 ANTHROPIC_DEFAULT_*_MODEL 翻译，选它就是本意——不再是"撞名副作用"。
_CLAUDE_TIER_ALIASES = frozenset({"opus", "sonnet", "haiku", "fable"})


def _defaults_scope(project_id: str | None, provider: str | None) -> tuple[uuid.UUID, str]:
    """把缓存键归一成 (project_uuid, provider)。

    无项目用零 UUID 占位——Postgres 的 UNIQUE 不把 NULL 视为相等，NULL 会让
    「无项目」这份缓存每次都插新行、永不命中。非法 project_id 同样落零 UUID，
    读写会落到同一行（读得到就等于脏 id 没打散缓存）。provider 空 = claude。
    """
    raw = str(project_id or "").strip()
    try:
        pid = uuid.UUID(raw) if raw else uuid.UUID(int=0)
    except ValueError:
        pid = uuid.UUID(int=0)
    return pid, (str(provider or "").strip().lower() or "claude")


def _reject_claude_reserved_models(
    provider: str, models: list[str] | None, *, has_mapping: bool = False
) -> None:
    """Raise ValueError if a claude-provider task uses a reserved alias.

    Non-claude providers are not affected — the alias substitution only
    happens inside the Claude Code CLI.

    ``has_mapping=True``（任务配了模型映射）时放行四个档名别名（opus/sonnet/
    haiku/fable）：新映射形状里 claude 的 ``main`` 就是档名，由任务自带的
    ``ANTHROPIC_DEFAULT_*_MODEL`` 翻译，选它是有意为之，不再是"撞名副作用"。
    """
    if (provider or "").strip().lower() != "claude":
        return
    for name in models or []:
        n = (name or "").strip().lower()
        if has_mapping and n in _CLAUDE_TIER_ALIASES:
            continue
        if _is_claude_reserved_model_alias(name):
            raise ValueError(
                f"claude_reserved_model_alias:{name}"
            )

# Keep fire-and-forget create dispatches strongly referenced until they finish.
# asyncio only holds weak references to tasks, so a long plugin/skill download
# could otherwise be collected right after the HTTP request returned.
_PENDING_CREATE_DISPATCHES: set[asyncio.Task] = set()

_PRIVILEGED_ROLES = {"admin"}

# 会话失败自动重试（对齐 multica）：仅 transient 类自动，首次重派算第 1 次，
# 最多 AUTO_RETRY_MAX 次（含首次重派），退避按次递增 60s → 300s → 900s。
# 超过上限不再自动，转 agent_error（落 error + 通知，等人工）。
AUTO_RETRY_MAX = 2
AUTO_RETRY_BACKOFF_SECONDS: tuple[int, ...] = (60, 300, 900)

# Server-side git proxy: the node clones a private repo via a signed proxy URL
# instead of ever holding the identity's real access token. Keep the token format
# in sync with ``node_server.git_proxy._sign`` (same domain + shared
# ``node_control_token`` HMAC key).
#
# Token carries scope + mode so a single task can address multiple repositories
# (main + associated) and distinguish read-only from push-enabled access. The
# HMAC signature covers scope + mode, so a client cannot forge ``rw`` by
# editing the clear-text segment.
_GIT_PROXY_DOMAIN = "git-proxy"
_GIT_PROXY_PATH = "/api/v1/public/nodes/git"
_GIT_PROXY_SCOPE_MAIN = "main"
_GIT_PROXY_MODE_RO = "ro"
_GIT_PROXY_MODE_RW = "rw"

# 私有仓库 clone 只能经服务端 git proxy 鉴权。缺前置配置时这两条会从
# ``_rewrite_repo_for_git_proxy`` 抛上来，经 dispatch 失败路径落进 dispatch_error。
# 文案直说缺哪个环境变量：这是运维能改的部署配置，不该变成一句「派发异常」。
_GIT_PROXY_CONFIG_HINT = {
    "git_proxy_origin_missing": "私有仓库需要服务端 git 代理，但未配置控制面公网地址（AGENT_COMPOSE_NODE_SERVER_PUBLIC_URL）",
    "git_proxy_token_missing": "私有仓库需要服务端 git 代理，但未配置控制面共享令牌（NODE_CONTROL_TOKEN）",
    "environment_disabled": "环境已禁用，无法在其上运行任务",
    "environment_provisioning": "环境代码目录正在准备中（首次 clone），稍后重试",
    "environment_provision_failed": "环境代码目录准备失败，请到环境页重试",
    "environment_has_no_project": "环境设为工作区模式但未绑定项目，无法建立共享检出",
    "environment_project_has_no_repo": "环境绑定的项目没有仓库地址，无法建立共享检出",
    "environment_external_path_missing": "环境指向的外部目录在节点上不存在",
}


def _dispatch_failure_text(exc: Exception) -> str:
    """把派发路径上的异常翻成一句能读的原因。

    默认 ``str(exc)`` 对 ``ValueError("git_proxy_origin_missing")`` 这种机器码
    只会显示成裸的标识符，用户看不懂。已知的机器码在这里翻成人话；其余原样透出
    （多数是运行时/节点的原文，本身已可读）。
    """
    raw = str(exc) or ""
    hint = _GIT_PROXY_CONFIG_HINT.get(raw.strip())
    if hint:
        return f"{hint}，请联系管理员"
    return raw or "派发异常"


# ── 会话失败分类（自动重试 / 续会话判定） ────────────────────────────
# 三类（对齐 multica 语义）：
#   transient   —— 平台侧瞬态故障（节点掉线/连接失败/超时/环境准备失败）：可自动重试，
#                  有次数上限，超过转 agent_error 等人工；
#   poisoned    —— 上下文溢出 / 请求格式类错误：续 session 会再死，重试必须新开会话；
#   agent_error —— 凭据 401/403、配额耗尽、模型拒绝：不自动重试，等人工。
# 分类不明确的归 agent_error（保守：不自动重试，人看得见原因）。
#
# 模式来源（先 grep 仓库已有错误文案再定的）：
# - server/retry_policy.py 的 _PARAMETER_MARKERS / _ERROR_CANONICAL_RULES：上游超限与
#   参数类错误的全部方言（含中文兜底文案），poisoned 组直接对齐那份表；
# - _dispatch_rpc_error_message 的中文文案（执行节点离线/心跳超时/连接中断/暂不可用）；
# - _runtime_failure_reason 的环境标记（节点 runtime 未装/依赖缺失 = 环境准备失败）；
# - node_client 传输层原文（connection refused/reset、etimedout 等 socket 方言）。
_FAILURE_TRANSIENT_MARKERS: tuple[str, ...] = (
    # 节点/控制面中文文案（_dispatch_rpc_error_message / NodeServerUnavailable）
    "执行节点离线", "心跳超时", "连接中断", "节点运行时暂不可用", "节点控制面暂不可用",
    "节点服务暂不可用", "暂不可用", "离线",
    # 节点/传输层英文原文
    "unavailable", "offline", "heartbeat stale", "disconnected", "connection refused",
    "connection reset", "connection closed", "connection lost", "socket hang up",
    "econnrefused", "econnreset", "econnaborted", "etimedout", "ehostunreach", "enetdown",
    "timeout", "timed out", "超时", "deadline exceeded",
    # runtime 进程被信号杀死 = 节点升级/重启杀轮次的指纹（task_finalize exit=-1
    # "signal: killed"，2026-11-21 真机复演实证）。节点恢复后续跑原 session 是
    # 安全的：工作目录与会话绑定都在，恢复 worker 重派+重投即可继续。
    "signal: killed",
    # 环境准备失败：节点 runtime 未就绪（与 _runtime_failure_reason 同一组标记）。
    # 自动重试装好环境即可恢复；两次重试仍失败会转人工，不会死循环。
    "agent-compose-runtime not found", "agent runtime is not usable", "node agent runtime",
    "err_module_not_found", "cannot find package", "cannot find module", "node.js is missing",
    "运行环境不可用", "环境准备失败", "环境代码目录准备",
    # 节点容量满（node_server._node_satisfies_spec：max_sessions/cpu/memory）。
    # 别的任务结束即腾位，是典型瞬态；此前不在清单里、且包装文案「执行节点拒绝
    # 派发」命中 agent marker「拒绝」→ 被永久化等人工。放在 transient 段即可
    # 先于 agent 判定命中（分类顺序 poisoned → transient → agent）。
    "capacity reached", "session capacity", "capacity",
)
_FAILURE_POISONED_MARKERS: tuple[str, ...] = (
    # 上下文溢出（对齐 retry_policy._ERROR_CANONICAL_RULES 的 codes/markers + 中文方言）
    "context_length_exceeded", "context_too_large", "context window", "context length",
    "maximum context", "too many tokens", "token limit", "max tokens",
    "prompt is too long", "prompt too long", "input is too long", "input tokens exceed",
    "model context limit", "model's context window", "max_tokens exceeds",
    "exceeds the maximum token", "exceeds the token limit", "reduce the length",
    "conversation exceeds", "conversation too long", "conversation is too long",
    "history is too long", "messages too long", "messages is too long",
    "输入太长", "超出上下文", "上下文超", "上下文过长", "上下文超限", "上下文长度超过",
    "超长对话", "对话过长", "对话太长", "历史过长", "历史太长", "输入过长",
    "内容过长", "内容太长",
    # 请求格式/参数类（retry_policy._PARAMETER_MARKERS）——续 session 会原样再死
    "invalid_request_error", "invalid_request", "invalid parameter", "invalid_param",
    "unsupported parameter", "unsupported_param", "unsupported value", "invalid value",
    "invalid messages", "invalid message", "invalid tools", "invalid tool",
    "invalid schema", "json schema", "request too large", "payload too large",
)
_FAILURE_AGENT_MARKERS: tuple[str, ...] = (
    # 凭据（HTTP 状态码走下方词边界正则，避免把 "14137 tokens" 里的 "413" 误吞）
    "unauthorized", "authentication", "invalid api key", "invalid_api_key",
    "api key", "api_key", "task_api_key_unavailable", "permission denied", "forbidden",
    "无权", "拒绝", "not approved", "凭据", "登录态", "登录已过期", "令牌失效", "token expired",
    # 配额/计费
    "quota", "配额", "额度", "余额不足", "insufficient", "credit", "billing", "欠费",
    # 限流（按 multica 口径不自动：不在瞬态清单里）
    "rate limit", "限流",
)
# HTTP 状态码按词边界匹配（"403 Forbidden" 命中，"14137 tokens" 不命中）。
_FAILURE_AGENT_STATUS_RE = re.compile(r"\b(?:401|403|429)\b")
_FAILURE_POISONED_STATUS_RE = re.compile(r"\b413\b")

_FAILURE_TRANSIENT = "transient"
_FAILURE_POISONED = "poisoned"
_FAILURE_AGENT = "agent_error"


def _classify_task_failure(message: str) -> str:
    """从失败原因文本分类：transient / poisoned / agent_error。

    纯函数、零 IO。匹配顺序 poisoned → transient → agent_error：poisoned 最具体
    （一条文本同时带「离线」和「context length」时，续 session 仍会死，必须新开）；
    都没命中时保守归 agent_error（人工处理），绝不把未知错误交给自动重试。

    2026-11-23：细码版见 :func:`_refined_failure_code`（照搬 multica 规范分类器，
    补我们自己的中文/节点侧平台标记）；这里的三粗桶仍是重试判定的口径。
    """
    text = (message or "").strip()
    if not text:
        return _FAILURE_AGENT
    lowered = text.lower()
    if any(marker in lowered for marker in _FAILURE_POISONED_MARKERS) or (
        _FAILURE_POISONED_STATUS_RE.search(lowered)
    ):
        return _FAILURE_POISONED
    if any(marker in lowered for marker in _FAILURE_TRANSIENT_MARKERS):
        return _FAILURE_TRANSIENT
    if any(marker in lowered for marker in _FAILURE_AGENT_MARKERS) or (
        _FAILURE_AGENT_STATUS_RE.search(lowered)
    ):
        return _FAILURE_AGENT
    return _FAILURE_AGENT


#: 我方平台侧标记 → 规范细码（multica 是英文运行时，这些中文/节点文案它没有）。
_PLATFORM_CODE_MARKERS: tuple[tuple[tuple[str, ...], str], ...] = (
    (("执行节点离线", "心跳超时", "离线", "offline", "heartbeat stale",
      "connection refused", "connection reset", "connection closed", "connection lost",
      "socket hang up", "econnrefused", "econnreset", "etimedout", "unreachable",
      "节点控制面暂不可用", "节点服务暂不可用", "节点运行时暂不可用"), "runtime_offline"),
    (("agent-compose-runtime not found", "agent runtime is not usable", "node agent runtime",
      "err_module_not_found", "cannot find package", "cannot find module",
      "node.js is missing", "运行环境不可用", "环境准备失败", "环境代码目录准备"),
     "environment_prepare_failed"),
    (("capacity reached", "session capacity", "capacity"), "runtime_offline"),
    (("signal: killed", "deadline exceeded", "超时", "timed out", "timeout"),
     "timeout"),
    (("git_proxy_origin_missing", "git_proxy_token_missing"),
     "environment_prepare_failed"),
)


def _refined_failure_code(message: str) -> str:
    """失败原因 → **规范细码**（2026-11-23，multica taskfailure 同口径 + 我方平台标记）。

    先按我方平台侧中文/节点标记归平台码（runtime_offline / environment_prepare_failed /
    timeout），命中不了再交给 ``task_failure.classify`` 走 provider/agent 侧细化。
    纯函数、零 IO、失败不抛（最差返回 ``agent_error.unknown``）。
    """
    text = (message or "").strip()
    if not text:
        return "agent_error.unknown"
    lowered = text.lower()
    for markers, code in _PLATFORM_CODE_MARKERS:
        if any(m.lower() in lowered for m in markers):
            return code
    try:
        from .task_failure import classify

        return classify(text)
    except Exception:  # noqa: BLE001 — 分类器异常按未知收口
        return "agent_error.unknown"


def _git_proxy_origin() -> str:
    from . import config

    return (config.settings.node_server_public_url or "").strip().rstrip("/")


def _git_proxy_control_token() -> str:
    """Shared HMAC secret; empty means the proxy is unusable (fail closed)."""
    from . import config

    return (config.settings.node_control_token or "").strip()


def _git_proxy_token(principal_id: str, scope: str = _GIT_PROXY_SCOPE_MAIN, mode: str = _GIT_PROXY_MODE_RO) -> str:
    """Stateless signed token the node embeds as the clone URL's userinfo.

    Format: ``<id>.<scope>.<mode>.<sig>`` where ``sig`` is the first 32 hex
    chars of ``HMAC-SHA256(node_control_token, "git-proxy:<id>:<scope>:<mode>")``.
    The proxy verifies ``sig`` against the same formula (see
    ``node_server.git_proxy._sign``). The 4-segment shape supersedes the old
    2-segment ``<id>.<sig>``; old tokens fail validation after deploy, which
    is fine — a re-dispatch re-mints with the new shape.

    ``principal_id`` is a Task id (per-task credential) or an Environment id
    (per-environment credential, for a checkout that outlives any single task).
    Both are UUIDs, so nothing here distinguishes them; the proxy picks the
    resolution path by which table holds the id.
    """
    import hashlib
    import hmac

    key = _git_proxy_control_token().encode("utf-8")
    scope = scope or _GIT_PROXY_SCOPE_MAIN
    mode = mode if mode in (_GIT_PROXY_MODE_RO, _GIT_PROXY_MODE_RW) else _GIT_PROXY_MODE_RO
    digest = hmac.new(
        key,
        f"{_GIT_PROXY_DOMAIN}:{principal_id}:{scope}:{mode}".encode("utf-8"),
        hashlib.sha256,
    )
    return f"{principal_id}.{scope}.{mode}.{digest.hexdigest()[:32]}"


def _git_proxy_url(
    principal_id: str,
    scope: str = _GIT_PROXY_SCOPE_MAIN,
    mode: str = _GIT_PROXY_MODE_RO,
    *,
    repo_path: str = "",
) -> str:
    """Clone URL the node uses instead of the real repo URL.

    NOTE: the token is ALSO delivered to the node via ``NodeCreateSession.env``
    (see Part 4 of the plan) so it does NOT live in ``.git/config``. The
    userinfo here is kept only as a fallback so plain ``git`` still authenticates
    when the env-driven askpass/extraHeader path is not wired (e.g. legacy nodes);
    the primary credential channel is the env var.

    ``repo_path`` is the host-relative path of the *real* repo (e.g.
    ``owner/repo.git``). Embedding it in the proxy URL makes the main clone land
    at ``/git/r/<repo_path>/``; git then resolves a relative ``.gitmodules`` url
    like ``../sibling.git`` against that path, producing
    ``/git/r/<sibling>/...`` which the proxy recognises as a submodule fetch
    (see :func:`project_service.parse_gitmodules` + the proxy's ``r/`` route).
    """
    origin = _git_proxy_origin()
    token = _git_proxy_token(principal_id, scope, mode)
    suffix = _GIT_PROXY_PATH
    if repo_path:
        suffix = f"{suffix}/r/{repo_path}"
    for scheme in ("https://", "http://"):
        if origin.startswith(scheme):
            return f"{scheme}{token}@{origin[len(scheme):]}{suffix}/"
    return f"http://{token}@{origin}{suffix}/"


def _host_relative_path(repo_url: str) -> str:
    """Host-relative path (``owner/repo.git``) of an http(s) repo URL."""
    if not repo_url:
        return ""
    parsed = urlparse(repo_url.strip())
    path = (parsed.path or "").strip("/")
    return path


def environment_git_proxy_url(env_id: str, repo_url: str) -> str:
    """Clone URL an environment's long-lived checkout uses.

    Same proxy, same token shape as a task's — only the id differs (an
    environment id instead of a task id), which is what lets ONE checkout serve
    every task that runs on the environment. ``rw`` because an environment's
    working tree is where work is committed and pushed from.

    Raises when the proxy is not configured: a private repo has no other way to
    authenticate, and shipping a credential-less URL would fail at the node with
    an opaque git error instead of naming the missing deployment setting.
    """
    if not _git_proxy_origin():
        raise ValueError("git_proxy_origin_missing")
    if not _git_proxy_control_token():
        raise ValueError("git_proxy_token_missing")
    return _git_proxy_url(
        str(env_id), _GIT_PROXY_SCOPE_MAIN, _GIT_PROXY_MODE_RW,
        repo_path=_host_relative_path(repo_url),
    )


def agent_repo_proxy_url(env_id: str, config_id: str, repo_url: str) -> str:
    """Clone URL for a NAMED extra repo of an agent's multi-git config.

    scope = 配置行 UUID（``mc_agent_git_repos.id``）：git 代理用它把请求路由到
    该配置行的 repo_url/git_identity_id（关联仓 scope=项目 UUID 的既有模式）。
    ``rw``——这些是用户自己的仓库，agent 的提交要能推回去。主仓不走这里：
    它是 main scope（agents.repo_url 反规范化副本照旧）。

    注意不带 ``repo_path``（裸 ``/git/`` 路径形态）：``r/`` 子模块路由是主仓
    专属（main scope only），追加仓的子模块直接走裸路径、由代理按整仓转发。
    """
    if not _git_proxy_origin():
        raise ValueError("git_proxy_origin_missing")
    if not _git_proxy_control_token():
        raise ValueError("git_proxy_token_missing")
    return _git_proxy_url(str(env_id), str(config_id), _GIT_PROXY_MODE_RW)


@dataclass
class TaskListResult:
    total: int
    page: int
    page_size: int
    rows: list[dict]


def _masked_key(value: str) -> str:
    value = str(value or "")
    return f"{value[:7]}...{value[-4:]}" if len(value) > 12 else value


# 自动命名截断长度，与编辑器会话（routes_editors.py 的 task_name）一致。
_TASK_TITLE_MAX_LEN = 40


def _utcnow() -> datetime:
    """Naive UTC now — mc_* tables store naive UTC timestamps (use_tz=False)."""
    return datetime.now(UTC).replace(tzinfo=None)


def _derive_task_title(content: str) -> str:
    """Derive a task title candidate from the first user message.

    Whitespace is collapsed and the result is capped at the same 40-char
    convention editor sessions use. Returns ``""`` when nothing usable is
    left (blank text, attachment-only input, or internal slash commands
    like ``/compact`` — an operational command is not a conversation name).
    """
    text = " ".join((content or "").split())
    if text.startswith("/"):
        return ""
    return text[:_TASK_TITLE_MAX_LEN]


def _normalize_active_names(raw: Any) -> list[str] | None:
    """Normalize an env-activation subset (active_skills/active_plugins).

    Non-string/blank entries are dropped, order is kept, duplicates removed.
    ``None``/empty input → ``None`` (means "activate everything the
    environment has" downstream — an empty subset is not expressible).
    """
    if not isinstance(raw, list):
        return None
    out: list[str] = []
    seen: set[str] = set()
    for item in raw:
        name = str(item or "").strip()
        if name and name not in seen:
            seen.add(name)
            out.append(name)
    return out or None


# Wire-spec keys that never leave the server through task DTOs. The persisted
# columns carry the full specs for dispatch/resync; the API surface renders
# only the display shape (name/type/source) so upstream MCP credentials, mirror
# tokens, and the issue-workflow token are not echoed to clients.
_RESOURCE_SECRET_KEYS = (
    "token", "headers", "env", "apiKey", "api_key", "password", "secret",
)


def _redact_resource_config(items: Any) -> list[dict]:
    """Strip secret-bearing keys from a resolved resource config list.

    The persisted columns keep the full wire specs (tokens, env, headers) for
    dispatch/resync; the DTO only carries what the picker needs to render and
    diff: name/type/source/url-host. The ``token`` query param is stripped from
    URLs so an issue-workflow entry exposes its host, not its bearer.
    """
    out: list[dict] = []
    for item in items or []:
        if not isinstance(item, dict):
            continue
        redacted: dict = {}
        for key, value in item.items():
            if key in _RESOURCE_SECRET_KEYS:
                continue
            if key == "url" and isinstance(value, str):
                parts = urlsplit(value)
                query = urlencode([
                    (pk, pv) for pk, pv in parse_qsl(parts.query)
                    if pk.lower() != "token"
                ])
                value = urlunsplit(parts._replace(query=query))
            redacted[key] = value
        out.append(redacted)
    return out


async def _validate_models_for_key(
    api_key_id: int | None,
    models: list[str] | None,
    *,
    active_model: str | None = None,
) -> tuple[list[str], str | None]:
    """校验一批模型名是否可被指定 API Key 执行。

    收口任务/编辑器写入边界：模型必须落在该 Key 当前可选集合内。可选集合统一
    取 ``ModelClientPool.get_models_response(api_key=...)`` —— 这正是 /chat/models
    给前端 keyModels 列表用的同一个函数（含自定义模型组、按白/黑名单与可供给性
    过滤）。校验与 UI 同源，组名与真实模型一视同仁，不会出现「UI 列得出、校验
    拒绝」的漂移（曾因组名不在 available_model_ids() 里被拒，导致不限制任务首
    次切模型报「目标模型不在任务可用范围内」）。返回过滤后的合法模型列表与激
    活模型（激活模型若非法回退到首个合法模型，全空时为 None）。
    """
    from rate_limiter import ModelClientPool

    cleaned: list[str] = []
    seen: set[str] = set()
    for raw in models or []:
        name = str(raw or "").strip()
        if not name or name in seen:
            continue
        seen.add(name)
        cleaned.append(name)

    if not cleaned:
        return [], active_model or None

    # 解析明文 Key：草稿（无父 Key）传 None，get_models_response 不做 Key 级过滤，
    # 仍按可供给性 + 内部 id 过滤。有 Key 时从 DB 取明文（仅校验用，不落库）。
    api_key: str | None = None
    if api_key_id is not None:
        from db import PostgresClient

        key_row = await PostgresClient.get_api_key_by_id(int(api_key_id))
        if not key_row or key_row.get("disabled") or not str(key_row.get("key") or "").strip():
            raise ValueError("parent_api_key_invalid")
        api_key = str(key_row["key"])

    resp = await ModelClientPool.get_models_response(api_key=api_key)
    selectable = {
        str(m.get("id") or "")
        for m in (resp.get("data") or [])
        if isinstance(m, dict) and m.get("id")
    }
    legal = [m for m in cleaned if m in selectable]
    if not legal:
        raise ValueError("model_not_available_for_key")
    # 激活模型必须落在合法集合内，否则回退到首项。
    resolved_active = active_model if active_model in legal else legal[0]
    return legal, resolved_active


# 各 provider 的模型映射形状（各按编辑器原生结构，不做统一抽象）：
#   main  = 当前模型（claude 是档名别名如 "opus"，下发成 ANTHROPIC_MODEL；其余=平台模型）
#   slots = 编辑器原生用途槽，每槽 {model, fallback_models[]}；键随 provider：
#     claude   : 档名 opus/sonnet/haiku/fable → ANTHROPIC_DEFAULT_{档}_MODEL
#     codex    : 目录条目名 → CODEX_MODEL_CATALOG（我们的扩展，映射进 model_catalog_json）
#     opencode : OMO agents 表（agent 名 → 平台模型）→ oh-my-openagent.json 的 agents 段
#     dsh      : provider 的 models 目录条目 → settings.yaml models
#     gemini / cursor：无槽，只有 main
#   categories（仅 opencode）: OMO 的第二张表 categories，与 slots(=agents) 并列，
#     合并进 oh-my-openagent.json 的 categories 段——OMO 自己就是两张独立表。
# 兼容旧形状（roles/fallback/catalog/models/model）：读取时经 _migrate_model_mapping 归一。
_MAPPING_CLAUDE_ROLES = ("sonnet", "opus", "fable", "haiku")
# claude 无 main 时的默认档（用户口径：claude 主模型就是 opus 档）。
_CLAUDE_DEFAULT_TIER = "opus"


def _migrate_model_mapping(provider: str, raw: dict) -> dict:
    """把旧映射形状归一成 {main, slots, categories}，保留已有新形状不动。

    opencode 的 OMO 有两张独立表（agents/categories），归一后 slots=agents、
    categories=categories——两者不合并。
    """
    if "main" in raw or "slots" in raw or "categories" in raw:
        return raw
    provider = (provider or "").strip().lower()
    if provider == "claude":
        roles = raw.get("roles") if isinstance(raw.get("roles"), dict) else {}
        slots = {
            k: {"model": str(v or "").strip()}
            for k, v in roles.items()
            if str(v or "").strip()
        }
        # claude 的 main 是档名别名（主模型），不是旧 ``fallback``（那是"哪档都没
        # 命中时的兜底"，如 opus-callback，曾被误当主模型）。旧形状没显式档位时
        # 按用户口径默认 opus 档；旧 fallback 仅在它本身就是档名时才沿用。
        fallback = str(raw.get("fallback") or "").strip()
        if fallback and fallback.lower() in _CLAUDE_TIER_ALIASES:
            main = fallback
        else:
            main = _CLAUDE_DEFAULT_TIER
        return {"main": main, "slots": slots}
    if provider in ("codex", "opencode", "dsh"):
        rows = raw.get("catalog") if provider == "codex" else raw.get("models")
        slots = {}
        if isinstance(rows, list):
            for row in rows:
                if not isinstance(row, dict):
                    continue
                name = str(row.get("name") or row.get("model") or "").strip()
                model = str(row.get("model") or "").strip()
                if name and model:
                    slots[name] = {"model": model}
        main = str(raw.get("fallback") or "").strip()
        return {"main": main, "slots": slots}
    # gemini / cursor：单 model 即 main
    return {"main": str(raw.get("model") or "").strip(), "slots": {}}


def _clean_slot_entry(slot: dict, legal_set: set[str]) -> dict | None:
    """把一个槽条目归一成 {model, fallback_models?}，非法值剔除。"""
    if not isinstance(slot, dict):
        return None
    model = str(slot.get("model") or "").strip()
    if not model or model not in legal_set:
        return None
    entry: dict = {"model": model}
    chain = slot.get("fallback_models")
    if isinstance(chain, list):
        cleaned = [str(x or "").strip() for x in chain if str(x or "").strip() in legal_set]
        if cleaned:
            entry["fallback_models"] = cleaned
    return entry


def _mapping_model_values(provider: str, raw: dict | None) -> list[str]:
    """从映射里抽出所有平台模型值（main + agents/categories 各槽 model + 降级链），供父 Key 校验。"""
    if not isinstance(raw, dict) or not raw:
        return []
    norm = _migrate_model_mapping(provider, raw)
    out: list[str] = []

    def _add(v):
        s = str(v or "").strip()
        if s:
            out.append(s)

    def _add_slot(slot):
        if not isinstance(slot, dict):
            return
        _add(slot.get("model"))
        chain = slot.get("fallback_models")
        if isinstance(chain, list):
            for item in chain:
                _add(item)

    # claude 的 main 是档名别名（opus/sonnet/…，= ANTHROPIC_MODEL），不是平台模型，
    # 不参与父 Key 校验——其余 provider 的 main 是平台模型，要校验。
    if (provider or "").strip().lower() != "claude":
        _add(norm.get("main"))
    slots = norm.get("slots") if isinstance(norm.get("slots"), dict) else {}
    for slot in slots.values():
        _add_slot(slot)
    # opencode 的第二张表（OMO categories），与 slots(=agents) 并列。
    categories = norm.get("categories") if isinstance(norm.get("categories"), dict) else {}
    for slot in categories.values():
        _add_slot(slot)
    return out


async def _normalize_model_mapping(
    provider: str, raw: dict | None, parent_api_key_id: int | None
) -> dict | None:
    """收口模型映射：校验形状 + 每个平台模型值落在父 Key 可执行集合内。

    不合法的模型值（不可供给/不在白名单/越父 Key）直接抛错，而不是静默丢——
    映射里的模型名会原样写进编辑器配置（codex catalog / opencode models / dsh
    settings.yaml），静默丢会让编辑器指向一个网关拒认的模型名，派发时才失败。

    main 的校验按 provider 分别处理（见 _migrate_model_mapping 注释）：
    - claude：main 是档名别名（opus/…，CLI 自己认）时不校验；是平台模型 id 时校验。
    - 其余：main 是平台模型，必填且校验。
    """
    if not isinstance(raw, dict) or not raw:
        return None

    provider = (provider or "").strip().lower()
    norm = _migrate_model_mapping(provider, raw)
    main_raw = str(norm.get("main") or "").strip()

    # 先装好待校验的平台模型值：_mapping_model_values 已排除 claude 的 main（档名
    # 不是平台模型），这里补回「claude main 是平台模型 id」的场景——它需要过校验。
    # 空值判断放它之后：claude main=档名 且无槽时 values 为空，但仍是一份合法映射。
    values = _mapping_model_values(provider, raw)
    if provider == "claude" and main_raw and main_raw.lower() not in _CLAUDE_TIER_ALIASES:
        values.append(main_raw)

    if not values:
        # 没有任何平台模型要校验：claude 只给档名 main（无槽）→ 合法；其它情况视为没配。
        if provider == "claude" and main_raw:
            return {"main": main_raw, "slots": {}}
        return None

    legal, _ = await _validate_models_for_key(parent_api_key_id, values, active_model=values[0])
    legal_set = set(legal)
    # _validate_models_for_key 会过滤掉非法值并返回 legal 子集；这里要求全部合法，
    # 否则抛错（映射必须显式正确，见 docstring）。
    if len(legal) != len(dict.fromkeys(values)):
        raise ValueError("model_not_available_for_key")

    # main 必填（claude 例外：main 是档名别名，缺省落 opus 档，见
    # _migrate_model_mapping；其余 provider 的 main 是平台模型，必选——空着会让
    # 任务运行时用编辑器自己的默认模型（往往不是网关可路由的），首轮就 404。
    # 用户口径：主模型必选，不给留空的口子。
    if provider != "claude" and (not main_raw or main_raw not in legal_set):
        raise ValueError("model_mapping_fallback_required")
    if provider == "claude":
        if not main_raw:
            main_raw = _CLAUDE_DEFAULT_TIER
        # claude 的 main 下发成 ANTHROPIC_MODEL：要么是内置档名别名（opus/…，
        # CLI 自己认），要么是父 Key 里的平台模型 id（网关解析）。两头都不沾的
        # 值会让 CLI 拿着一个没人认的名字发请求，直接拒。
        if main_raw.lower() not in _CLAUDE_TIER_ALIASES and main_raw not in legal_set:
            raise ValueError("model_not_available_for_key")

    slots_in = norm.get("slots") if isinstance(norm.get("slots"), dict) else {}
    slots_out: dict[str, dict] = {}
    for key, slot in slots_in.items():
        name = str(key or "").strip()
        if not name:
            continue
        entry = _clean_slot_entry(slot, legal_set)
        if entry:
            slots_out[name] = entry
    out: dict = {"main": main_raw, "slots": slots_out}
    # opencode 的第二张表（OMO categories）：与 slots(=agents) 并列保留。
    categories_in = norm.get("categories") if isinstance(norm.get("categories"), dict) else {}
    if categories_in:
        categories_out: dict[str, dict] = {}
        for key, slot in categories_in.items():
            name = str(key or "").strip()
            if not name:
                continue
            entry = _clean_slot_entry(slot, legal_set)
            if entry:
                categories_out[name] = entry
        out["categories"] = categories_out
    return out


def _merge_mcp_config(base: list[dict] | None, overlay: list[dict] | None) -> list[dict]:
    """Merge task base MCP config with its per-task overlay by name.

    Overlay wins and is always preserved on hot resync, so a base update does
    not wipe per-task servers such as issue-workflow. Mirrors the editor path.
    """
    merged: dict[str, dict] = {}
    unnamed: list[dict] = []
    for item in list(base or []) + list(overlay or []):
        if not isinstance(item, dict):
            continue
        copy = dict(item)
        name = str(copy.get("name") or "").strip()
        if name:
            merged[name] = copy
        else:
            unnamed.append(copy)
    return unnamed + list(merged.values())



def _runtime_failure_reason(raw_error: str, exit_code: int) -> str:
    """Turn a node's raw runtime failure into a cause + a next action.

    The node reports engine-level strings ("agent-compose-runtime not found on
    node", a Node.js ``ERR_MODULE_NOT_FOUND`` stack, …). Shown verbatim they
    tell the person reading the task page nothing about what to *do*, so the
    known shapes are mapped to a cause plus the fix. Anything unrecognized is
    passed through (truncated) rather than swallowed — an unknown real error
    beats a vague generic one.
    """
    text = (raw_error or "").strip()
    lowered = text.lower()
    # Runtime absent, or present but unusable (missing deps / no Node.js). All
    # three are the same user-facing situation: the node's agent runtime is not
    # ready, and only an operator installing/upgrading it can fix that.
    runtime_markers = (
        "agent-compose-runtime not found",
        "agent runtime is not usable",
        "node agent runtime",
        "err_module_not_found",
        "cannot find package",
        "cannot find module",
        "node.js is missing",
    )
    if any(marker in lowered for marker in runtime_markers):
        return "节点上的 Agent 运行环境不可用（未安装或依赖缺失），需要管理员在节点管理页升级该节点的运行环境后重新运行任务。"
    if not text:
        return f"运行环境启动后立即退出（退出码 {exit_code}），未返回错误信息。请联系管理员检查该节点的运行环境。"
    return text[:800]


def _task_reasoning_effort(task: Task) -> str:
    snapshot = task.config_snapshot if isinstance(task.config_snapshot, dict) else {}
    return str(snapshot["reasoning_effort"] or "") if "reasoning_effort" in snapshot else "medium"


def _attach_resume_tag(req: dict, task: Task) -> None:
    """给派发请求补上「续接原编辑器会话」的提示。

    采用外部会话（环境会话「同步为任务」）的任务，原会话的 uuid 落在
    ``Task.source_editor_session_id``。这个提示**不进 config_snapshot**——它只在建任务
    当场的派发里有效（见 adopt 的免派发语义），所以任何时候**重新派发**（懒派发 /
    恢复派发 / 运行时重启）都必须在这里从 Task 行重建，否则节点会开一个全新会话，
    原上下文就丢了。没采用过的任务（该字段为空）原样不加。
    """
    thread = str(getattr(task, "source_editor_session_id", None) or "").strip()
    if not thread:
        return
    tags = req.get("_session_tags")
    if not isinstance(tags, dict):
        tags = {}
    tags["resume_thread_id"] = thread
    req["_session_tags"] = tags


# Bring-up steps in execution order, with the words the UI shows. Keyed by the
# short form stored in ``mc_tasks.runtime_stage`` (see node_server.task_stage
# ``stage_key``). ``index``/``total`` let the page render "2/4" without the
# frontend hardcoding the sequence — the order lives here, next to the labels.
_RUNTIME_STAGES: tuple[tuple[str, str], ...] = (
    ("workspace_prepare", "准备工作目录"),
    ("git_clone", "拉取代码"),
    # Skills/plugins/MCP are downloaded and unpacked into the session before the
    # runtime starts. This can take a while, and it used to be an invisible gap
    # between "拉取代码" and "检查运行环境" — the page showed nothing while the
    # node was busy, which reads as a hang. It is also the step where a bad
    # skill/plugin surfaces, so it needs its own name to fail under.
    ("resource_sync", "同步技能与插件"),
    ("runtime_preflight", "检查运行环境"),
    ("runtime_start", "启动运行环境"),
    ("running", "就绪"),
)
_RUNTIME_STAGE_LABELS = dict(_RUNTIME_STAGES)
# ``idle`` is not a bring-up step the node reports — it is server-authored
# (node_server.task_message_status): a turn ended normally and the interactive
# runtime is back waiting for the next user message. It lives outside the
# preparation order (no index; adding it to the tuple would shift every
# step's n/N counter), it is never "preparing", and it needs its own label so
# the page does not render the raw key.
_RUNTIME_STAGE_LABELS["idle"] = "等待输入"
_RUNTIME_STAGE_ORDER = {key: i + 1 for i, (key, _label) in enumerate(_RUNTIME_STAGES)}
# The last entry is "ready", not a preparation step, so progress counts the ones
# before it: a task at runtime_start is on step 4 of 4, and reaching "running"
# means preparation is done rather than 5/5.
_RUNTIME_STAGE_TOTAL = len(_RUNTIME_STAGES) - 1

# The task is done preparing once the node reports this stage.
RUNTIME_STAGE_READY = "running"
# Stage values that mean "no bring-up step is in flight" (never rendered as
# 准备中). ``idle``: the last turn closed and the session waits for input.
_RUNTIME_STAGE_NON_PREPARING = frozenset({RUNTIME_STAGE_READY, "idle"})


def _status_frame(task: Task, status: str) -> dict:
    """Build the SSE frame announcing a task status change.

    Carries the same fields the detail DTO does for the state machines the badge
    renders, so the page can update the badge in place instead of re-fetching the
    whole detail. Emitted alongside the runtime event that caused the transition
    (never persisted — the durable record is ``mc_task_status_history``).
    """
    return {
        "kind": "status",
        "status": status,
        "task_id": str(task.id),
        "workspace_state": getattr(task, "workspace_state", "") or "",
        "runtime_stage": _task_runtime_stage(task),
    }


def _task_runtime_stage(task: Task) -> dict | None:
    """Project the node-reported bring-up step for the task DTO.

    Returns ``None`` for a task that has never dispatched (nothing to show).
    Reads the dedicated columns rather than ``config_snapshot`` so the value is
    the same one queries filter on, and carries ``preparing`` so the frontend
    does not have to re-derive "still preparing" from a stage name it would then
    need to keep in sync with the proto.
    """
    key = (getattr(task, "runtime_stage", "") or "").strip()
    if not key:
        # Deferred-create gap: the row is claimed for background dispatch but
        # the node has not reported its first stage frame yet (the ack can take
        # up to the 30s timeout). Without this virtual step the page falls back
        # to 「等待派发」 during exactly the window where the user just clicked
        # 创建 — showing「准备中 · 正在连接执行节点」closes it. index=0 keeps
        # the "n/N" counter omitted until a real stage gives it a position.
        if (getattr(task, "workspace_state", "") or "") == "dispatching":
            return {
                "stage": "dispatching",
                "label": "正在连接执行节点",
                "ok": True,
                "detail": None,
                "index": 0,
                "total": _RUNTIME_STAGE_TOTAL,
                "preparing": True,
            }
        return None
    ok = bool(getattr(task, "runtime_stage_ok", True))
    return {
        "stage": key,
        "label": _RUNTIME_STAGE_LABELS.get(key, key),
        "ok": ok,
        "detail": (getattr(task, "runtime_stage_detail", "") or "") or None,
        "index": _RUNTIME_STAGE_ORDER.get(key, 0),
        "total": _RUNTIME_STAGE_TOTAL,
        # Preparing = a step is in flight and none has failed. A failed step is
        # not "preparing" (it is stuck), and neither the ready stage nor the
        # idle stage (turn closed, waiting for input) is.
        "preparing": ok and key not in _RUNTIME_STAGE_NON_PREPARING,
    }


def _task_summary(task: Task) -> dict:
    config_snapshot = task.config_snapshot if isinstance(task.config_snapshot, dict) else {}
    return {
        "id": str(task.id),
        "user_id": str(task.user_id),
        "kind": task.kind,
        "sub_type": task.sub_type,
        "mode": task.mode,
        "mode_label": task.mode_label,
        "reasoning_effort": _task_reasoning_effort(task),
        "title": task.title,
        "content": task.content,
        "summary": task.summary,
        "status": task.status,
        "provider": task.provider,
        "node_id": task.node_id,
        "node_session_id": task.node_session_id,
        "env_mode": str(config_snapshot.get("env_mode") or "") or None,
        "env_id": str(config_snapshot.get("env_id") or "") or None,
        "env_name": str(config_snapshot.get("env_name") or "") or None,
        "workspace_key": task.workspace_key,
        "workspace_state": task.workspace_state,
        "dispatch_error": str(config_snapshot.get("dispatch_error") or "") or None,
        # Which bring-up step the node last reported (prepare workspace / clone /
        # runtime pre-flight / start), so the page can say where a task is — or
        # where it stopped — instead of only that it failed. Built from the
        # dedicated columns; the config_snapshot copy is a fallback for rows
        # written before those columns existed.
        "runtime_stage": _task_runtime_stage(task),
        "source_editor_id": task.source_editor_id,
        "source_editor_session_id": task.source_editor_session_id,
        "models": list(task.models_snapshot or []) if isinstance(task.models_snapshot, list) else [],
        # 模型映射（详情页只读展示 + 编辑弹框回填）。空 = 未配映射（老任务回落
        # models 白名单语义）。llm 配置按消息现算（send 路径每轮重建），改这里
        # 存库即「下一轮消息生效」，不需要热下发。
        "model_mapping": dict(task.model_mapping) if isinstance(task.model_mapping, dict) else None,
        "api_key_id": task.api_key_id,
        "parent_api_key_id": task.parent_api_key_id,
        "usage_limit": dict(task.usage_limit or {}) if isinstance(task.usage_limit, dict) else {},
        "expires_at": _iso_utc(task.expires_at),
        "created_at": _iso_utc(task.created_at),
        "last_active_at": _iso_utc(task.last_active_at),
        "completed_at": _iso_utc(task.completed_at),
    }


async def _enrich_task_summary(
    task: Task,
    item: dict,
    binding: ProjectTask | None = None,
    *,
    api_key_by_id: dict[int, dict] | None = None,
) -> dict:
    """Attach stable ProjectTask + masked key metadata to one Task DTO.

    ``api_key_by_id`` is a pre-batched map (id→row) for the list path so each
    row does not hit the DB. ``None`` falls back to a single lookup (detail path,
    one row — no N+1 there).
    """
    if binding is None:
        binding = await ProjectTask.filter(task_id=task.id).order_by("created_at").first()
    item.update({
        "project_id": str(binding.project_id) if binding and binding.project_id else None,
        "model_id": str(binding.model_id) if binding and binding.model_id and binding.model_id.int else None,
        "git_identity_id": str(binding.git_identity_id) if binding and binding.git_identity_id else None,
        "repo_url": binding.repo_url if binding else None,
        "branch": binding.branch if binding else None,
        "cli_name": binding.cli_name if binding else (task.provider or ""),
        "task_role": binding.task_role if binding else None,
    })
    if task.api_key_id:
        key = None
        if api_key_by_id is not None:
            key = api_key_by_id.get(int(task.api_key_id))
        else:
            from db import PostgresClient

            key = await PostgresClient.get_api_key_by_id(int(task.api_key_id))
        if key is not None:
            item["api_key"] = {
                "key_id": int(key["id"]),
                "name": key.get("name") or "",
                "key_masked": _masked_key(key.get("key") or ""),
                "version": key.get("version"),
                "disabled": bool(key.get("disabled")),
                "expires_at": key.get("expires_at"),
                "usage_limit": dict(key.get("usage_limit") or {}),
            }
    return item


async def _task_detail(task: Task) -> dict:
    detail = await _enrich_task_summary(task, _task_summary(task))
    detail["content"] = task.content
    # mcp_config 改从 principal grants 派生（名字/transport 列表，无密钥）；
    # 退役的 mcp_config 列不再作为 DTO 来源。
    detail["mcp_config"] = await _task_mcp_grant_summary(task)
    detail["mcp_overlay"] = _redact_resource_config(task.mcp_overlay_json)
    detail["mcp_principal"] = await _task_principal_view(task)
    return detail


async def _task_mcp_grant_summary(task: Task) -> list[dict]:
    """Detail-DTO MCP list derived from the agent principal's grants.

    名称 + 生效 transport（stdio=节点本地 spawn；其余=经服务端网关代理的
    sse），无 url/token/env 等任何密钥字段——前端选择器据此渲染与 diff，
    真正的 wire spec 在派发时按 grants 现生成。2026-11-21 起读 agent
    principal（任务不持有身份）。
    """
    principal_id = await TaskService()._resolve_agent_principal_id(task)
    if not principal_id:
        return []
    import mcp_plugin_store
    from .resource_reference_service import mcp_service_is_stdio

    try:
        service_ids = await mcp_plugin_store.list_services_for_mcp_user(int(principal_id))
    except Exception:
        logger.exception("[user-platform] task {} grant summary read failed", task.id)
        return []
    out: list[dict] = []
    for service_id in service_ids:
        try:
            service = await mcp_plugin_store.get_service(int(service_id))
        except Exception:
            continue
        if not service or not service.get("enabled"):
            continue
        out.append({
            "name": str(service.get("name") or ""),
            "transport": "stdio" if mcp_service_is_stdio(service) else "sse",
        })
    return out


async def _task_principal_view(task: Task) -> dict | None:
    """Read-only view of the MCP identity this task runs under.

    2026-11-21 起任务是会话不是身份：这里展示的是**所属 agent 的 principal**
    （usage_type='agent'）——它的授权面就是本任务会话的授权面。只展示
    id/enabled/grants，不给 token。无 agent（评审/隔离/历史）返回 None。
    """
    import mcp_plugin_store

    from db import PostgresClient

    principal_id = None
    cfg = task.config_snapshot if isinstance(task.config_snapshot, dict) else {}
    env_uuid = _maybe_uuid(str(cfg.get("env_id") or "").strip())
    if env_uuid is not None and PostgresClient.pool:
        try:
            async with PostgresClient.pool.acquire() as conn:
                row = await conn.fetchrow(
                    "SELECT mcp_user_id FROM agents WHERE env_id=$1 AND mcp_user_id IS NOT NULL LIMIT 1",
                    env_uuid,
                )
            if row and row.get("mcp_user_id"):
                principal_id = int(row["mcp_user_id"])
        except Exception:
            logger.exception("[user-platform] task {} principal view resolve failed", task.id)
    if not principal_id:
        return None
    principal = await mcp_plugin_store.get_mcp_principal(principal_id)
    if not principal:
        return None
    try:
        grants = await mcp_plugin_store.list_principal_grants(principal_id)
    except Exception:
        logger.exception("[user-platform] task {} principal view failed", task.id)
        grants = []
    services: list[int] = []
    params: list[dict] = []
    for grant in grants:
        key = str(grant.get("grant_key") or "")
        value = str(grant.get("grant_value") or "")
        if not key or not value:
            continue
        if key == mcp_plugin_store.GRANT_SERVICE_KEY:
            try:
                services.append(int(value))
            except (TypeError, ValueError):
                continue
        else:
            params.append({"param_key": key, "param_value": value})
    return {
        "principal_id": principal_id,
        "usage_type": str(principal.get("usage_type") or "agent"),
        "enabled": bool(principal.get("enabled")),
        "service_ids": services,
        "params": params,
    }


class TaskService:
    """Task lifecycle: create/list/info/stop/cancel/delete/update."""

    def __init__(self) -> None:
        # A task may receive a first message while the user also clicks Start.
        # Serialize dispatch per task so one storage-state row cannot create two
        # node sessions. The conditional DB update below remains the final guard
        # for requests handled by different API processes.
        self._runtime_dispatch_locks: dict[str, asyncio.Lock] = {}
        # 同任务消息发送串行化（幂等关键区）。与派发锁分开：发送锁 → 派发锁
        # 单向嵌套，派发路径绝不反取发送锁，避免不可重入死锁。
        self._message_send_locks: dict[str, asyncio.Lock] = {}

    def _runtime_dispatch_lock(self, task_id: uuid.UUID | str) -> asyncio.Lock:
        return self._runtime_dispatch_locks.setdefault(str(task_id), asyncio.Lock())

    def _message_send_lock(self, task_id: uuid.UUID | str) -> asyncio.Lock:
        return self._message_send_locks.setdefault(str(task_id), asyncio.Lock())

    def _is_privileged(self, role: str | None) -> bool:
        return (role or "") in _PRIVILEGED_ROLES

    async def list_tasks(
        self,
        user_id: str,
        *,
        role: str | None = None,
        page: int = 1,
        page_size: int = 24,
        project_id: str | None = None,
        statuses: list[str] | None = None,
    ) -> TaskListResult:
        page = max(1, page)
        page_size = max(1, min(page_size, 200))
        query = Task.all() if self._is_privileged(role) else Task.filter(user_id=uuid.UUID(user_id))
        if statuses:
            query = query.filter(status__in=statuses)
        if project_id:
            try:
                pid = uuid.UUID(project_id)
            except (ValueError, TypeError):
                return TaskListResult(total=0, page=page, page_size=page_size, rows=[])
            # ProjectTask is the source of truth for project membership. Collapse
            # duplicate bindings before filtering so total and pagination cannot
            # count the same task more than once.
            task_ids = set(await ProjectTask.filter(project_id=pid).values_list("task_id", flat=True))
            if not task_ids:
                return TaskListResult(total=0, page=page, page_size=page_size, rows=[])
            query = query.filter(id__in=list(task_ids))
        total = await query.count()
        rows = (
            await query.order_by("-created_at")
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
        # Enrich the list in one query. The manager conversations page reuses
        # this task list as its project-conversation source and needs project_id
        # to open project detail. A task may have multiple historical bindings;
        # keep the first non-null project id deterministically.
        binding_by_task: dict[uuid.UUID, ProjectTask] = {}
        if rows:
            bindings = await ProjectTask.filter(task_id__in=[row.id for row in rows]).order_by("created_at")
            for binding in bindings:
                binding_by_task.setdefault(binding.task_id, binding)
        # 批量取回本页任务的 api_key 元信息，避免下面逐行 enrich 时 N+1 DB 往返。
        api_key_by_id: dict[int, dict] = {}
        key_ids = [int(row.api_key_id) for row in rows if row.api_key_id]
        if key_ids:
            from db import PostgresClient

            api_key_by_id = await PostgresClient.get_api_keys_by_ids(key_ids)
        summaries = []
        for row in rows:
            item = await _enrich_task_summary(
                row, _task_summary(row), binding_by_task.get(row.id),
                api_key_by_id=api_key_by_id,
            )
            summaries.append(item)
        return TaskListResult(
            total=total,
            page=page,
            page_size=page_size,
            rows=summaries,
        )

    async def get_task(self, user_id: str, task_id: str, *, role: str | None = None) -> dict | None:
        try:
            tid = uuid.UUID(task_id)
        except (ValueError, TypeError):
            return None
        task = await Task.get_or_none(id=tid)
        if task is None:
            return None
        if not self._is_privileged(role) and str(task.user_id) != str(user_id):
            return None
        return await _task_detail(task)

    async def create_task(self, user_id: str, req: dict, *, defer_dispatch: bool = False,
                          no_dispatch: bool = False) -> dict:
        """Persist a task; mint its child key; start the runtime when enabled.

        The row is created first so the task is always visible even if the
        external orchestrator is unavailable. A runnable task must carry a
        parent API Key; a ``scope='task'`` child is minted from it and bound to
        the Task before dispatch. Codex tasks additionally require a pre-registered
        installation id + first-content hash so the first gateway request can be
        bound to this Task only.

        ``defer_dispatch=True`` moves the node dispatch (which waits for the
        node to clone the repo, download skills/plugins/MCP, and start the
        runtime — up to the 30s ack timeout) into a background task so the
        create request returns immediately. The task row lands in
        ``workspace_state='dispatching'`` first, so the UI can render「准备中」
        from the virtual runtime stage until the node's own stage frames take
        over. Internal callers that depend on the created row being live (the
        webhook review lease flow, the issue workflow) keep the default
        synchronous path.
        """
        content = (req.get("content") or "").strip()
        # 内容可为空：有节点时建一个等待用户输入的交互式任务（派发但不推首条
        # 消息），无节点时建一个存储态草稿。用户在详情页发第一条消息后进入对话。

        provider = (req.get("provider") or "").strip().lower() or _CLI_TO_PROVIDER.get(
            (req.get("cli_name") or "").strip().lower(), _DEFAULT_PROVIDER
        )
        parent_api_key_id = req.get("parent_api_key_id")
        node_id = (req.get("node_id") or "").strip()
        wants_dispatch = bool(node_id)

        # 环境是任务运行形态的单一真相源。一个环境把「哪台节点、哪个编辑器、隔离还
        # 是不隔离」三件事钉死了（见 models_environment.TaskEnvironment），任务快照
        # 只记录它用了哪个环境。请求里另带的 node/provider 在有环境时一律让位——
        # 三者各说各话正是之前"四不像"的根源。
        env_ref = str(req.get("env_id") or "").strip()
        env_mode_override: str | None = None
        if env_ref:
            from .models_environment import TaskEnvironment

            env_uuid = _maybe_uuid(env_ref)
            env_row = (
                await TaskEnvironment.get_or_none(id=env_uuid, user_id=str(uuid.UUID(user_id)))
                if env_uuid is not None
                else None
            )
            if env_row is not None:
                # 节点跟着环境走：检出就在那台机器上，换节点等于没有代码。
                node_id = str(env_row.node_id or "").strip() or node_id
                wants_dispatch = bool(node_id)
                if str(env_row.provider or "").strip():
                    provider = str(env_row.provider).strip().lower()
                # 隔离与否决定编辑器的 HOME 落在哪：隔离 = 环境自己的目录（旧
                # shared 档），不隔离 = 节点操作者的真实 HOME（旧 system 档）。
                # 隔离与否是从工作区模式推出来的（目录是谁的，配置就跟着谁），
                # 不是环境行上那个可以各说各话的旧布尔。
                from .models_environment import resolve_isolated

                env_mode_override = (
                    "shared" if resolve_isolated(str(env_row.workspace_mode or "")) else "system"
                )
                # 智能体 metadata.use_editor_credentials：允许编辑器用它自带的
                # API Key / 模型跑（平台不铸子 Key、不下发 llm 配置）。任务=会话，
                # 派发走 keyless（同外部编辑器会话「同步为任务」的老口径）。
                try:
                    _meta = env_row.metadata if isinstance(env_row.metadata, dict) else {}
                    if _meta.get("use_editor_credentials"):
                        req["_allow_keyless_dispatch"] = True
                except Exception:
                    pass

        # A runnable Task must carry a parent key so it can mint its own child
        # key. No parent key ⇒ storage/draft only; node dispatch is refused.
        #
        # 例外：``_allow_keyless_dispatch`` —— 采用外部编辑器会话时（环境会话
        # 「同步为任务」）用户明确不选 Key，让节点上的编辑器用它自己的登录态跑
        # （老流程）。此时不铸子 Key、不下发 llm 配置，编辑器按自己的 ~/.claude
        # 走；平台侧只承载任务记录与续接提示。
        if wants_dispatch and not parent_api_key_id and not req.get("_allow_keyless_dispatch"):
            raise ValueError("parent_api_key_required")

        # 写入边界校验：父 Key 存在时，models 与激活 model_id 必须落在该 Key
        # 的可执行集合内（非内部 id、当前可供给、过白/黑名单）。草稿（无父 Key）
        # 也拒绝内部/不可供给模型，避免派发时才在网关阶段失败。激活模型非法
        # 时回退到首个合法模型，保证落库的 models_snapshot 头部始终合法。
        raw_models = req.get("models")
        models_list = [str(m) for m in raw_models if str(m).strip()] if isinstance(raw_models, list) else []
        validated_models, validated_model = await _validate_models_for_key(
            parent_api_key_id,
            models_list,
            active_model=(req.get("model_id") or (models_list[0] if models_list else None)),
        )
        # 项目密钥不得跨项目使用：任务挂在项目下（extra.project_id）时，父 Key 必须
        # 归属同一项目。无项目归属的 Key 属于管理后台专用；无项目任务不拦（个人域
        # 没有「项目」概念）。
        task_project_id = str((req.get("extra") or {}).get("project_id") or "").strip()
        if parent_api_key_id and task_project_id:
            from db import PostgresClient

            parent_key_row = await PostgresClient.get_api_key_by_id(int(parent_api_key_id))
            if parent_key_row:
                key_project = str(parent_key_row.get("project_id") or "").strip()
                if not key_project:
                    raise ValueError("parent_api_key_project_unassigned")
                if key_project != task_project_id:
                    raise ValueError("parent_api_key_project_mismatch")
        # 模型映射：映射里的每个平台模型都必须落在父 Key 可执行集合内（与上面
        # models 同一口径），拒掉非法值否则派发时网关阶段才失败。形状按 provider
        # 收口在 _normalize_model_mapping。
        model_mapping = await _normalize_model_mapping(
            provider, req.get("model_mapping"), parent_api_key_id
        )
        # claude 保留别名校验放在映射收口之后：配了映射的任务，其 main 本就是
        # 档名别名（opus/sonnet/…），要放行（has_mapping=True）。
        _reject_claude_reserved_models(provider, validated_models, has_mapping=bool(model_mapping))
        # models 列表为空时上面兜不到 model_id，这里补拦——同样只对 claude 生效：
        # 别名替换只发生在 Claude Code CLI 里，lubricant 等内置运行时把 model_id
        # 原样发给网关，与同名自定义模型组撞名无副作用（2026-11-14 修：漏 provider
        # 门把「lubricant + 自定义组 opus」的小队派发误杀成 claude_reserved_model_alias）。
        if (
            provider == "claude"
            and validated_model is not None
            and _is_claude_reserved_model_alias(validated_model)
        ):
            if not (model_mapping and validated_model.strip().lower() in _CLAUDE_TIER_ALIASES):
                raise ValueError(f"claude_reserved_model_alias:{validated_model}")
        req = dict(req)
        req["models"] = validated_models or None
        if validated_model is not None:
            req["model_id"] = validated_model

        expected_client_id = (req.get("expected_client_id") or "").strip() or None
        bootstrap_content = (req.get("bootstrap_content") or "").strip()
        bootstrap_content_hash = None
        if bootstrap_content:
            import hashlib

            bootstrap_content_hash = hashlib.sha256(
                bootstrap_content.encode("utf-8")
            ).hexdigest()
        # Codex tasks must pre-register installation id + first content so the
        # first provider request can be matched against this Task only.
        if provider == "codex" and wants_dispatch:
            if not expected_client_id or not bootstrap_content_hash:
                raise ValueError("codex_bootstrap_required")

        # Public callers may select reviewed resources explicitly. Keep the
        # internal underscore keys authoritative for trusted worker overlays,
        # while mapping the public fields into the same node-session shape.
        # ``mcp_config`` 不再映射进 _session_mcps：派发层改从 task principal 的
        # grants 推导（见 _principal_mcp_specs），请求负载翻译成 grants 写入。
        # skill_config/plugin_config 也不再映射：资源归环境（环境页装、节点同步），
        # 任务不携带技能/插件配置；内部调用方（评审/issue）直接传 _session_* 键。
        req = dict(req)

        task = await Task.create(
            id=uuid.uuid4(),
            user_id=uuid.UUID(user_id),
            kind=req.get("task_type") or "develop",
            sub_type=req.get("sub_type") or None,
            mode=(req.get("mode") or None),
            mode_label=(req.get("mode_label") or None),
            # 创建时没让用户起名：content 非空即首条对话，直接由它补齐任务名；
            # content 为空则留给详情页首条消息补齐（send_task_message）。
            title=(_derive_task_title(content) or None),
            content=content,
            status="pending",
            provider=provider,
            node_id=node_id or None,
            # 正查列（2026-11-21）：派发请求带 agent_id（agent_dispatch/squad 派发
            # 恒带）→ 直接落列。判权/去重/简报按它一步定位 agents 行；config_snapshot
            # 里的 env_id 仅作节点磁盘目录身份，不再承担身份寻址。
            agent_id=int(req["agent_id"]) if str(req.get("agent_id") or "").strip().isdigit() else None,
            workspace_key=f"task_{uuid.uuid4().hex}",
            workspace_state="pending",
            models_snapshot=req.get("models") or None,
            model_mapping=model_mapping,
            config_snapshot={
                "system_prompt": req.get("system_prompt"),
                "resource": req.get("resource"),
                "reasoning_effort": str(req.get("reasoning_effort") or "medium"),
                "env_mode": env_mode_override or (req.get("env_mode") or "").strip().lower() or None,
                # env_id（快照键，2026-11-21 值切换）：存**节点目录标识**——有
                # agent 是 "agent-<id>"，无 agent 保持请求里的旧 env uuid。键名
                # 不变（历史快照/节点协议兼容），读侧一律走
                # resolve_env_ref_to_agent_row（双形态兼容）。
                # 服务端内部的智能体身份一律用 agent_id（行上正查列 + 下面的
                # 快照键），env_id 键不再承担身份寻址。
                "env_id": (
                    node_env_ref_for_agent(req.get("agent_id"))
                    or (req.get("env_id") or "").strip()
                    or None
                ),
                "env_name": (req.get("env_name") or "").strip() or None,
                # 环境自带资源的激活子集（名字列表）。空/缺失 = 全激活；非空 =
                # 只激活这些。写入边界见 _build_session 的 shared/system 分支。
                "active_skills": _normalize_active_names(req.get("active_skills")),
                "active_plugins": _normalize_active_names(req.get("active_plugins")),
                # 智能体身份（服务端唯一口径，2026-11-21）：去重指纹 + 判权/简报
                # 寻址都按它。行上另有正查列 agent_id（见 Task.create），快照键是
                # 便携副本（去重 SQL 按 config_snapshot->>'agent_id' 匹配）。
                # env_id 键保留仅为节点协议兼容，勿新增使用。
                "agent_id": int(req["agent_id"]) if str(req.get("agent_id") or "").strip().isdigit() else None,
                # 创建 worktree（用户口径：默认是；同步任务不受影响）。False =
                # 不给这个任务建独立工作树（环境有现成目录就直接在目录里跑）。
                "create_worktree": req.get("create_worktree") is not False,
            },
            # mcp_config 列退役（Phase 3）：不再持久化 wire specs，任务 MCP 的
            # 真相源是 task principal 的 mcp_grants。skill_config/plugin_config 列
            # 也已退役：资源归环境，任务不携带技能/插件配置。
            source_editor_id=(req.get("extra") or {}).get("editor_id"),
            source_editor_session_id=req.get("editor_session_id"),
            expected_client_id=expected_client_id,
            bootstrap_content_hash=bootstrap_content_hash,
        )
        # Seed the replay trail with the task's birth state, so a later
        # ``pending → …`` transition has something to hang off and a trail read
        # never has to infer "it must have started at pending".
        await self._record_status_transition(task.id, "status", "pending", reason="create_task")
        # 创建即绑定 task principal（对齐 Agent 创建即建 principal 的管理模型）：
        # 详情页的 MCP 权限编辑器在任务尚未派发时就有 principal 可配，不必等首次
        # 派发。Phase 3 起 _ensure 只保证「存在 + 启用」，grants 由下一行的请求负
        # 载翻译与权限编辑器写入，派发/恢复路径不会重算覆盖。
        # best-effort：失败不阻断创建，派发路径会再尝试补建。
        await self._ensure_task_mcp_principal(task)
        # mcp_config 请求负载（{service_id}/{resource_id} 绑定或已解析 spec）
        # → principal grants（service 行）写入。grants 是单一真相源，task.mcp_config
        # 列已退役不再写。best-effort：principal 未建成时跳过，派发路径会再尝试。
        await self._sync_task_mcp_service_grants(task, req.get("mcp_config"))
        # ProjectTask binding (model/git/branch/cli). Stored regardless of
        # whether the session is actually dispatched. Image binding was removed:
        # the runtime is now a chosen node, not a server-defined image, so
        # ``image_id`` is written as the zero UUID for schema compatibility only.
        await ProjectTask.create(
            id=uuid.uuid4(),
            task_id=task.id,
            model_id=_maybe_uuid(req.get("model_id")) or uuid.UUID(int=0),
            image_id=uuid.UUID(int=0),
            git_identity_id=_maybe_uuid(req.get("git_identity_id")),
            project_id=_maybe_uuid((req.get("extra") or {}).get("project_id")),
            issue_id=_maybe_uuid((req.get("extra") or {}).get("issue_id")),
            task_role=(req.get("task_role") or None),
            repo_url=(req.get("repo") or {}).get("repo_url") or None,
            branch=(req.get("repo") or {}).get("branch") or None,
            cli_name=req.get("cli_name") or "",
        )

        # Mint the task child key before any dispatch. The key row is written in
        # its own asyncpg transaction; the Task row is updated through the ORM.
        # On ORM failure the freshly-minted key is disabled so no orphan
        # credential survives.
        api_key_copy = None
        if parent_api_key_id:
            from db import PostgresClient

            try:
                api_key_copy = await PostgresClient.create_task_child_api_key(
                    int(parent_api_key_id),
                    task_id=str(task.id),
                    usage_limit=req.get("usage_limit"),
                    expires_at=req.get("expires_at"),
                    provider=provider,
                    rate_limit=req.get("rate_limit"),
                    # 「可用模型」白名单已从弹框删除，改用模型映射（task.model_mapping）：
                    # 映射定的是编辑器侧模型菜单/角色，不是子 Key 白名单，所以这里
                    # 传 None = 子 Key 继承父 Key 全量，映射外的角色请求才不会被挡。
                    # 可用编辑器（前端单选映射）收窄 editor 白名单；selection_strategy
                    # 覆盖选择策略。省略=继承父级。
                    model_whitelist=validated_models or None,
                    editor_provider_whitelist=req.get("editor_provider_whitelist"),
                    selection_strategy=req.get("selection_strategy"),
                )
            except ValueError as exc:
                task.status = "error"
                await task.save(update_fields=["status", "updated_at"])
                await self._record_status_transition(
                    task.id, "status", "error", frm="pending", reason=str(exc)
                )
                reason = str(exc)
                # 子 Key 白名单越权（动态消息）与不支持的策略码需带具体原因透出，
                # 不能被兜底成 parent_api_key_invalid 丢掉语义。
                if reason.startswith((
                    "子 Key 的模型白名单不能超出父 Key 范围",
                    "子 Key 的编辑器客户端白名单不能超出父 Key 范围",
                )) or reason == "不支持的选择策略":
                    raise
                raise ValueError("parent_api_key_invalid") from exc
            task.api_key_id = api_key_copy["id"]
            task.parent_api_key_id = int(parent_api_key_id)
            task.usage_limit = api_key_copy.get("usage_limit") or None
            try:
                await task.save(
                    update_fields=["api_key_id", "parent_api_key_id", "usage_limit", "updated_at"]
                )
            except Exception:
                await PostgresClient.disable_api_key_by_id(api_key_copy["id"])
                task.api_key_id = None
                task.status = "error"
                await task.save(update_fields=["api_key_id", "status", "updated_at"])
                await self._record_status_transition(
                    task.id, "status", "error", frm="pending", reason="api_key creation failed"
                )
                await self._refresh_api_key_snapshot()
                raise
            # Must happen before dispatch: the node starts issuing /v1 requests
            # as soon as the session is up, and auth resolves the key from the
            # in-memory snapshot.
            await self._refresh_api_key_snapshot()

        client = get_local_node_client()
        if not client.enabled:
            logger.info(
                "[user-platform] task {} created (storage only; node server disabled)",
                task.id,
            )
            result = await _task_detail(task)
            if api_key_copy:
                result["api_key"] = self._api_key_response(api_key_copy)
            return result

        if not wants_dispatch:
            # Parent key chosen but no node yet: keep the task pending with its
            # child key. The user can dispatch later once a node is selected.
            result = await _task_detail(task)
            if api_key_copy:
                result["api_key"] = self._api_key_response(api_key_copy)
            return result

        # A node is required to dispatch. The node must be one the user's groups
        # were granted (anti-horizontal-access). Beyond that we do NOT lock the
        # node: agent-compose itself admits sessions up to the node's configured
        # capacity (max_sessions/cpu/memory), so several tasks may share one node.
        if not node_id:
            raise ValueError("node_required")
        # The permission check stays in the request even for deferred dispatch:
        # a 403 for a node outside the user's grants must reach the caller, not
        # surface minutes later as a dispatch_failed task row.
        binding_link = await nodes_service.user_can_use_node(user_id, node_id)
        if binding_link is None:
            raise ValueError("node_forbidden")

        if no_dispatch:
            # 采用外部会话（环境会话「同步为任务」）的形态：任务行 + 子 Key +
            # principal/grants 全部落库，但**不碰节点**——同步时什么动作都不做
            # （用户口径），会话/工作区/运行时全部推迟到首条消息的懒派发
            # （``_dispatch_persisted_task_runtime``），那时才带着 resume 标签去
            # 续接原会话。这让「同步为任务」变成秒级操作，不等 clone/装资源。
            # 节点授权校验（user_can_use_node，纯 DB）已经过了；节点在线的
            # system-env 校验推迟到真正派发时（那边同款守卫），采用本身不要求节点在线。
            logger.info("[user-platform] task {} created (no dispatch; adopted)", task.id)
            result = await _task_detail(task)
            if api_key_copy:
                result["api_key"] = self._api_key_response(api_key_copy)
            return result

        await self._require_system_env_allowed(node_id, req.get("env_mode"))

        if defer_dispatch:
            return await self._schedule_created_dispatch(task, req, api_key_copy)
        return await self._dispatch_created_task(task, req, api_key_copy)

    async def _require_system_env_allowed(self, node_id: str, env_mode: object) -> None:
        """system 档派发前校验：目标节点在线且已上报能力但未开启系统环境 → 拒绝。

        与 node_forbidden 同级的派发前 ValueError（routes_task 的 detail_map 负责映射
        成友好文案）。只在节点**在线**时拦截：_live_node_map 对离线节点也会返回条目
        （online=False 且能力快照可能过期），离线节点的真实开关无从判断，交由节点端
        resolveHome 拒绝并落 dispatch_error，避免拿过期快照误杀。
        """
        if str(env_mode or "").strip().lower() != "system":
            return
        live = await nodes_service.node_live_info(node_id)
        if not live or not live.get("online"):
            return
        caps = live.get("capabilities") or {}
        if caps and caps.get("system_env") != "true":
            raise ValueError("node_system_env_disabled")

    async def _schedule_created_dispatch(
        self, task: Task, req: dict, api_key_copy: dict | None
    ) -> dict:
        """Hand the dispatch phase to the background so create returns fast.

        「准备中」的入口：节点连不上、技能/插件/MCP 下载多久，都不阻塞创建响应。
        行先抢占为 ``workspace_state='dispatching'``（DTO 据此投影虚拟 stage，见
        ``_task_runtime_stage``），首条消息先落库（进对话时间线，进程崩溃也不
        丢），再由后台任务做真正的派发与投递。
        """
        # 条件更新抢占派发权（pending → dispatching）。抢不到说明恢复 worker 已
        # 接管该行：后台派发照常发起——节点按 session_id 幂等采纳重复派发
        # （node_server 的 "already exists" 分支），不会产生两个 runtime。
        claimed = await Task.filter(id=task.id, workspace_state="pending").update(
            workspace_state="dispatching", updated_at=_utcnow()
        )
        task.workspace_state = "dispatching"
        if claimed:
            await self._record_status_transition(
                task.id, "workspace_state", "dispatching", frm="pending",
                reason="create dispatch claimed",
            )
        # 首条消息提前落库（delivery_status='pending'）。_dispatch_created_task
        # 随后用同一个幂等键再 persist（IntegrityError → 返回已有行）并 claim，
        # 与用户手动发送/恢复 worker 的补偿投递收敛为一次真正投递。键要写回
        # req：后台任务自己生成的话会换一个 id，persist 出第二行。
        content = (task.content or "").strip()
        if content:
            first_message_id = (req.get("client_message_id") or "").strip() or str(uuid.uuid4())
            req["client_message_id"] = first_message_id
            try:
                await self._persist_user_input_item(
                    task.id, content,
                    client_message_id=first_message_id, delivery_status="pending",
                )
            except Exception:
                logger.exception(
                    "[user-platform] task {} initial input persist failed", task.id
                )
        # Fire-and-forget, strongly referenced (see _PENDING_CREATE_DISPATCHES):
        # the caller's request loop ends here, nothing else holds this task.
        bg = asyncio.ensure_future(
            self._dispatch_created_task(task, req, api_key_copy, notify_created=False)
        )
        _PENDING_CREATE_DISPATCHES.add(bg)

        def _finish(future: asyncio.Task) -> None:
            _PENDING_CREATE_DISPATCHES.discard(future)
            try:
                future.result()
            except asyncio.CancelledError:
                pass
            except Exception as exc:  # noqa: BLE001 — background boundary
                logger.opt(exception=exc).error(
                    "[user-platform] task {} deferred dispatch crashed", task.id
                )

        bg.add_done_callback(_finish)
        result = await _task_detail(task)
        if api_key_copy:
            result["api_key"] = self._api_key_response(api_key_copy)
        self._emit_task_created(task)
        return result

    async def _dispatch_created_task(
        self,
        task: Task,
        req: dict,
        api_key_copy: dict | None,
        *,
        notify_created: bool = True,
    ) -> dict:
        """Dispatch a freshly created task and push its first turn.

        Extracted from create_task verbatim so the synchronous and deferred
        paths share one body. ``api_key_copy`` is the one-time plaintext minted
        in create_task (None for internal callers that pack ``_session_llm``).
        """
        client = get_local_node_client()
        node_id = (task.node_id or "").strip()
        # Reviews hold a ReviewNodeLease (their own per-node slot); normal tasks
        # track their session on the Task row itself (task.node_session_id). There
        # is no exclusive occupation row either way.
        review_lease_id = (req.get("_review_lease_id") or "").strip()

        # Public tasks (no internal _session_llm) get a gateway LLM config built
        # from the freshly-minted task child key. The plaintext lives only in
        # the in-memory request flow + the node payload, never in snapshots.
        if api_key_copy and not req.get("_session_llm"):
            req = {
                **req,
                "_session_llm": await self._task_llm_config(req, task, api_key_copy["key"]),
            }

        try:
            await self._rewrite_repo_for_git_proxy(req, task)
            # Environment-backed workspace: when the task's environment is set to
            # the worktree mode, the node gets a shared checkout to cut from
            # instead of cloning per task. Must run AFTER the proxy rewrite — it
            # replaces the per-task credential with the environment's.
            await self._apply_environment_workspace(req, task)
            # 会话同步：环境上配了但还没下发到节点的资源（插件/skill），在派发前补
            # 一次真装。没有这一步，用户在环境页加了资源却忘了点「同步」，会话就
            # 静默地在缺能力的环境里跑——那是「我明明加了插件，任务里没有」的根因。
            # 放在 workspace 之后：两者都读同一个环境行，先确定环境可用再谈资源。
            await self._sync_environment_for_dispatch(task)
            # 派发前确保 principal「存在 + 启用」；创建时建失败的话在此补建。
            await self._ensure_task_mcp_principal(task)
            # 策略归环境：把环境的 MCP 行投影成 principal 的 service grants（保留
            # param 行=实例绑定）。环境改 MCP → 下次派发自动跟上。无环境（评审/隔离
            # /历史）跳过，保留 create 时写入的 grants。
            await self._sync_task_mcp_service_grants_from_env(task)
            # session mcps 改从 principal grants 推导（kind-aware 网关 spec / stdio
            # command 行），不再抄 task.mcp_config 的全量 wire specs（含上游密钥）。
            # req 里已有的 _session_mcps（内部调用方，如 webhook review）作为 base，
            # 同名时 grants 派生的安全 spec 胜出；仅 base 独有的条目（会话内工具）
            # 原样保留。
            req["_session_mcps"] = _merge_mcp_config(
                req.get("_session_mcps") if isinstance(req.get("_session_mcps"), list) else None,
                await self._principal_mcp_specs(task),
            )
            session = await self._build_session(req, task)
            assoc_env = await self._build_association_env(req, task)
            if assoc_env:
                # ``NodeCreateSession.env`` is the only cross-process channel that
                # reaches the node agent. The git proxy token rides here (secret)
                # instead of living in .git/config.
                session["env"] = assoc_env
            await self._attach_issue_workflow_mcp(task, req, session)
            resp = await client.dispatch_session(node_id, session)
            if resp.get("accepted") is not True:
                raise RuntimeError(resp.get("error") or "node rejected session")
            session_id = str(resp.get("sessionId") or resp.get("session_id") or "").strip()
            if not session_id:
                raise RuntimeError("node did not return a session id")
            task.node_session_id = session_id
            if review_lease_id:
                await self._record_review_session_id(review_lease_id, session_id)
            prev_workspace_state = task.workspace_state
            prev_status = task.status
            task.workspace_state = "ready"
            # DispatchSession has no prompt slot. Non-empty content is the
            # first turn; empty content intentionally leaves the interactive
            # runtime waiting for the user to type in the task detail page.
            pushed_first_turn = False
            if content := (task.content or "").strip():
                # 与 send_task_message 同一条投递协议：幂等键先落 mc_task_events，
                # 再经 _deliver_turn 推给 runtime（状态推进由 ACK 事件驱动）。失败
                # 只影响这一轮，任务保持可输入，不把创建请求整体报错。
                first_message_id = (req.get("client_message_id") or "").strip() or str(uuid.uuid4())
                try:
                    first_row = await self._persist_user_input_item(
                        task.id, content,
                        client_message_id=first_message_id, delivery_status="pending",
                    )
                    claim, attempt = await self._claim_message_for_dispatch(task, first_row)
                    if claim == "pending":
                        await self._deliver_turn(
                            task, session_id, content, first_message_id, attempt,
                            _derive_task_title(content),
                        )
                        pushed_first_turn = True
                    else:
                        # create 请求被同 ID 重放，已有投递在途/完成；不执行第二遍。
                        pushed_first_turn = claim in ("received", "running", "completed")
                except Exception:
                    logger.exception(
                        "[user-platform] task {} initial input push failed", task.id
                    )
            # ``processing`` means "the agent is working on a turn", which is what
            # the UI renders as 运行中. A dispatched-but-idle session is NOT that:
            # with no first turn the runtime is merely up and waiting for input, so
            # calling it 运行中 the instant dispatch returns was simply wrong — and
            # it hid the phase that actually takes time (clone / runtime start),
            # which the node reports separately via runtime_stage. Stay ``pending``
            # until a turn is really in flight; ``pending`` + a session handle is
            # already the "ready for input" state the detail page keys on.
            task.status = "processing" if pushed_first_turn else "pending"
            # 条件更新：node_session_id 仍为空才写。与恢复 worker 的 stale 接管
            # （见 task_runtime_worker）竞争时只允许一个赢家写句柄；输家以 DB 为
            # 准重读，节点侧 "already exists" 幂等让两句柄同源收敛。
            updated = await Task.filter(id=task.id, node_session_id__isnull=True).update(
                node_session_id=task.node_session_id,
                status=task.status,
                workspace_state="ready",
                updated_at=_utcnow(),
            )
            if updated:
                await self._record_status_transition(
                    task.id, "workspace_state", "ready",
                    frm=prev_workspace_state, reason="session dispatched",
                )
                await self._record_status_transition(
                    task.id, "status", task.status,
                    frm=prev_status, reason="dispatch ready" if pushed_first_turn else "ready idle",
                )
            else:
                # 输了写句柄竞争：以 DB 为准重读，不额外记录历史（赢家已记）。
                fresh = await Task.get_or_none(id=task.id)
                if fresh is not None:
                    task.node_session_id = fresh.node_session_id
                    task.status = fresh.status
                    task.workspace_state = fresh.workspace_state
        except NodeServerUnavailable as exc:
            # Control plane unreachable at the transport layer: retryable. Make
            # it visible while keeping the task pending so manual start / first
            # message / the recovery worker can dispatch once it returns.
            logger.info("[user-platform] task {} dispatch deferred: {}", task.id, exc)
            await self._mark_dispatch_failed(
                task, str(exc) or "节点控制面暂不可用", failure_class=_FAILURE_TRANSIENT
            )
            await self._disable_task_mcp_principal(task)
        except RPCError as exc:
            # The control plane answered with a structured error. Node offline /
            # heartbeat stale / transport-down surfaces as Code.UNAVAILABLE and
            # is retryable (the node comes back); DEADLINE_EXCEEDED (config ack
            # timeout over a half-open/dead connection) is equally transient —
            # treating it as terminal here cancelled user messages for a node
            # that was merely slow for 30 seconds (2026-11-21, TASK-018 定案).
            # Anything else — node deleted, not approved, cannot run the session
            # — is a permanent rejection.
            retryable = exc.code in (Code.UNAVAILABLE, Code.DEADLINE_EXCEEDED)
            logger.info(
                "[user-platform] task {} dispatch {} (code={}): {}",
                task.id, "deferred" if retryable else "rejected", exc.code, exc,
            )
            await self._disable_task_mcp_principal(task)
            await self._mark_dispatch_failed(
                task,
                self._dispatch_rpc_error_message(exc),
                terminal=not retryable,
                failure_class=_FAILURE_TRANSIENT if retryable else _FAILURE_AGENT,
            )
        except Exception as exc:
            logger.exception("[user-platform] task {} orchestration failed", task.id)
            await self._disable_task_mcp_principal(task)
            await self._mark_dispatch_failed(
                task, _dispatch_failure_text(exc), terminal=True
            )
        if (getattr(task, "workspace_state", "") or "") == "dispatch_failed" and (
            getattr(task, "status", "") or "") == "error":
            # Terminal dispatch failure: the pre-persisted first turn (deferred
            # path) would linger as ``pending`` forever — mark it so replay
            # shows an undelivered message instead of a phantom sending one.
            await self._cancel_pending_first_turn(task)
        result = await _task_detail(task)
        if api_key_copy:
            result["api_key"] = self._api_key_response(api_key_copy)
        # notify_created=False for the deferred path: the create response has
        # already emitted task.created, emitting twice would duplicate the
        # in-app row + push. The synchronous path (webhook review, issue flow)
        # still emits here as before.
        if notify_created:
            self._emit_task_created(task)
        return result

    @staticmethod
    async def _cancel_pending_first_turn(task: Task) -> None:
        """Mark the pre-persisted first user_input row as cancelled.

        Only the deferred-create path leaves a durable ``pending`` row (it is
        persisted before dispatch so a crash cannot lose the message). On a
        terminal dispatch failure nothing will ever deliver it; replay must not
        render it as an in-flight send. ``cancelled`` keeps the same-ID resend
        retryable through the normal claim state machine.
        """
        try:
            await TaskEvent.filter(
                task_id=task.id,
                event_type="user_input",
                delivery_status="pending",
                client_message_id__not_isnull=True,
            ).update(delivery_status="cancelled", failure_reason="dispatch_failed")
        except Exception:  # noqa: BLE001 — diagnostics must not mask the failure path
            logger.exception("[user-platform] task {} cancel pending first turn failed", task.id)

    @staticmethod
    def _emit_task_created(task: Task) -> None:
        """Fire the task.created notification without blocking the caller.

        Backgrounded, not awaited: a slow or hanging webhook must not add
        latency to task creation. task.ended is fired from node_server's
        finalizer instead, since that is where the terminal state is decided.
        Goes through the unified notify domain: emit writes the in-app row and
        an outbox row, and the worker pushes it per subscription rule.
        """
        from .notify_core import emit_notification_background

        emit_notification_background(
            "task.created",
            params={
                "task_id": str(task.id),
                "task": task.title or (task.content or "")[:80],
                "status": task.status,
                "provider": task.provider,
            },
            owner_type="user",
            owner_id=str(task.user_id),
            severity="info",
            kind="task",
            source="task_service",
            message=f"任务「{task.title or (task.content or '')[:40]}」已创建",
        )

    @staticmethod
    async def _refresh_api_key_snapshot() -> None:
        """Reload the gateway's API Key snapshot after minting/disabling a task key.

        Auth reads the in-memory snapshot, never the DB (see
        ``Config.refresh_api_keys_cache``). A freshly minted task child key is
        therefore invisible to ``/v1/*`` until some write path reloads it —
        without this call the only thing that did was the 60s reconcile, so the
        node's first request raced it and 401'd, leaving the task with no output
        and no error. Editor child keys already refresh at their route layer; the
        task paths are the same contract. Best-effort: a failed reload must not
        fail task creation (the reconcile still converges), and
        ``refresh_api_keys_cache`` itself keeps the old snapshot on DB error
        rather than blanking it.
        """
        try:
            from config import Config

            await Config.refresh_api_keys_cache()
        except Exception as exc:
            logger.warning("[user-platform] API Key 快照刷新失败: {}", exc)

    @staticmethod
    def _api_key_response(key_copy: dict) -> dict:
        """One-time plaintext response shape for create/rotate."""
        key_value = str(key_copy.get("key") or "")
        return {
            "key_id": key_copy.get("id"),
            "key": key_value,
            "key_masked": f"{key_value[:7]}...{key_value[-4:]}" if len(key_value) > 12 else key_value,
            "version": key_copy.get("version"),
            "expires_at": key_copy.get("expires_at"),
            "usage_limit": key_copy.get("usage_limit") or {},
        }

    async def _task_llm_config(self, req: dict, task: Task, plaintext_key: str) -> dict:
        """Build the gateway LLM config for a public task runtime."""
        from . import config
        from .config import gateway_base_url_for_nodes

        # 节点任务的 LLM 端点必须是**节点 dial 得到**的地址：gateway_public_url 的
        # 默认值是服务端自己的回环，远程节点拿到会打到它自己的回环上（静默连不上）。
        # gateway_base_url_for_nodes 做了同一件事的归一（MCP 网关基址已在用）：
        # 回环 + 已配节点公网 → 用节点 host 替换；显式非回环 → 原样；本地节点 → 不变。
        if (task.node_id or "").strip():
            origin = gateway_base_url_for_nodes(config.settings).rstrip("/")
        else:
            origin = (config.settings.gateway_public_url or "").strip().rstrip("/")
        # 端点拼接口径按客户端习惯分两派（2026-11-15 修 /v1/v1/messages 405）：
        #   - claude / lubricant：**裸 origin**。Claude Code CLI 以 ANTHROPIC_BASE_URL
        #     为 base 自己追加 /v1/messages——给它带 /v1 会打出 /v1/v1/messages 405；
        #     lubricant 的 HTTP 桥（GatewayHttpLLMBridge）拿到带不带 /v1 都能归一
        #     （normalize_gateway_base_url 剥尾），给裸 origin 同样正确。
        #   - codex / opencode 等其余 provider：给 {origin}/v1（它们按 OpenAI 惯例
        #     base 已含版本前缀）。
        endpoint = origin if task.provider in ("claude", "lubricant") else (f"{origin}/v1" if origin else "")
        # 快照为空（不限制）时由 Key 允许集合解析默认模型；不依赖 provider CLI
        # 自己的默认值（它可能不是网关可路由模型）。
        active_model = await self._resolve_task_active_model(task, req)
        effort = _task_reasoning_effort(task)
        extra = {"REASONING_EFFORT": effort} if effort else {}
        # 模型映射（弹框配的 per-provider 表）优先于快照：它描述的是编辑器侧
        # 的模型菜单/档位（claude 档名、codex 目录、opencode/dsh 模型表），contextWindow
        # 由网关模型元数据补齐（弹框不收，见 create_task）。
        raw_mapping = getattr(task, "model_mapping", None)
        mapping = raw_mapping if isinstance(raw_mapping, dict) else None
        model = active_model
        if mapping:
            model = await self._apply_model_mapping(task, mapping, plaintext_key, extra, active_model)
        return {
            "endpoint": endpoint,
            "apiKey": plaintext_key,
            "model": model,
            "protocol": "responses" if task.provider == "codex" else "chat",
            "extra": extra,
        }

    async def _apply_model_mapping(
        self,
        task: Task,
        mapping: dict,
        plaintext_key: str,
        extra: dict,
        active_model: str,
    ) -> str:
        """把 task.model_mapping 翻译成节点 llm.extra 的键，返回主模型名。

        映射形状统一为 {main, slots}（见 _migrate_model_mapping）。extra 键与
        节点 runner 的读取点一一对应：
          - claude:  ``ANTHROPIC_MODEL``（主模型=档名）+ ``ANTHROPIC_DEFAULT_{档}_MODEL``（每档翻译）
          - codex:   ``CODEX_MODEL_CATALOG``（Go 写 model_catalog_json 文件）
          - opencode:``OPENCODE_MODELS``（JS 合并进 opencode.json models 段）
          - dsh:     ``DSH_MODELS``（JS 写 settings.yaml models 列表）
          - gemini/cursor: 只定主模型，无结构化映射。
        返回值 = main（即任务主模型），与 llm.model 同源，二者必须一致。
        """
        def _clean(v) -> str:
            return str(v or "").strip()

        norm = _migrate_model_mapping(task.provider or "", mapping)
        main = _clean(norm.get("main"))
        slots = norm.get("slots") if isinstance(norm.get("slots"), dict) else {}

        # 模型元数据（contextWindow）按需取一次：只有 codex/opencode/dsh 的
        # 目录条目需要，claude 的角色变量与单模型 provider 用不到。
        def _needs_context() -> bool:
            if task.provider in ("codex", "opencode", "dsh"):
                return True
            return False

        ctx_by_id: dict[str, int] = {}
        if _needs_context():
            try:
                from rate_limiter import ModelClientPool

                resp = await ModelClientPool.get_models_response(api_key=plaintext_key or None)
                for m in (resp.get("data") or []):
                    if not isinstance(m, dict) or not m.get("id"):
                        continue
                    try:
                        ctx_by_id[str(m["id"])] = int(m.get("max_context_tokens") or 0)
                    except (TypeError, ValueError):
                        continue
            except Exception as exc:  # noqa: BLE001 — 元数据缺失不该挡映射下发
                logger.warning(
                    "[user-platform] task {} model metadata fetch failed: {}", task.id, exc
                )

        provider = (task.provider or "").strip().lower()
        if provider == "claude":
            # 主模型 = 档名别名（opus/sonnet/haiku/fable），下发成 ANTHROPIC_MODEL。
            # 四个档翻译表（slots.tier.model）下发成 ANTHROPIC_DEFAULT_{档}_MODEL。
            if main:
                extra["ANTHROPIC_MODEL"] = main
            env_key_by_role = {
                "sonnet": "ANTHROPIC_DEFAULT_SONNET_MODEL",
                "opus": "ANTHROPIC_DEFAULT_OPUS_MODEL",
                "fable": "ANTHROPIC_DEFAULT_FABLE_MODEL",
                "haiku": "ANTHROPIC_DEFAULT_HAIKU_MODEL",
            }
            for role, env_key in env_key_by_role.items():
                slot = slots.get(role) if isinstance(slots.get(role), dict) else {}
                value = _clean(slot.get("model"))
                if value:
                    extra[env_key] = value
            return main or active_model
        if provider == "codex":
            catalog = []
            for key, slot in slots.items():
                if not isinstance(slot, dict):
                    continue
                model = _clean(slot.get("model"))
                if not model:
                    continue
                name = _clean(key) or model
                catalog.append({
                    "name": name,
                    "model": model,
                    "context_window": ctx_by_id.get(model, 0),
                })
            if catalog:
                extra["CODEX_MODEL_CATALOG"] = json.dumps(catalog, ensure_ascii=False)
            return main or active_model
        if provider == "opencode":
            # OPENCODE_MODELS = /model 菜单里的可选模型（{平台模型id: {name, limit}}）。
            # OPENCODE_AGENT_CONFIG = OMO（oh-my-openagent）的槽表：OMO 自己是两张
            # 独立表——slots=agents、categories=categories，各槽 {model,
            # fallback_models[]}，值是带 ``agent-compose/`` provider 前缀的模型串
            # （与节点侧写 opencode.json 用的 provider id 一致，见
            # editorconfig.writeOpenCodeRuntimeConfig）。OMO 配置文件是 opencode 目录
            # 下独立的 oh-my-openagent.json，由 JS runner 落到会话临时配置目录。
            models = {}
            agent_slots: dict[str, dict] = {}
            for key, slot in slots.items():
                if not isinstance(slot, dict):
                    continue
                model = _clean(slot.get("model"))
                if not model:
                    continue
                name = _clean(key) or model
                models[model] = {
                    "name": name,
                    "limit": {"context": ctx_by_id.get(model, 0)},
                }
                entry: dict = {"model": f"agent-compose/{model}"}
                chain = slot.get("fallback_models")
                if isinstance(chain, list):
                    cleaned_chain = [f"agent-compose/{_clean(x)}" for x in chain if _clean(x)]
                    if cleaned_chain:
                        entry["fallback_models"] = cleaned_chain
                agent_slots[name] = entry
            category_slots: dict[str, dict] = {}
            raw_categories = mapping.get("categories")
            if isinstance(raw_categories, dict):
                for key, slot in raw_categories.items():
                    if not isinstance(slot, dict):
                        continue
                    model = _clean(slot.get("model"))
                    if not model:
                        continue
                    name = _clean(key) or model
                    models[model] = {
                        "name": name,
                        "limit": {"context": ctx_by_id.get(model, 0)},
                    }
                    entry: dict = {"model": f"agent-compose/{model}"}
                    chain = slot.get("fallback_models")
                    if isinstance(chain, list):
                        cleaned_chain = [f"agent-compose/{_clean(x)}" for x in chain if _clean(x)]
                        if cleaned_chain:
                            entry["fallback_models"] = cleaned_chain
                    category_slots[name] = entry
            if models:
                extra["OPENCODE_MODELS"] = json.dumps(models, ensure_ascii=False)
            if agent_slots or category_slots:
                omo: dict = {}
                if agent_slots:
                    omo["agents"] = agent_slots
                if category_slots:
                    omo["categories"] = category_slots
                extra["OPENCODE_AGENT_CONFIG"] = json.dumps(omo, ensure_ascii=False)
            return main or active_model
        if provider == "dsh":
            models = []
            for key, slot in slots.items():
                if not isinstance(slot, dict):
                    continue
                model = _clean(slot.get("model"))
                if not model:
                    continue
                name = _clean(key) or model
                models.append({
                    "id": model,
                    "name": name,
                    "contextWindow": ctx_by_id.get(model, 0),
                })
            if models:
                extra["DSH_MODELS"] = json.dumps(models, ensure_ascii=False)
            return main or active_model
        # gemini / cursor：单模型 = main
        return main or active_model


    async def _record_review_session_id(self, review_lease_id: str, session_id: str) -> None:
        """Backfill the dispatch session id onto a webhook review's lease.

        Normal tasks store it on ``task.node_session_id``; reviews hold a slot
        on ``ReviewNodeLease`` instead, so the session id lives there.
        """
        if not review_lease_id:
            return
        from .models_review import ReviewNodeLease

        await ReviewNodeLease.filter(id=review_lease_id).update(session_id=session_id)

    @staticmethod
    async def _effective_git_identity_id(task_id: Any) -> uuid.UUID | None:
        """The git identity authorizing a task's repo.

        回落顺序（用户口径：git 跟人走）：
        1. **任务绑定**（任务级显式指定，最高优先级）；
        2. **智能体自己的 identity**——任务挂在哪个智能体上，就先用那个智能体
           绑的 git 身份（``agents.git_identity_id``，经 config_snapshot.env_id
           反查），自定义智能体创建时选的仓库就用这条；
        3. **项目**（``projects.git_identity_id``，历史行为，保留兼容）。
        三档都空 → None，调用方按 keyless / 人默认处理。
        """
        from .models_environment import TaskEnvironment
        from .models_project import Project

        binding = await ProjectTask.filter(task_id=task_id).order_by("created_at").first()
        if binding is not None:
            if binding.git_identity_id:
                return binding.git_identity_id
            if binding.project_id:
                project = await Project.filter(id=binding.project_id).first()
                if project is not None and project.git_identity_id:
                    return project.git_identity_id
        # 没有任务级绑定，回退到任务所在智能体自己的 git 绑定。
        task = await Task.get_or_none(id=task_id)
        if task is not None:
            cfg = task.config_snapshot if isinstance(task.config_snapshot, dict) else {}
            env_ref = str(cfg.get("env_id") or "").strip()
            if env_ref:
                env = await resolve_env_ref_to_agent_row(env_ref)
                if env is not None and env.git_identity_id:
                    return env.git_identity_id
        return None

    async def _sync_environment_for_dispatch(self, task: Task) -> None:
        """派发前，把环境上改过但还没下发的资源真装到节点（会话同步）。

        环境的资源是「期望状态」，装到节点是另一回事，两者靠 revision 对账：
        ``revision > synced_revision`` 就是待同步。只有环境页上的「同步」按钮会
        补装，所以只在环境页加了插件却没点同步就直接开会话——会话跑在缺那份
        能力的环境里，而页面上明明写着「已添加」。这一步让会话自己兜底：派发时
        发现待同步就先装一次，装完 ``synced_revision`` 跟上，待同步标记自然消失。

        只在待同步时才做：revision 机制存在的意义就是跳过这一轮网络往返，不该
        每次开任务都重装一遍。失败不阻断派发——缺一个 skill 远比一个能跑的任务
        好接受，且 ``sync_environment`` 已把错误落到 ``last_sync_error``，页面照
        样看得到，下次派发还会再试（因为 revision 依旧领先）。
        """
        cfg = task.config_snapshot if isinstance(task.config_snapshot, dict) else {}
        env_id = str(cfg.get("env_id") or "").strip()
        if not env_id:
            return

        from .environment_service import EnvironmentError, sync_environment

        env = await resolve_env_ref_to_agent_row(env_id, owner_user_id=str(task.user_id))
        if env is None or not env.enabled:
            return
        if int(env.revision or 0) <= int(env.synced_revision or 0):
            return

        try:
            from .config import gateway_base_url_for_nodes, settings
            from .deps import resolve_team_id

            team_id = await resolve_team_id(str(task.user_id))
            await sync_environment(
                str(task.user_id),
                str(env.id),
                team_id=team_id,
                request_base_url=gateway_base_url_for_nodes(settings),
            )
        except EnvironmentError as exc:
            # 环境页的 sync 路径同款处理：错误已落在 last_sync_error，可见可重试。
            logger.warning(
                "[user-platform] env sync on dispatch task={} env={} failed: {}",
                task.id, env.id, exc.message,
            )
        except Exception as exc:  # noqa: BLE001 - 同步失败不该让会话起不来
            logger.exception(
                "[user-platform] env sync on dispatch task={} env={} error: {}",
                task.id, env.id, exc,
            )

    async def _rewrite_repo_for_git_proxy(self, req: dict, task: Task) -> None:
        """Rewrite a private-repo task's clone URL to the server-side git proxy.

        Only applies when the task carries a git identity (directly or via its
        project) and the control-plane public URL is configured — a public repo
        or a missing origin keeps the existing direct-clone behavior. The real
        username/password/token are stripped from the repo spec so the node never
        receives a usable git credential.

        The main repo is minted ``rw`` (the agent is expected to push its work
        back); associated repos get their own per-scope tokens in
        :meth:`_build_association_env`.

        The clone URL embeds the real repo's host-relative path after ``/git/r/``
        so ``git clone --recurse-submodules`` resolves a relative ``.gitmodules``
        url back into the proxy's ``r/`` namespace; the submodule allowlist
        derived from ``.gitmodules`` is persisted to ``config_snapshot`` where
        the proxy's ``_resolve`` reads it (nothing node-supplied is trusted).
        """
        repo = req.get("repo")
        if not isinstance(repo, dict):
            return
        repo_url = (repo.get("repo_url") or "").strip()
        if not repo_url:
            return
        # Only http(s) repos go through the smart-HTTP proxy. An ssh remote
        # authenticates with keys, not a URL credential, so leave it untouched.
        if not repo_url.startswith(("https://", "http://")):
            return
        # An identity-less repo is a PUBLIC repo: a direct clone is the correct
        # behavior (there is no credential to inject), not a degradation.
        if await self._effective_git_identity_id(task.id) is None:
            return
        # From here on the repo is PRIVATE and we have a credential for it, so the
        # proxy is the only path that can authenticate the clone. The three
        # preconditions below used to `return` silently — which left a private
        # clone to run with no credential, and git then either failed opaquely or
        # (on a host with a credential helper) prompted for an account/password.
        # Raise instead, naming the exact missing piece: this is a deployment
        # misconfiguration an operator can fix, and the message is what reaches
        # dispatch_error / the task page.
        if not _git_proxy_origin():
            raise ValueError("git_proxy_origin_missing")
        if not _git_proxy_control_token():
            # No shared control token ⇒ the proxy keys its HMAC on an empty secret
            # and refuses (503). Shipping the URL anyway would fail at the node.
            raise ValueError("git_proxy_token_missing")
        rewritten = dict(repo)
        rewritten["repo_url"] = _git_proxy_url(
            str(task.id), _GIT_PROXY_SCOPE_MAIN, _GIT_PROXY_MODE_RW,
            repo_path=_host_relative_path(repo_url),
        )
        for credential_field in ("username", "password", "token"):
            rewritten.pop(credential_field, None)
        req["repo"] = rewritten
        # Best-effort: a .gitmodules fetch failure must not stop the main clone
        # from being rewritten — the proxy then just rejects non-parent r/ paths.
        try:
            await self._persist_submodule_allowlist(task, repo_url, (repo.get("branch") or "").strip())
        except Exception:  # noqa: BLE001
            logger.exception("[user-platform] task {} submodule allowlist build failed", task.id)

    async def _apply_environment_workspace(self, req: dict, task: Task) -> None:
        """任务只有两个来源，派发判断只看这一个字段（``source_editor_session_id``）：

        * **同步会话**（非空）——平台把节点上已有的编辑器会话接进来管理。工作
          目录原地不动：不切 worktree、不给凭据。唯一的节点侧动作是懒派发重建
          会话时告诉它「跑在这个目录里」（环境的 ``external_path``，若有）——
          provider 的会话状态按目录索引，目录错了就续接不上原对话。
        * **新建任务**（空）——节点在环境的代码目录上 ``git worktree add`` 一个
          任务专属工作树，对话在里面跑。代码目录是建环境时定死的一个事实：
          导入环境 = 操作者已有的目录；新建环境 = 平台 clone 出来的那份。两种
          情况节点收到的是同一条指令，派发层不再区分模式。任务级「创建 worktree」
          开关可关（见下）；同步会话不受开关影响。

        环境不存在/禁用照旧报错（禁用就该停，静默降级是「环境明明配了却被无视」
        那一类 bug 的源头）。既没有代码目录也没有项目的历史行 → 什么都不做，
        任务走历史行为（自己 clone）。本函数只在派发这一次被调用；会话跑起来
        之后节点按 session_id 找目录，不再看任何来源。
        """
        cfg = task.config_snapshot if isinstance(task.config_snapshot, dict) else {}
        env_id = str(cfg.get("env_id") or "").strip()
        if not env_id or not isinstance(req.get("repo"), dict):
            return

        from .environment_service import node_native_path
        from .models_environment import WORKSPACE_MODE_EXTERNAL, WORKSPACE_MODE_WORKTREE
        from .models_project import Project

        env = await resolve_env_ref_to_agent_row(env_id, owner_user_id=str(task.user_id))
        if env is None or not env.enabled:
            # A disabled environment must not silently fall back to a per-task
            # clone: that would look like the environment "worked" while quietly
            # ignoring the setting the operator just turned off.
            if env is not None:
                raise ValueError("environment_disabled")
            return

        # 代码目录准备闸门：clone 属于环境这一侧（建环境时异步跑、页面可见、可
        # 重试）。节点派发只切 worktree 不 clone，所以环境没备好就是环境的问题——
        # 报在环境页让任务等，而不是让任务转几分钟圈或替环境兜底。
        # （external/shared 建好即 ready，天然不落在下面两个分支。）
        provision_state = str(getattr(env, "provision_state", "") or "").strip()
        if provision_state == "provisioning":
            raise ValueError("environment_provisioning")
        if provision_state == "failed":
            raise ValueError("environment_provision_failed")

        # 环境的代码目录（建环境时定死的一个事实；虚拟形式转原生，节点用
        # filepath.IsAbs 判目录，"/D:/x" 在 Windows 上会被判成相对路径而静默退化）。
        checkout = ""
        if str(env.external_path or "").strip():
            checkout = node_native_path(str(env.external_path))

        tags = req.get("_session_tags")
        if not isinstance(tags, dict):
            tags = {}

        # 来源一：同步会话。不切 worktree；目录原地不动（有代码目录才打标签，
        # 没有就维持历史行为——节点按 task_id 自己 clone，谈不上「原地」）。
        if str(getattr(task, "source_editor_session_id", None) or "").strip():
            if checkout:
                tags["workspace_mode"] = WORKSPACE_MODE_EXTERNAL
                tags["env_id"] = str(env.id)
                tags["external_workdir"] = checkout
                req["_session_tags"] = tags
            return

        # 来源二：新建任务。默认切 worktree，从环境的代码目录切。代码目录两种形态：
        #   external_path 存在 = 导入环境的操作者目录 / fresh 环境建环境时 clone 进
        #   用户目录的那份 → 节点从它切，不 clone、不给凭据；
        #   两者都没有但 mode=worktree = 平台托管 clone（节点 envs/<id>/repo）→
        #   provisioning 已备好，派发不补 clone，凭据是环境级的（活过单个任务）。
        # 其余（历史 shared 行）没有可切的检出 → 维持历史行为，任务自己 clone。
        #
        # 「创建 worktree」任务级开关（默认开）。关掉 = 不给这个任务建独立工作树：
        #   有现成目录（导入/fresh）→ 直接在环境目录里跑（external 标签）；
        #   没有现成目录（托管 clone 环境）→ 不碰共享检出，任务自己 clone 一份
        #   （历史行为）。同步会话不受这个开关影响（它本来就不切）。
        if cfg.get("create_worktree") is False:
            if checkout:
                tags["workspace_mode"] = WORKSPACE_MODE_EXTERNAL
                tags["env_id"] = str(env.id)
                tags["external_workdir"] = checkout
                req["_session_tags"] = tags
            return
        if not checkout and str(env.workspace_mode or "") != WORKSPACE_MODE_WORKTREE:
            return
        if not checkout:
            # 仓库地址优先用智能体自己绑的（``agents.repo_url``，自定义智能体创建
            # 时选的仓库）；没绑才回落项目仓库。git 代理同理：env_id 即智能体的
            # 磁盘身份，代理侧按它取凭据（智能体 identity → 项目 identity 回落）。
            agent_repo_url = str(getattr(env, "repo_url", "") or "").strip()
            if agent_repo_url:
                repo_url = agent_repo_url
            else:
                if env.project_id is None:
                    raise ValueError("environment_has_no_project")
                project = await Project.get_or_none(id=env.project_id)
                repo_url = str((project.repo_url if project else "") or "").strip()
                if not repo_url:
                    raise ValueError("environment_project_has_no_repo")
            if repo_url.startswith(("https://", "http://")) and (
                await self._effective_git_identity_id(task.id)
            ) is not None:
                req["repo"]["repo_url"] = environment_git_proxy_url(str(env.id), repo_url)
                for credential_field in ("username", "password", "token"):
                    req["repo"].pop(credential_field, None)

        # 多 git 配置：从 mc_agent_git_repos 读出该智能体的**全部配置**（主仓第一
        # ——节点按这个约定区分主仓 worktree 名字与追加仓），逐条签发代理 URL，
        # 放进 session["repos"]。主仓同时仍在 agents.repo_url（main scope，旧节点
        # 只认那条）。配置读不到的智能体 repos 为空，节点走历史单仓路径。
        await self._attach_agent_repos(req, env, tags)

        tags["workspace_mode"] = WORKSPACE_MODE_WORKTREE
        tags["env_id"] = str(env.id)
        if checkout:
            tags["external_workdir"] = checkout
        req["_session_tags"] = tags

    async def _attach_agent_repos(self, req: dict, env, tags: dict) -> None:
        """把智能体的多 git 配置放进 session spec（``req["repos"]``，主仓第一）。

        每条 ``{name, git: {url(代理签名), branch}}``——节点在 worktree 模式为
        每仓切 worktree（容器布局：worktrees/<task>/<name>/），其余模式 clone 进
        工作目录的 ``<name>/`` 子目录。主仓也在这份列表里（repos[0]）：它的共享
        检出仍是旧 envRepoDir，但 worktree 子目录要用配置行自己的 name。
        Best-effort：单条签名失败（proxy 未配置）落回匿名 URL，不阻断派发。
        """
        from .models_environment import AgentGitRepo

        # env 行已带 agents.id 映射（agent_id 字段，2026-11-21）；缺失（测试
        # fake/老查询）时回退按 env_id 查一次。
        agent_int_id = getattr(env, "agent_id", None)
        if agent_int_id is None:
            from db import PostgresClient

            if PostgresClient.pool is None:
                return
            async with PostgresClient.pool.acquire() as conn:
                agent_int_id = await conn.fetchval("SELECT id FROM agents WHERE env_id=$1", env.id)
        if agent_int_id is None:
            return
        configs = list(await AgentGitRepo.filter(agent_id=int(agent_int_id)).order_by("created_at"))
        if not configs:
            return
        # 主仓排第一（is_primary 行；没有则最早创建的）。
        configs.sort(key=lambda c: (not c.is_primary, c.created_at))
        repos: list[dict] = []
        for i, cfg in enumerate(configs):
            url = str(cfg.repo_url or "").strip()
            name = str(cfg.name or "").strip()
            if not url or not name:
                continue
            git_spec: dict = {"url": url, "branch": str(cfg.branch or "")}
            if url.startswith(("https://", "http://")) and cfg.git_identity_id is not None:
                try:
                    if i == 0:
                        # 主仓走 main scope（r/ 子模块白名单是主仓专属）。
                        git_spec["url"] = environment_git_proxy_url(str(env.id), url)
                    else:
                        git_spec["url"] = agent_repo_proxy_url(str(env.id), str(cfg.id), url)
                except ValueError as exc:
                    # 代理未配置：该仓以匿名 URL 下发（公开仓可拉，私有仓节点上
                    # 失败——与主仓无代理时的行为一致）。
                    logger.warning("[task] repo proxy url missing ({}), shipping plain url: {}", exc, name)
            repos.append({"name": name, "git": git_spec})
        if repos:
            req["repos"] = repos

    async def _persist_submodule_allowlist(self, task: Task, repo_url: str, branch: str) -> None:
        """Derive the ``.gitmodules`` submodule allowlist and store it for the proxy.

        The proxy must decide — without trusting the node — whether a
        ``/git/r/<path>`` request is a submodule fetch this task's repo actually
        declared. The only source of truth is the repo's own ``.gitmodules``, so
        the gateway reads it once at dispatch with the task's git identity and
        persists the resolved same-host paths into ``config_snapshot`` (key
        ``submodule_paths``), where the proxy's ``_resolve`` picks them up.

        Best-effort: a fetch/parse failure leaves the key unset, and the proxy
        then rejects every non-parent ``r/`` path (fail closed) while the main
        clone keeps working (it matches the task's own repo path).
        """
        import base64 as _base64

        from . import git_clients
        from .git_service import git_service
        from .project_service import (
            _derive_full_name,
            _resolve_submodule_url,
            parse_gitmodules,
        )

        identity_id = await self._effective_git_identity_id(task.id)
        if identity_id is None:
            return
        identity = await git_service.load_identity_for_read(str(identity_id))
        if identity is None or not identity.access_token:
            return
        platform = (identity.platform or "").lower()
        if not git_clients.supports_platform(platform):
            return
        full_name = _derive_full_name(repo_url)
        if not full_name:
            return
        opts = git_service._build_repo_options(identity)
        try:
            blob = await git_clients.fetch_blob(
                platform, full_name, opts, path=".gitmodules", ref=branch
            )
        except git_clients.GitClientError as exc:
            logger.info(
                "[user-platform] task {} .gitmodules fetch failed (submodule proxy disabled): {}",
                task.id, exc,
            )
            return
        if blob is None or not blob.content:
            return
        try:
            text = _base64.b64decode(blob.content, validate=True).decode("utf-8", errors="replace")
        except (ValueError, UnicodeDecodeError):
            return
        sections = parse_gitmodules(text)
        if not sections:
            return

        parent = urlparse(repo_url.strip())
        parent_authority = f"{parent.scheme.lower()}://{parent.netloc.lower()}"
        paths: list[str] = []
        for section in sections:
            sub_url = _resolve_submodule_url(repo_url, section["url"])
            parsed = urlparse(sub_url)
            if f"{parsed.scheme.lower()}://{parsed.netloc.lower()}" != parent_authority:
                # A different host cannot be served by the proxy (it would have to
                # forward to an arbitrary upstream) — left to git's direct fetch.
                continue
            sub_path = (parsed.path or "").strip("/")
            if sub_path:
                paths.append(sub_path)
        if not paths:
            return

        snapshot = dict(task.config_snapshot or {}) if isinstance(task.config_snapshot, dict) else {}
        snapshot["submodule_paths"] = sorted(set(paths))
        task.config_snapshot = snapshot
        try:
            await Task.filter(id=task.id).update(config_snapshot=snapshot)
        except Exception:  # noqa: BLE001 - the main clone must not depend on this
            logger.exception(
                "[user-platform] task {} submodule allowlist persist failed", task.id
            )

    async def _build_association_env(self, req: dict, task: Task) -> list[dict]:
        """Build ``NodeCreateSession.env`` entries for the task project's associations.

        For each association A→B of the task's project:
          * B reachable with A's git identity → an ``AI_LUBRICANT_DEP_GIT_<i>`` JSON
            entry carrying the proxy clone URL (scope=B's project id, mode from
            B's write capability) plus the workspace subdirectory to clone into.
          * B unreachable → an ``AI_LUBRICANT_DEP_PLACEHOLDER_<i>`` entry so the
            node materializes a named placeholder directory instead of cloning.

        Returns ``[]`` when the task has no project, no associations, or the proxy
        is not configured. Secrets are flagged so the node/control plane can redact
        them in logs.
        """
        project_id = (req.get("extra") or {}).get("project_id")
        if not project_id:
            return []
        if not _git_proxy_origin() or not _git_proxy_control_token():
            return []

        from .models_project import Project, ProjectAssociation

        source = await Project.filter(id=_maybe_uuid(project_id)).first()
        if source is None:
            return []
        rows = await ProjectAssociation.filter(source_project_id=source.id).order_by("created_at")
        if not rows:
            return []

        # Imported lazily: project_service imports task_service at module load,
        # so a top-level import here would be circular.
        from .project_service import project_service

        env: list[dict] = []
        dep_index = 0
        placeholder_index = 0
        for assoc in rows:
            target = await Project.filter(id=assoc.target_project_id).first()
            if target is None:
                continue
            # Sanitize the stored subdir too, not just the derived one: the row is
            # user-supplied, and a separator/traversal value must never reach the
            # node's workspace join (the node re-checks, but do not emit it).
            subdir = _safe_subdir(assoc.target_subdir) if (assoc.target_subdir or "").strip() else _safe_subdir(target.name)
            try:
                can_read, can_write = await project_service._probe_target_capability(source, target)
            except Exception:  # noqa: BLE001 - a probe failure must not block dispatch
                can_read, can_write = False, False
            if not can_read:
                env.append({
                    "name": f"AI_LUBRICANT_DEP_PLACEHOLDER_{placeholder_index}",
                    "value": f"{target.name}|{subdir}",
                    "secret": False,
                })
                placeholder_index += 1
                continue
            mode = _GIT_PROXY_MODE_RW if can_write else _GIT_PROXY_MODE_RO
            spec = {
                "url": _git_proxy_url(str(task.id), str(target.id), mode),
                "branch": target.branch or "",
                "subdir": subdir,
                "mode": mode,
            }
            env.append({
                "name": f"AI_LUBRICANT_DEP_GIT_{dep_index}",
                "value": json.dumps(spec, ensure_ascii=False),
                "secret": True,
            })
            dep_index += 1
        return env

    async def _build_session(self, req: dict, task: Task) -> dict:
        """Build the agent-compose CreateSession payload ("下发参数包").

        ``provider`` is required by the node (it rejects an empty one). It is
        the **task row's provider** first（create_task 时已被 env_row 校正过——
        任务行是运行形态的单一真相源）；req.provider/cli_name 只在任务行缺失时
        兜底。此前只读 req：内部派发路径（dispatch_existing 等）的 req 不带
        provider，会静默回落 _DEFAULT_PROVIDER="claude"——任务行写着
        lubricant、节点却起了 Claude Code CLI（2026-11-15 小队派发 405 的
        runner 错位根因）。The session is ``interactive`` so the initial task
        content can be pushed as a ``human_message`` turn — the dispatch
        message itself has no prompt field. Repo url/branch map onto the node
        git spec; the node self-provisions the workspace (no files pushed).
        """
        provider = (
            (getattr(task, "provider", "") or "").strip().lower()
            or (req.get("provider") or "").strip().lower()
            or _CLI_TO_PROVIDER.get((req.get("cli_name") or "").strip().lower(), _DEFAULT_PROVIDER)
        )
        session: dict[str, Any] = {
            "sessionId": str(task.id),
            "taskId": str(task.id),
            "projectId": str((req.get("extra") or {}).get("project_id") or ""),
            # 缺参自动补上下文（2026-11-19）：issue 锚（mc_work_task id）+ 任务
            # owner。润滑服务跑在节点上、没有 PG 池，capability_call 的
            # project_id/task_id/user_id 自动补只能靠这份下发的上下文；不传则
            # kb.search/squad.list 等带 project_id 必填的方法在 agent 未显式传参
            # 时全部报 missing_required_params（TASK-006 实证）。
            # 走 tags（proto field 12，无 proto 改动）：Go startFrame 按 key 透传。
            "issueId": str((req.get("extra") or {}).get("issue_id") or ""),
            "userId": str(getattr(task, "user_id", "") or ""),
            "provider": provider,
            "interactive": True,
            "tags": {
                **dict(req.get("_session_tags") or {}),
                "issue_id": str((req.get("extra") or {}).get("issue_id") or ""),
                "owner_user_id": str(getattr(task, "user_id", "") or ""),
            },
        }        # Execution-environment isolation tier. Stored on the task's
        # config_snapshot at create time. The node refuses env_mode=system
        # unless it opted in; shared requires env_id and the node resolves it to
        # a local dir. Empty/isolated is the historic default (per-session home).
        cfg = task.config_snapshot if isinstance(task.config_snapshot, dict) else {}
        env_mode = str(cfg.get("env_mode") or "").strip().lower()
        if env_mode and env_mode not in {"isolated", "shared", "system"}:
            raise ValueError(f"unsupported env_mode {env_mode!r}")
        if env_mode and env_mode != "isolated":
            # 节点目录标识（2026-11-21）：有 agent → agent-<id>（目录按身份落）；
            # 无 agent 历史 → 维持快照旧 uuid。协议字段名 envId 不变（节点不动）。
            env_id = await node_env_ref_for_task(task)
            if env_mode == "shared" and not env_id:
                raise ValueError("env_mode=shared requires env_id")
            session["envMode"] = env_mode
            if env_id:
                session["envId"] = env_id
            # Shared AND system tiers: the task activates a SUBSET of the
            # environment's installed resources. An empty/absent list means
            # "everything the environment has" (the node enumerates it). These
            # names never install or remove anything — that is the
            # environment's job — they just pick what this run turns on, so a
            # task deactivating a skill cannot uninstall it for other tasks on
            # the same environment. System tier works the same way: the node
            # narrows the operator's HOME skills with the same explicit-list
            # rule (activeSkillNames does not branch on env_mode), it only
            # refuses to WRITE into that HOME.
            if env_mode in ("shared", "system"):
                active_skills = cfg.get("active_skills")
                active_plugins = cfg.get("active_plugins")
                if isinstance(active_skills, list) and active_skills:
                    session["activeSkills"] = [str(s) for s in active_skills if str(s).strip()]
                if isinstance(active_plugins, list) and active_plugins:
                    session["activePlugins"] = [str(s) for s in active_plugins if str(s).strip()]
        # Platform-level task prompt (all env tiers). The node writes it to
        # stateRoot/agents/system-prompts/system-prompt.txt; the runtime splices
        # it into the provider's systemContext every turn (hot-switch, no
        # restart). Empty = no prompt injected (the node skips the write).
        session["systemPrompt"] = str(cfg.get("system_prompt") or "")
        # Internal callers (webhook review, issue workflow) may attach a reviewed
        # capability bundle. Public CreateTaskReq does not expose these underscore
        # keys, so an API client cannot inject arbitrary skill/MCP endpoints.
        for key, target in (
            ("_session_skills", "skills"),
            ("_session_mcps", "mcps"),
            ("_session_plugins", "plugins"),
        ):
            items = req.get(key)
            if isinstance(items, list):
                session[target] = [dict(item) for item in items if isinstance(item, dict)]
        mode = (req.get("mode") or "").strip()
        if mode:
            session["mode"] = mode
        model_id = req.get("model_id")
        if model_id:
            session["model"] = str(model_id)
        # Internal callers may pin the LLM config (endpoint/apiKey/model) for this
        # run — webhook review uses it to plant its own limited child key. The
        # node maps it onto the CLI's environment.
        llm = req.get("_session_llm")
        if isinstance(llm, dict) and llm:
            session["llm"] = dict(llm)
        repo = req.get("repo") or {}
        repo_url = repo.get("repo_url")
        if repo_url:
            branch_mode = (repo.get("branch_mode") or "default").strip()
            if branch_mode == "auto":
                # 从默认分支确定性创建 task/<task_id>，与编辑器 auto 对齐。
                git: dict[str, Any] = {
                    "url": repo_url,
                    "branch": "",
                    "createBranch": True,
                    "newBranch": f"task/{str(task.id)}",
                }
            else:
                git = {"url": repo_url, "branch": repo.get("branch") or ""}
            if repo.get("commit"):
                git["commit"] = repo["commit"]
            for credential_field in ("username", "password", "token"):
                value = repo.get(credential_field)
                if value:
                    git[credential_field] = value
            session["git"] = git
        # 多 git 配置（主仓第一——节点按 repos[0] 区分主仓 worktree 名字）。
        # git 仍在 session["git"]（旧节点兼容：忽略 repos 只 clone 主仓）。
        session_repos = req.get("repos")
        if isinstance(session_repos, list) and session_repos:
            session["repos"] = [dict(item) for item in session_repos if isinstance(item, dict)]
        return session

    @staticmethod
    def _dispatch_rpc_error_message(exc: RPCError) -> str:
        """Translate structured dispatch failures without hiding their cause."""
        message = (exc.message or str(exc) or "").strip()
        lower = message.lower()
        if exc.code == Code.UNAVAILABLE:
            if "offline" in lower:
                return f"执行节点离线（{message}）"
            if "heartbeat stale" in lower:
                return f"执行节点心跳超时（{message}）"
            if "disconnected" in lower:
                return f"执行节点连接中断（{message}）"
            return f"节点运行时暂不可用（{message or 'unavailable'}）"
        if exc.code == Code.NOT_FOUND:
            return f"执行节点或会话不存在（{message or 'not found'}）"
        if exc.code in (Code.PERMISSION_DENIED, Code.FAILED_PRECONDITION):
            return f"执行节点拒绝派发（{message or exc.code}）"
        return f"任务派发失败（{message or exc.code}）"

    async def _mark_dispatch_failed(
        self,
        task: Task,
        message: str,
        *,
        terminal: bool = False,
        failure_class: str | None = None,
    ) -> None:
        """Persist a dispatch failure so its reason is visible in the UI.

        The failure is recorded as ``workspace_state='dispatch_failed'`` plus the
        ``dispatch_error`` text the detail page renders. ``terminal`` selects the
        task status: a retryable failure (node offline / control plane down)
        stays ``pending`` so the recovery worker and the retry button can
        re-dispatch once the node returns; a permanent rejection (node deleted /
        not approved / cannot run the session) goes ``error``. ``workspace_state``
        is set either way so the reason is never hidden behind a plain status.

        失败分类（``_classify_task_failure``）随原因落快照：caller 说的 retryable
        （UNAVAILABLE → transient）维持原语义；非 terminal 的失败若被分类判成
        poisoned / agent_error（如节点回了一种类 401/413 的文案），这里保守升格为
        terminal——worker 不再捡起，等人工。

        A terminal failure also parks the task child key (error is a terminal
        state for the key lifecycle, same as task_events finishing it).
        """
        snapshot = dict(task.config_snapshot or {}) if isinstance(task.config_snapshot, dict) else {}
        snapshot["dispatch_error"] = (message or "节点控制面暂不可用")[:1000]
        # 失败分类随原因一起落快照：TaskRuntimeWorker 只自动重派 transient 类；
        # poisoned/agent_error 保持 terminal（等人工），非 terminal 的会被这里
        # 保守升格为 terminal（分类明确说「续派不会好」时不再留给 worker 空转）。
        failure_class = failure_class or _classify_task_failure(snapshot["dispatch_error"])
        snapshot["failure_class"] = failure_class
        if not terminal and failure_class != _FAILURE_TRANSIENT:
            terminal = True
        task.config_snapshot = snapshot
        prev_workspace_state = task.workspace_state
        prev_status = task.status
        task.workspace_state = "dispatch_failed"
        task.status = "error" if terminal else "pending"
        await task.save(
            update_fields=["config_snapshot", "workspace_state", "status", "updated_at"]
        )
        # Both machines moved in one save; record them separately so a trail read
        # can ask "when did workspace_state fail?" independently of the status the
        # failure was classified as (retryable → pending, permanent → error).
        await self._record_status_transition(
            task.id, "workspace_state", "dispatch_failed",
            frm=prev_workspace_state, reason=snapshot["dispatch_error"],
        )
        await self._record_status_transition(
            task.id, "status", task.status, frm=prev_status,
            reason=("terminal: " if terminal else "retryable: ") + snapshot["dispatch_error"],
        )
        if terminal:
            await self._park_task_api_key(task)
        # 会话域 → issue 域回写（task 行挂了 issue_id 才有意义；系统工作流的
        # wait 节点等的是 mc_work_task 的状态变化，派发失败只发生在会话域）。
        await self._writeback_issue_dispatch_error(task, message, terminal=terminal)

    async def _writeback_issue_dispatch_error(
        self, task: Task, message: str, *, terminal: bool
    ) -> None:
        """把会话域派发失败合并回 issue 行（mc_work_task.custom_props）。

        仅当会话任务行挂了 ``issue_id`` 时动作；按 ``DISPATCH_WAITABLE`` /
        ``DISPATCH_BLOCKED`` 分档写进 ``custom_props.system_dispatch.last_error``，
        保留既有 assignee 指纹（只追加错误，不改派发状态）。terminal → blocked，
        可重试 → waitable。全部 best-effort：任何失败只记日志，不影响会话域自身
        的失败落盘。"""
        issue_id = getattr(task, "issue_id", None)
        if not issue_id:
            return
        try:
            from agent_service_v2.system_workflows import DISPATCH_BLOCKED, DISPATCH_WAITABLE
            from .models_work_task import WorkTask
            from .service_collab import activity_notify
            from .service_work_task import _utcnow as _issue_now

            entry = {
                "status": DISPATCH_BLOCKED if terminal else DISPATCH_WAITABLE,
                "reason": "dispatch_terminal_rejected" if terminal else "dispatch_retryable",
                # 规范细码（2026-11-23，照搬 multica taskfailure）：小队/人一眼看真实原因，
                # 不再只有 retryable/terminal 两个粗值。
                "code": _refined_failure_code(message),
                "error": (message or "")[:300],
                "at": _issue_now().isoformat(),
            }
            # CAS 合并（与 service_work_task.record_dispatch 同款乐观锁模式）：
            # 撞车重读，避免并发盖掉别人的 assignee 指纹。
            issue = await WorkTask.get_or_none(id=str(issue_id))
            if issue is None:
                return
            for _attempt in range(3):
                cp = dict(issue.custom_props or {})
                sd = dict(cp.get("system_dispatch") or {})
                sd["last_error"] = entry
                cp["system_dispatch"] = sd
                updated = await WorkTask.filter(
                    id=issue.id, version=issue.version
                ).update(
                    custom_props=cp, version=issue.version + 1, updated_at=_issue_now(),
                )
                if updated:
                    break
                issue = await WorkTask.get_or_none(id=issue.id)  # 撞车：重读再试
                if issue is None:
                    return
            else:
                logger.warning(
                    "[task-dispatch] issue {} CAS 写回 dispatch error 连续冲突，放弃", issue_id
                )
            if terminal:
                await activity_notify(
                    task_id=str(issue_id),
                    event_type="collab.status_changed",
                    title="任务派发受阻",
                    message=(
                        f"任务派发被永久拒绝，需要人工处理：{(message or '')[:200]}"
                    ),
                )
        except Exception as exc:  # noqa: BLE001 — 回写失败不影响会话域
            logger.warning(
                "[task-dispatch] issue {} 回写 dispatch error 失败：{}", issue_id, exc
            )

    @staticmethod
    async def _record_runtime_error(task: Task, reason: str) -> None:
        """Persist why a session died so the task page can state the cause.

        Reuses the ``dispatch_error`` snapshot slot the detail page already
        renders: from the user's point of view "派发失败" and "运行环境启动失败"
        are the same question ("why can't my task run, and what do I do?"), so
        they share one display path instead of adding a parallel field.
        ``workspace_state`` is left alone — the runtime *was* dispatched; it is
        the run that failed, and overwriting it would lose that distinction.
        """
        reason = (reason or "").strip()
        if not reason:
            return
        snapshot = dict(task.config_snapshot or {}) if isinstance(task.config_snapshot, dict) else {}
        snapshot["dispatch_error"] = reason[:1000]
        # 运行期失败同样分类落快照：手动重试的「续 session 还是新开 session」
        # 判定读这里（见 retry_failed_task）。
        snapshot["failure_class"] = _classify_task_failure(reason)
        # 规范细码 + 尝试信息（2026-11-23）：随失败一起落，小队/人看得到真实原因。
        snapshot["failure_code"] = _refined_failure_code(reason)
        snapshot["attempt"] = int(snapshot.get("retry_count") or 0) + 1
        task.config_snapshot = snapshot
        try:
            await Task.filter(id=task.id).update(config_snapshot=snapshot)
        except Exception:  # noqa: BLE001
            logger.exception(
                "[user-platform] task {} runtime error persist failed", task.id
            )
        # 会话运行期失败 → 承接它的工作任务要跟着走（2026-11-19）：
        # 之前只有「派发失败」回写 last_error，运行期挂掉（signal: killed / 环境
        # 异常退出）工作任务状态原封不动——子任务停在 in_progress/todo，队长永远
        # 等不到收口（TASK-007/008/009 实证）。这里把承接任务置 blocked 并写原因，
        # 让它显式等人工/唤醒规则处理，而不是假装还在跑。
        # staticmethod 里没有 self：按类名调用（此前写 self 会 NameError，
        # 运行期失败的行因此永远写不回承接任务）。
        await TaskService._block_work_task_on_runtime_failure(task, reason)

    @staticmethod
    async def _block_work_task_on_runtime_failure(task: Task, reason: str) -> None:
        """会话运行期失败 → 承接的 ``mc_work_task`` 置 blocked（best-effort）。

        只动「assignee 是 agent/squad 且尚未终态」的任务行；已经是 blocked 的
        保持原状（避免反复覆盖 review 批注）。工作任务侧的状态流转复用
        ``WorkTaskService.transition`` 的语义（走 reviews 轨迹 + lifecycle 唤醒），
        但以 actor=None 标记为系统动作，防唤醒链自我激励。
        """
        issue_id = getattr(task, "issue_id", None)
        if not issue_id:
            return
        try:
            from .models_work_task import WorkTask, TERMINAL_STATUSES

            row = await WorkTask.get_or_none(id=issue_id)
            if row is None or row.status in TERMINAL_STATUSES or row.status == "blocked":
                return
            if not row.assignee_type:
                return
            from .service_work_task import WorkTaskService

            svc = WorkTaskService()
            await svc.transition(
                user_id=str(row.user_id),
                task_id=str(row.id),
                to_status="blocked",
                reason=f"承接会话异常结束：{reason[:200]}",
            )
            # 失败自动落任务评论（2026-11-21，对齐 multica createAgentComment）：
            # blocked 之外在任务动态上留一条 system 评论——状态轨迹只有一行
            # from→to，评论才能承载完整原因与下一步建议（multica run 失败必落
            # 评论的语义）。best-effort，失败不影响 blocked 本身。
            try:
                from .models_collab import TaskComment as _TC

                await _TC.create(
                    id=__import__("uuid").uuid4(),
                    task_id=row.id,
                    author_type="system",
                    author_id="task-runtime",
                    body=(
                        f"承接会话异常结束，任务已自动置为「已阻塞」。\n\n"
                        f"原因：{reason[:600]}\n\n"
                        "下一步：排查后手动重试，或由队长重新派发。"
                    ),
                    mentions=[],
                )
            except Exception as exc:  # noqa: BLE001 — 评论失败不影响 blocked
                logger.debug(
                    "[user-platform] runtime failure comment failed task={}: {}", row.id, exc
                )
            logger.info(
                "[user-platform] task {} runtime failure → work task {} blocked ({})",
                task.id, row.code, reason[:80],
            )
        except Exception as exc:  # noqa: BLE001 — 回写失败不影响会话域自身失败落盘
            logger.warning(
                "[user-platform] task {} work-task block writeback failed: {}", task.id, exc
            )

    @staticmethod
    async def _reset_retry_budget(task: Task) -> None:
        """Clear the failure-retry bookkeeping once a session proves healthy again.

        ``auto_retry_count``/``retry_count`` count the *consecutive* failure
        streak (a turn that really started, or a successful result, resets it),
        so a long-lived session that recovered keeps its full retry budget for
        the next transient failure. Best-effort: a failed reset must never abort
        the event loop that reports the success.
        """
        snapshot = dict(task.config_snapshot or {}) if isinstance(task.config_snapshot, dict) else {}
        changed = False
        for key in ("auto_retry_count", "retry_count", "session_retry_at", "failure_class"):
            if key in snapshot:
                snapshot.pop(key, None)
                changed = True
        if not changed:
            return
        task.config_snapshot = snapshot
        try:
            await Task.filter(id=task.id).update(config_snapshot=snapshot)
        except Exception:  # noqa: BLE001
            logger.exception("[user-platform] task {} retry budget reset failed", task.id)

    @staticmethod
    async def _clear_dispatch_failed(task: Task) -> dict:
        """Return config snapshot with transient dispatch metadata removed."""
        snapshot = dict(task.config_snapshot or {}) if isinstance(task.config_snapshot, dict) else {}
        snapshot.pop("dispatch_error", None)
        snapshot.pop("dispatch_retry_at", None)
        task.config_snapshot = snapshot
        return snapshot

    @staticmethod
    async def _clear_runtime_stage(task: Task) -> None:
        """Reset the reported bring-up step before a fresh run begins.

        Stage values describe *one* attempt. Without clearing them, a retry keeps
        rendering the previous failure ("卡在「检查运行环境」") until the node's
        first new stage frame lands — so the button appears to do nothing, or
        worse, to have failed again instantly. Cleared here rather than in the
        node path because only the gateway knows a new attempt is starting.
        """
        task.runtime_stage = ""
        task.runtime_stage_detail = None
        task.runtime_stage_ok = True
        try:
            await Task.filter(id=task.id).update(
                runtime_stage="", runtime_stage_detail=None, runtime_stage_ok=True
            )
        except Exception:  # noqa: BLE001
            logger.exception(
                "[user-platform] task {} runtime stage clear failed", task.id
            )

    @staticmethod
    async def _clear_runtime_stage_on_dead_turn(task_id) -> None:
        """看门狗判死轮次后的观感收口（2026-11-19）。

        死轮次不会再收到 ``agent_turn_completed`` 帧，runtime_stage 停在 running、
        status 停在 processing → 任务页/执行记录永久显示「进行中」。这里把
        runtime_stage 翻回 idle（条件更新只动 running，等价于「本轮结束、等待
        输入」），与正常轮次完成后的 sync_turn_runtime_stage 同口径。status 不动：
        会话本身活着，下一条消息照常投递。
        """
        try:
            await Task.filter(id=task_id, runtime_stage="running").update(
                runtime_stage="idle", runtime_stage_detail=None, runtime_stage_ok=True
            )
        except Exception:  # noqa: BLE001 — 观感修复不炸 watchdog
            logger.exception(
                "[user-platform] task {} dead-turn runtime_stage reset failed", task_id
            )

    # ── 失败重试（分类化 + 续 session 语义） ─────────────────────────────

    async def retry_failed_task(
        self,
        user_id: str,
        task_id: str,
        *,
        role: str | None = None,
        auto: bool = False,
    ) -> dict:
        """按失败分类重试一个已失败的任务（手动重试与 worker 自动重试共用入口）。

        判定链（读 ``config_snapshot``，行内不另加列）：
        - 未真正开跑（``workspace_state='dispatch_failed'``）→ 原会话行重置重派，
          与既有手动重试按钮语义一致，不投任何新消息；
        - 已开跑且失败（``status='error'``）：
          * ``poisoned``（上下文溢出/请求格式类）→ 续 session 必再死：清运行时句柄
            与 provider 线程绑定后**同工作目录重派新 session**，并把上一轮的失败
            原因 + 既有产物提示作为首条用户消息投进新会话；
          * 其余（transient / agent_error）→ **续原 session**：保留句柄与工作目录
            绑定重置重派（``_dispatch_persisted_task_runtime`` 对停掉的会话按同
            workspace/状态拉起，provider 会话上下文得以延续），失败原因作为一条
            用户消息投进会话（复用 send_task_message 的领取/投递机制）。

        自动重试（``auto=True``，TaskRuntimeWorker 调用）只接受 transient，并受
        ``AUTO_RETRY_MAX`` 上限约束；超限时把分类改写为 agent_error 并通知，等人工。
        手动重试不限次数，但每次都记日志（含分类与计数）。
        """
        # 归属校验：手动与自动共用同一条路（自动调用传任务属主的 user_id）。
        task = await self._owned_task_or_raise(user_id, task_id, role)
        fresh = await Task.get_or_none(id=task.id)
        if fresh is None or getattr(fresh, "deleted_at", None) is not None:
            raise ValueError("task_not_startable")
        snapshot = dict(fresh.config_snapshot or {}) if isinstance(fresh.config_snapshot, dict) else {}
        reason = str(snapshot.get("dispatch_error") or "").strip()
        category = str(snapshot.get("failure_class") or "").strip() or _classify_task_failure(reason)
        retry_count = int(snapshot.get("retry_count") or 0)
        auto_count = int(snapshot.get("auto_retry_count") or 0)
        if auto:
            # 自动重试边界：只自动 transient；上限超出转 agent_error（改写分类 +
            # 通知），下次扫描不再命中；手动重试不受此限。
            if category != _FAILURE_TRANSIENT:
                raise ValueError("retry_not_auto_eligible")
            # 上限按细码放宽（2026-11-23，照搬 multica）：provider_network 允许 3 次，
            # 其余沿用全局 AUTO_RETRY_MAX（默认 2）。
            _ceiling = AUTO_RETRY_MAX
            try:
                from .task_failure import retry_attempt_ceiling

                _ceiling = retry_attempt_ceiling(
                    str(snapshot.get("failure_code") or "").strip() or _refined_failure_code(reason),
                    AUTO_RETRY_MAX,
                )
            except Exception:  # noqa: BLE001
                pass
            if auto_count >= _ceiling:
                await self._exhaust_auto_retry(fresh, reason, auto_count)
                raise ValueError("retry_limit_reached")
        else:
            logger.info(
                "[user-platform] task {} manual retry #{} (class={} reason={})",
                fresh.id, retry_count + 1, category, reason[:200],
            )
        # retry_count 记总数（含手动，可观测）；auto_retry_count 只记自动次数（封顶依据）。
        snapshot["retry_count"] = retry_count + 1
        if auto:
            snapshot["auto_retry_count"] = auto_count + 1
            # 退避：按已发生的自动次数取档（60s → 300s → 900s）。本次重派若再失败，
            # worker 下轮按这个时间点才再次尝试，避免 15s 轮询硬打节点。
            snapshot["session_retry_at"] = (
                datetime.now(UTC)
                + timedelta(seconds=AUTO_RETRY_BACKOFF_SECONDS[min(auto_count, len(AUTO_RETRY_BACKOFF_SECONDS) - 1)])
            ).isoformat()
        await Task.filter(id=fresh.id).update(config_snapshot=snapshot)
        fresh.config_snapshot = snapshot

        never_ran = (fresh.workspace_state or "") == "dispatch_failed"
        if never_ran:
            # 未真正开跑：原会话行重置重派（现状语义，保持不变）。不投消息——
            # 会话里没有任何可续的内容。
            session_id = await self._dispatch_persisted_task_runtime(fresh)
            return {
                "retried": True,
                "mode": "redispatch",
                "task_id": str(fresh.id),
                "node_session_id": session_id,
                "failure_class": category,
            }

        if fresh.status != "error":
            # 未失败的会话没有可重试的内容：幂等退化成普通启动。
            session_id = await self._dispatch_persisted_task_runtime(fresh)
            return {
                "retried": False,
                "mode": "resume",
                "task_id": str(fresh.id),
                "node_session_id": session_id,
                "failure_class": category,
            }

        if category == _FAILURE_POISONED:
            mode = "fresh_session"
            # 续 session 会原样再死：清运行时句柄 + provider 线程绑定，同一工作目录
            # 重派全新 session（workspace_key/issue 绑定不动，产物保留）。
            try:
                from db import PostgresClient

                await PostgresClient.clear_task_provider_thread(str(fresh.id))
            except Exception:  # noqa: BLE001 — 绑定清不掉只影响上下文延续，不挡重试
                logger.warning("[user-platform] task {} provider thread clear failed", fresh.id)
            await Task.filter(id=fresh.id, status="error").update(node_session_id=None)
            fresh.node_session_id = None
            notice = (
                f"上一轮会话失败，已在本工作目录的新会话中继续。\n"
                f"失败原因：{reason or '未知'}\n"
                "该错误属于「续会话会重复出现」的类别（上下文溢出/请求格式），"
                "请基于工作目录中的既有产物继续完成任务。"
            )
        else:
            mode = "resume"
            # transient / agent_error：续原 session。不清句柄——对停掉的会话
            # StartSessionRuntime 按同 workspace/状态拉起，provider 上下文延续。
            notice = (
                f"上一轮运行失败，会话已恢复，请从中断处继续。\n"
                f"失败原因：{reason or '未知'}\n"
                "工作目录中的既有产物仍然有效。"
            )
        await self._clear_runtime_stage(fresh)
        # send_task_message 内部完成 恢复/重派 → 落用户输入行 → 领取 → 投递 全链，
        # 失败原因由此作为一条真正的用户消息进入会话（幂等键新造，不会撞旧轮次）。
        try:
            await self.send_task_message(
                str(fresh.user_id), str(fresh.id), notice,
                client_message_id=str(uuid.uuid4()), role=role,
            )
        except Exception as exc:  # noqa: BLE001 — 投递失败不回滚重派本身
            logger.warning(
                "[user-platform] task {} retry notice delivery failed: {}", fresh.id, exc
            )
        return {
            "retried": True,
            "mode": mode,
            "task_id": str(fresh.id),
            "failure_class": category,
        }

    async def _exhaust_auto_retry(self, task: Task, reason: str, auto_count: int) -> None:
        """自动重试次数用尽：分类改写为 agent_error、全部非终态行收敛为 error
        并通知一次，等人工处理。

        幂等：快照里落 ``auto_retry_exhausted=True`` 标记；已标记的行直接
        return——不发通知、不改状态、不写库。没有这个标记时，processing 行
        （运行期失败的会话行）不会被收敛成终态，worker 的
        ``status__in=['pending','processing']`` 扫描每轮都会把它重新捡起 →
        探活旧句柄失败 → 再次走到这里 → 每次都重发同一条「自动重试用尽」
        通知（生产曾出现同一任务 32 条通知）。

        标记后把所有非终态行收敛：
        * pending（dispatch_failed 现场）→ 走现有 ``_mark_dispatch_failed``；
        * processing 及其它非终态（非 finished/error）→ 条件 UPDATE
          ``status='error'`` + 状态轨迹（reason 说明交给人工）；
        * error 行不动（本就终态， ``_recover_failed_sessions`` 按
          agent_error 分类自然跳过）。

        通知走 task.ended 通道（severity=warn），只在首次标记时发。
        全程 best-effort：通知失败不影响收敛。
        """
        snapshot = dict(task.config_snapshot or {}) if isinstance(task.config_snapshot, dict) else {}
        if snapshot.get("auto_retry_exhausted"):
            # 已收敛过的行：幂等静默。可能只剩一条通知，不再重复。
            logger.debug(
                "[user-platform] task {} auto retry already exhausted; skipping re-finalize",
                task.id,
            )
            return
        snapshot["failure_class"] = _FAILURE_AGENT
        snapshot["auto_retry_exhausted"] = True
        snapshot.pop("session_retry_at", None)
        snapshot.pop("dispatch_retry_at", None)
        msg = (
            f"自动重试 {auto_count} 次后仍失败，已转人工处理：{(reason or '未知')[:800]}"
        )[:1000]
        snapshot["dispatch_error"] = msg
        task.config_snapshot = snapshot
        try:
            await Task.filter(id=task.id).update(config_snapshot=snapshot)
        except Exception:  # noqa: BLE001
            logger.exception("[user-platform] task {} retry exhaust persist failed", task.id)
        if (task.status or "") == "pending":
            # dispatch_failed 的 pending 行必须落成 error，否则 worker 下一轮
            # 仍会把它当成可重派任务捡起来（分类只是元数据，扫描按 status）。
            # 显式传 agent_error：终态文案里的「暂不可用」不能把分类又改回 transient。
            await self._mark_dispatch_failed(
                task, msg, terminal=True, failure_class=_FAILURE_AGENT
            )
        elif (task.status or "") not in ("finished", "error"):
            # 运行期失败的 processing 行（以及任何其它非终态）：条件 UPDATE 收敛
            # 成 error。条件写法防并发竞态——另一进程刚终态化就不重复动。
            status_prev = task.status or ""
            updated = await Task.filter(
                id=task.id, status__not_in=("finished", "error")
            ).update(status="error", updated_at=datetime.now(UTC))
            if updated:
                task.status = "error"
                await self._record_status_transition(
                    task.id, "status", "error", frm=status_prev,
                    reason="auto retry exhausted, handed to human",
                )
        logger.warning(
            "[user-platform] task {} auto retry exhausted ({} attempts), handing to human",
            task.id, auto_count,
        )
        try:
            from .notify_core import emit_notification_background

            emit_notification_background(
                "task.ended",
                params={
                    "task_id": str(task.id),
                    "task": task.title or (task.content or "")[:80],
                    "status": "error",
                    "provider": task.provider,
                },
                owner_type="user",
                owner_id=str(task.user_id),
                severity="warn",
                kind="task",
                source="task_service",
                message=(
                    f"任务「{task.title or (task.content or '')[:40]}」自动重试 "
                    f"{auto_count} 次后仍失败，需要人工处理"
                ),
            )
        except Exception:  # noqa: BLE001 — 通知失败不影响收敛
            logger.exception("[user-platform] task {} retry exhaust notify failed", task.id)

    async def _dispatch_persisted_task_runtime(self, task: Task) -> str:
        """Dispatch a storage-state task without replaying its stored content.

        Creation intentionally persists the task before talking to the node. If
        the control plane is unavailable at that moment, the same row can be
        started later by this helper. Session ids are task ids, and dispatch is
        serialized per task; the conditional update also prevents an older
        request from overwriting a session persisted by another API process.
        """
        lock = self._runtime_dispatch_lock(task.id)
        async with lock:
            current = await Task.get_or_none(id=task.id)
            if current is None:
                raise ValueError("task_not_found")
            existing = (current.node_session_id or "").strip()
            if existing:
                # The DB handle outlives the control plane's session binding: a
                # node restart tears the binding down, but the Task row still
                # points at the dead handle. Trusting it makes start / first
                # message return a phantom session that 404s on the first send.
                # Probe the binding before short-circuiting:
                # - NOT_FOUND: the binding row is gone (node deleted / cascade).
                # - ok=False ack: the binding row still exists but the node
                #   cannot place the session (node restarted and lost its
                #   in-memory session map). The control plane answers HTTP 200
                #   with a not-ok ack rather than raising, so the absence must be
                #   detected from the ack body, not from an exception.
                # Both mean the handle is stale: clear it and re-dispatch.
                # UNAVAILABLE means the node is offline (handle still valid, 503).
                client = get_local_node_client()
                if not client.enabled:
                    raise ValueError("node_server_unavailable")
                stale_handle = False
                try:
                    probe_ack = await client.start_node_session_runtime(existing)
                except NodeServerUnavailable as exc:
                    # Control plane unreachable while probing an existing handle:
                    # transport raises NodeServerUnavailable, not RPCError, so the
                    # ``except RPCError`` arm below would let it escape — surfacing
                    # as a 500 with no reason. Map to the same retryable state.
                    raise ValueError("node_server_unavailable") from exc
                except RPCError as exc:
                    if exc.code == Code.UNAVAILABLE:
                        raise ValueError("node_server_unavailable") from exc
                    if exc.code != Code.NOT_FOUND:
                        raise
                    stale_handle = True
                    logger.info(
                        "[user-platform] task {} handle {} stale (binding gone); re-dispatching",
                        current.id, existing,
                    )
                else:
                    # ``ok=false`` is the proto3 bool default, so Connect JSON
                    # (json_format.MessageToDict, omitting zero-value fields)
                    # serializes a not-ok ack as ``{"error": ...}`` with NO ``ok``
                    # key. A ``is False`` check never fires on that body, the dead
                    # handle is trusted as healthy, and the next turn is sent to a
                    # session the node already dropped ("session input dropped:
                    # unknown session") — the message row sticks at ``dispatching``,
                    # the task at ``processing``, and the page spins "generating"
                    # forever. Treat anything that is not an explicit ``ok=true``
                    # as stale: the non-default ``true`` is always present on the
                    # wire, so a live ack still short-circuits here.
                    if isinstance(probe_ack, dict) and probe_ack.get("ok") is not True:
                        stale_handle = True
                        logger.info(
                            "[user-platform] task {} handle {} stale (node ack not ok: {}); re-dispatching",
                            current.id, existing,
                            (probe_ack.get("error") or "").strip() or "node reported failure",
                        )
                if stale_handle:
                    await Task.filter(
                        id=current.id, node_session_id=existing
                    ).update(node_session_id=None)
                    current.node_session_id = None
                    task.node_session_id = None
                else:
                    # StartSessionRuntime is idempotent for an already-running
                    # session and restarts a stopped one. A previous result/stop
                    # disabled the task principal, so re-enable it before the
                    # next message enters the runtime.
                    await self._enable_task_mcp_principal(current)
                    # Same closed loop for the task child key: finished/error
                    # parked it; resume before _deliver_turn re-reads the row
                    # and pushes a fresh LLM config, or the next turn
                    # authenticates with a disabled key.
                    await self._resume_task_api_key(current)
                    return existing
            # 生命周期边界只有「删除」：任务行存在即允许（重新）派发 runtime。
            # 过去这里白名单 pending/processing/error——finished（上一段 runtime
            # 正常退出/取消后进程退出的误标）/stopped（用户手动停止）的任务被
            # 永久锁死，与「发送消息即恢复」的产品语义冲突。结果记录
            # （completed_at/错误原因）保留在行上，下一条消息成功投递后状态自然
            # 回到 processing。软删行（deleted_at 非空的历史遗留）不可恢复。
            if getattr(current, "deleted_at", None) is not None:
                raise ValueError("task_not_startable")
            is_retry = current.status == "error" and current.workspace_state == "dispatch_failed"

            node_id = (current.node_id or "").strip()
            if not node_id:
                raise ValueError("node_required")
            if await nodes_service.user_can_use_node(str(current.user_id), node_id) is None:
                raise ValueError("node_forbidden")
            config_snapshot = current.config_snapshot if isinstance(current.config_snapshot, dict) else {}
            await self._require_system_env_allowed(node_id, config_snapshot.get("env_mode"))

            client = get_local_node_client()
            if not client.enabled:
                raise ValueError("node_server_unavailable")
            from db import PostgresClient

            # 无 Key 的采用任务（外部会话用它自己的登录态跑，见 create_task 的
            # _allow_keyless_dispatch）也要能懒派发：只在「本来有 Key」时才强制它
            # 仍可用——有 Key 却失效是真错误；从来没有 Key 是采用形态，不构建 llm，
            # 节点用编辑器自己的登录态。
            key_row = None
            if current.api_key_id:
                # Resume before the availability check rejects a parked key:
                # finished/error disabled it, and a retried error task reaches here
                # through start / first-message / the recovery worker.
                await self._resume_task_api_key(current)
                key_row = await PostgresClient.get_api_key_by_id(int(current.api_key_id))
                if not key_row or key_row.get("disabled") or not key_row.get("key"):
                    raise ValueError("task_api_key_unavailable")

            binding = await ProjectTask.filter(task_id=current.id).order_by("created_at").first()
            model_id = ""
            if binding and binding.model_id and binding.model_id.int:
                model_id = str(binding.model_id)
            # 策略归环境：重派发前把环境的 MCP 行重新投影成 service grants（保留
            # param 行）。必须早于下面的 _principal_mcp_specs 读取，否则恢复的任务
            # 会带旧快照。无环境（评审/隔离/历史）跳过，保留 create 时写入的 grants。
            await self._ensure_task_mcp_principal(current)
            await self._sync_task_mcp_service_grants_from_env(current)
            req: dict[str, Any] = {
                "provider": current.provider,
                "cli_name": (binding.cli_name if binding else "") or current.provider,
                "mode": current.mode or "",
                "model_id": model_id,
                "models": list(current.models_snapshot or []),
                "extra": {
                    **({"project_id": str(binding.project_id)} if binding and binding.project_id else {}),
                    **({"issue_id": str(binding.issue_id)} if binding and binding.issue_id else {}),
                },
                "repo": {
                    "repo_url": binding.repo_url if binding else "",
                    "branch_mode": "existing" if binding and binding.branch else "default",
                    "branch": binding.branch if binding else "",
                },
                # 资源归环境：恢复派发不再从任务列带技能/插件（skill_config 列已
                # 退役）——环境安装的资源由 _sync_environment_for_dispatch 补装到
                # 节点，session 只带 active_* 子集与 MCP grants 投影。评审的 OCR
                # 技能走 _session_skills 内部键（create 时直传），列里从来没有。
                "_session_mcps": await self._principal_mcp_specs(current),
            }
            if key_row is not None:
                req["_session_llm"] = await self._task_llm_config(
                    req, current, str(key_row["key"])
                )
            # 采用任务（外部会话「同步为任务」）的重派发：把「续接原编辑器会话」的
            # 提示补回来。这个 tag 不落 config_snapshot（只在建任务当场的派发里有效），
            # 所以采用免派发后，首条消息的懒派发必须从这里重建——否则节点会开一个
            # 全新会话，原上下文丢失。workspace_mode 由下面的
            # _apply_environment_workspace 从环境行补，无需在此重复。
            _attach_resume_tag(req, current)
            # 诊断日志：恢复派发的模型值全貌（快照/激活/session.model/llm.model）。
            # 线上"任务跑错模型"或"停止后重发 403"先看这条：DB 里的值此刻是什么。
            _llm = req["_session_llm"] if isinstance(req["_session_llm"], dict) else {}
            logger.info(
                "[user-platform] task-model redispatch task={} provider={} node={} "
                "models_snapshot={} binding.model_id={} session.model_id='{}' "
                "session.model='{}' llm.model='{}' bound_thread='{}'",
                current.id, current.provider, node_id,
                list(current.models_snapshot or []) if isinstance(current.models_snapshot, list) else [],
                model_id, req.get("model_id") or "", str(current.models_snapshot[0]) if isinstance(current.models_snapshot, list) and current.models_snapshot else "",
                str(_llm.get("model") or ""),
                str(getattr(current, "provider_thread_id", None) or "") or "<unbound>",
            )

            try:
                await self._rewrite_repo_for_git_proxy(req, current)
                # Re-dispatch must apply the same environment-workspace rewrite as the
                # first dispatch — without it, a re-dispatched worktree task falls
                # back to a per-task clone, defeating the shared-checkout point.
                await self._apply_environment_workspace(req, current)
                # 与首次派发同款：重派发也要先把环境上待同步的资源补装，否则恢复
                # 的任务会在缺能力的环境里继续跑。
                await self._sync_environment_for_dispatch(current)
                session = await self._build_session(req, current)
                assoc_env = await self._build_association_env(req, current)
                if assoc_env:
                    session["env"] = assoc_env
                await self._attach_issue_workflow_mcp(current, req, session)
                # 恢复派发会重启 runtime：finalize/stop 曾禁用过 principal，这里
                # 重新启用，否则恢复后的任务 MCP 授权全部失效。grants 的环境投影在
                # req 构造前已完成（见上方 _sync_task_mcp_service_grants_from_env）。
                await self._enable_task_mcp_principal(current)
                response = await client.dispatch_session(node_id, session)
                if response.get("accepted") is not True:
                    raise RuntimeError(response.get("error") or "node rejected session")
                session_id = str(
                    response.get("sessionId") or response.get("session_id") or ""
                ).strip()
                if not session_id:
                    raise RuntimeError("node did not return a session id")
            except NodeServerUnavailable as exc:
                await self._disable_task_mcp_principal(current)
                await self._mark_dispatch_failed(
                    current, str(exc) or "节点控制面暂不可用",
                    failure_class=_FAILURE_TRANSIENT,
                )
                raise ValueError("node_server_unavailable") from exc
            except RPCError as exc:
                # Mirror create_task: node offline / transport-down is retryable
                # (pending); a permanent RPC rejection terminalizes so the
                # recovery worker doesn't loop on it forever.
                # DEADLINE_EXCEEDED（探活/配置帧 30s ack 超时）2026-11-21 改判：
                # 它的常态成因是节点半开死连接/升级重启窗口——典型的瞬态。旧逻辑
                # 只豁免 UNAVAILABLE，把 30s 超时判成 terminal（error+cancel 首
                # 条消息），节点慢 30 秒即可永久取消用户消息。归入 retryable，
                # 与 UNAVAILABLE 同等对待（挂起等待，worker 不烧预算）。
                retryable = exc.code in (Code.UNAVAILABLE, Code.DEADLINE_EXCEEDED)
                logger.info(
                    "[user-platform] task {} delayed dispatch {} (code={}): {}",
                    current.id, "deferred" if retryable else "rejected", exc.code, exc,
                )
                await self._disable_task_mcp_principal(current)
                await self._mark_dispatch_failed(
                    current,
                    self._dispatch_rpc_error_message(exc),
                    terminal=not retryable,
                    failure_class=_FAILURE_TRANSIENT if retryable else _FAILURE_AGENT,
                )
                raise ValueError("node_server_unavailable" if retryable else "runtime_dispatch_failed") from exc
            except Exception as exc:
                logger.exception(
                    "[user-platform] task {} delayed dispatch failed", current.id
                )
                await self._disable_task_mcp_principal(current)
                await self._mark_dispatch_failed(current, str(exc) or "派发异常", terminal=True)
                raise ValueError("runtime_dispatch_failed") from exc

            cleared = await self._clear_dispatch_failed(current)
            # 清掉节点等待戳：重派成功即恢复，worker 下轮不再按等待跳过。
            cleared.pop("node_wait_until", None)
            # 挂起可见性闭环（2026-11-21）：等待期间落过「节点离线等待」系统
            # 评论的，这里补一条「已恢复」，用户看得到从挂起到恢复的全过程，
            # 而不是一个默默重新跑起来的东西。best-effort。
            try:
                # 2026-11-23：改落 activity + key 用会话绑定的 issue_id（任务 id）。
                # 旧代码用会话 id 当 task_id 写评论，任务动态流永远查不到（死行）。
                _issue_id = getattr(current, "issue_id", None)
                if _issue_id:
                    from .models_collab import TaskActivity as _WA
                    from .service_task_activity import record_activity as _record_activity

                    waited = await _WA.filter(
                        task_id=_issue_id, action="node_wait"
                    ).order_by("-created_at").first()
                    recovered = await _WA.filter(
                        task_id=_issue_id, action="node_recovered"
                    ).order_by("-created_at").first()
                    if waited is not None and (
                        recovered is None or recovered.created_at < waited.created_at
                    ):
                        await _record_activity(
                            task_id=_issue_id,
                            action="node_recovered",
                            actor_type="system",
                            actor_id="task-node-wait",
                            details={"reason": "节点已重新在线，执行环境重建完成，在途消息重新投递"},
                        )
            except Exception:  # noqa: BLE001 — 动态是增值路径
                logger.debug("[user-platform] node recovered activity for {} skipped", current.id)
            updated = await Task.filter(
                id=current.id, node_session_id__isnull=True
            ).update(
                node_session_id=session_id,
                workspace_state="ready",
                # This path pushes no first turn — it re-dispatches a stored task
                # so the runtime comes back up and waits for input. Writing
                # ``processing`` here claimed the agent was working when nothing
                # had been asked of it yet; keep it ``pending`` and let the first
                # message move it (see create_task's pushed_first_turn).
                status="pending",
                config_snapshot=cleared,
                # A previous attempt may have left a failed step on the row. Reset
                # it, or the page would keep reporting "卡在检查运行环境" for a
                # session that is being brought up again right now; the node
                # re-reports its stages as it goes.
                runtime_stage="",
                runtime_stage_detail=None,
                runtime_stage_ok=True,
            )
            if not updated:
                winner = await Task.get_or_none(id=current.id)
                winner_session_id = ((winner.node_session_id if winner else None) or "").strip()
                if winner_session_id:
                    return winner_session_id
                raise ValueError("runtime_dispatch_conflict")

            task.node_session_id = session_id
            task.workspace_state = "ready"
            task.status = "pending"
            task.runtime_stage = ""
            task.runtime_stage_detail = None
            task.runtime_stage_ok = True
            return session_id

    async def start_task_runtime(
        self, user_id: str, task_id: str, *, role: str | None = None
    ) -> dict:
        """Start a task; a failed session routes through the classified retry path.

        未失败的任务保持旧的「直接派发」幂等语义；``status='error'`` 的任务（详情页
        「重试」按钮就是打这个端点）改走 ：meth:`retry_failed_task`——按失败分类
        决定续原 session 还是同工作目录新开 session，并投递失败原因。
        """
        task = await self._owned_task_or_raise(user_id, task_id, role)
        if (task.status or "") == "error":
            result = await self.retry_failed_task(user_id, task_id, role=role)
            return {
                "started": True,
                "retried": result.get("retried", True),
                "retry_mode": result.get("mode"),
                "task_id": str(task.id),
                "node_session_id": result.get("node_session_id"),
            }
        session_id = await self._dispatch_persisted_task_runtime(task)
        return {
            "started": True,
            "task_id": str(task.id),
            "node_session_id": session_id,
        }

    async def _attach_issue_workflow_mcp(self, task: Task, req: dict, session: dict) -> None:
        """Attach the session-scoped issue workflow MCP to issue-backed tasks.

        The identity token is bound to exactly this task id. The MCP plugin
        derives ProjectTask.issue_id server-side; no issue id is supplied by the
        agent, preventing cross-issue writes.
        """
        issue_id = _maybe_uuid((req.get("extra") or {}).get("issue_id"))
        if issue_id is None:
            return
        try:
            import builtin_tool_store
            from . import config

            # task identity token：网关 identity 分支按 target_type='task' 反查
            # Task.mcp_user_id → principal 判权，替代拿 "agent" 类型装 task id
            # 的旧 hack。注意：sse_gateway 的 issue-workflow 特判目前只放行
            # ("agent","node")，task 类型需网关侧同步放行（另一条线，串行做）。
            _row, token = await builtin_tool_store.issue_token(
                "task", str(task.id), display_token=False
            )
        except Exception:
            logger.exception("[user-platform] issue-workflow token issuance failed")
            return
        # 节点自拼形态：url 只发相对路径，节点拿服务端 hello 通告的网关 origin
        # 自己拼绝对地址（task_service 不再依赖 gateway_public_url 配置）。
        # 旧注释里「settings.server_url 笔误」的问题随之消亡——base 参数整体不传。
        entry = {
            "name": "issue-workflow",
            "type": "sse",
            "url": f"/mcp/issue-workflow/sse?token={token}",
        }
        # Keep per-task servers outside the user-managed base config. A later
        # resource PATCH merges this overlay back before resync, so it cannot
        # accidentally remove the issue-scoped capability.
        task.mcp_overlay_json = _merge_mcp_config(task.mcp_overlay_json, [entry])
        await task.save(update_fields=["mcp_overlay_json", "updated_at"])
        session["mcps"] = _merge_mcp_config(session.get("mcps"), task.mcp_overlay_json)

    async def _owned_task(self, user_id: str, task_id: str, role: str | None) -> Task | None:
        try:
            tid = uuid.UUID(task_id)
        except (ValueError, TypeError):
            return None
        task = await Task.get_or_none(id=tid)
        if task is None:
            return None
        if not self._is_privileged(role) and str(task.user_id) != str(user_id):
            # 工作任务的执行会话（Run）可能挂在**智能体/小队 owner** 名下：小队
            # 队长唤起用 leader agent 的 user_id 建会话，@提及用发起人，两者都可能
            # 与工作任务 owner 不同。这类会话是该工作任务（issue）的执行记录，工作
            # 任务 owner 必须能读：否则任务详情页执行记录的标题退化成截断 id、
            # 目录/终端全 404（2026-11-15 实测的「not found」）。
            # 放行条件严格限定：会话确实挂了 issue_id，且该 WorkTask 归申请人所有。
            if task.issue_id is not None:
                try:
                    from .models_work_task import WorkTask

                    issue = await WorkTask.get_or_none(
                        id=task.issue_id, user_id=uuid.UUID(str(user_id))
                    )
                    if issue is not None:
                        return task
                except Exception:  # noqa: BLE001 — 反查失败按无权处理
                    return None
            return None
        return task

    async def _ensure_task_mcp_principal(self, task: Task) -> None:
        """已退役（2026-11-21，用户定案）：任务不再持有 MCP 身份。

        任务 MCP 授权一律复用所属 agent 的 principal + agent token（见
        ``_principal_mcp_specs``）。task principal（usage_type='task'）是历史
        包袱：grants 恒空、与 agent principal 两线打架（wire specs 用 agent 的
        授权、identity token 用 task 的空身份 → 看得见工具全 403，TASK-020
        实证）。本方法保留签名（20+ 调用点免改），body 为 no-op；
        ``Task.mcp_user_id`` 存量行不再被创建/启用/禁用/删除，待统一清理。
        """
        return

    async def _resolve_agent_principal_id(self, task: Task) -> int | None:
        """任务所属 agent 的 MCP principal id（无 agent → None）。

        2026-11-21 身份口径定案（用户定案）：**服务端内部一律 agent_id**，
        env_id 仅作节点协议兼容（磁盘目录 envs/<env_id>/，下发节点的字段名
        不变）。定位顺序：
        ① 行上正查列 ``agent_id``（新派发恒有）；
        ② 快照键 ``config_snapshot.agent_id``（去重指纹同源，历史派发已带）；
        ③ 兜底 ``config_snapshot.env_id`` 反查（最老的历史行），命中即回填①②。
        无 agent 的会话（评审/隔离/历史）返回 None，调用方按 None 跳过。
        Best-effort：查询失败返回 None，不炸派发。
        """
        from db import PostgresClient

        if not PostgresClient.pool:
            return None
        # ① 正查列
        aid = getattr(task, "agent_id", None)
        # ② 快照键（便携副本）
        cfg = task.config_snapshot if isinstance(task.config_snapshot, dict) else {}
        if not (aid and str(aid).strip().isdigit()):
            snap_aid = cfg.get("agent_id")
            aid = int(snap_aid) if str(snap_aid or "").strip().isdigit() else None
        if aid and str(aid).strip().isdigit():
            try:
                async with PostgresClient.pool.acquire() as conn:
                    row = await conn.fetchrow(
                        "SELECT mcp_user_id FROM agents WHERE id=$1 AND mcp_user_id IS NOT NULL LIMIT 1",
                        int(aid),
                    )
                if row and row.get("mcp_user_id"):
                    # 回填正查列（幂等）：老快照行补上列，后续全走①。
                    if getattr(task, "agent_id", None) != int(aid):
                        try:
                            await Task.filter(id=task.id, agent_id__isnull=True).update(agent_id=int(aid))
                            task.agent_id = int(aid)
                        except Exception:
                            logger.debug("[user-platform] task {} agent_id backfill skipped", task.id, exc_info=True)
                    return int(row["mcp_user_id"])
                return None
            except Exception:
                logger.exception("[user-platform] task {} agent principal resolve failed", task.id)
                return None
        # ③ 兜底：env_id 反查（最老历史行），命中即回填正查列。
        env_uuid = _maybe_uuid(str(cfg.get("env_id") or "").strip())
        if env_uuid is None:
            return None
        try:
            async with PostgresClient.pool.acquire() as conn:
                row = await conn.fetchrow(
                    "SELECT id, mcp_user_id FROM agents WHERE env_id=$1 AND mcp_user_id IS NOT NULL LIMIT 1",
                    env_uuid,
                )
            if row is None or not row.get("mcp_user_id"):
                return None
            agent_id = int(row["id"])
            try:
                await Task.filter(id=task.id, agent_id__isnull=True).update(agent_id=agent_id)
                task.agent_id = agent_id
            except Exception:
                logger.debug("[user-platform] task {} agent_id backfill skipped", task.id, exc_info=True)
            return int(row["mcp_user_id"])
        except Exception:
            logger.exception("[user-platform] task {} agent principal resolve failed", task.id)
            return None

    async def _principal_mcp_specs(self, task: Task) -> list[dict]:
        """Derive the node-side MCP specs from the task principal's grants.

        Phase 3 单一真相源：读 principal 的 service grants（mcp_grants 的
        ``grant_key='service'`` 行），每个授权服务按 kind 走
        ``resource_reference_service._mcp_service_wire_spec``——非 stdio（builtin/
        custom/sse/node_hosted）产出网关代理 url + task identity token，上游
        密钥不下发；stdio 保留 command/args/env_template 由节点本地 spawn。
        param grants（cdp_client_id 等实例绑定）不在此展开：网关在请求时按
        token → principal → param grant 收窄实例范围。

        task identity token 每次派发现签（display_token=False，长时效语义）；
        吊销靠 principal 禁用（_disable_task_mcp_principal / _enable_task_mcp_principal
        生命周期闭环），不吊单个 token。Best-effort：单条服务推导失败只丢该条，
        不影响其余 MCP 与派发本身。

        统一智能体（任务=会话）后：**任务不再有自己的 principal 与 token**——能力
        勾选发生在智能体上，任务只是会话，直接复用所属 agent 的 principal（grants
        真相源）与 agent 身份 token（一张/agent，长期有效，按 env_id 反查 agent）。
        仅当任务不属于任何 agent（如采用外部编辑器会话的历史 task principal）时，
        才退回 task principal + 现签 task token 的旧路径。
        """
        import mcp_plugin_store

        # 2026-11-21 简化（用户定案）：任务不再持有 MCP 身份。统一智能体后任务
        # 只是会话，授权一律复用所属 agent 的 principal + agent token——task
        # principal（usage_type='task'，grants 恒空的历史包袱）退役：
        # * 判权口径唯一（agent principal），不再存在「wire specs 走 agent、
        #   identity token 走 task」两线打架（TASK-020 全 MCP 403 实证）；
        # * agent token 一张/agent 长期有效，不再按派发轮换——轮换会废止
        #   在途 runtime 手里的明文（自废式 403 的根因）；
        # * issue-workflow 例外保留 task token：它不判服务授权（网关特发放行），
        #   target=task uuid 是插件侧的范围收窄（防跨任务写），不是授权。
        # 2026-11-22 修：反查支持双形态 env 引用（agent-<id> 新目录标识 / 旧 env
        # uuid）——昨天值切换时这里漏改，快照 env_id 已是 agent-N，_maybe_uuid
        # 解析为 None → agent_row 恒 None → 0 spec（TASK-001 补做轮实证）。
        # 现统一走 resolver 的三级定位（列 agent_id → 快照 agent_id → env 反查），
        # 再取 agents 整行。
        cfg = task.config_snapshot if isinstance(task.config_snapshot, dict) else {}
        agent_row: dict | None = None
        aid = getattr(task, "agent_id", None)
        if not (aid and str(aid).strip().isdigit()):
            snap_aid = cfg.get("agent_id")
            aid = int(snap_aid) if str(snap_aid or "").strip().isdigit() else None
        env_ref = str(cfg.get("env_id") or "").strip()
        try:
            from db import PostgresClient
            if PostgresClient.pool:
                async with PostgresClient.pool.acquire() as conn:
                    if aid and str(aid).strip().isdigit():
                        row = await conn.fetchrow(
                            "SELECT id, mcp_user_id FROM agents WHERE id=$1 AND mcp_user_id IS NOT NULL LIMIT 1",
                            int(aid),
                        )
                    elif env_ref.startswith("agent-") and env_ref[6:].isdigit():
                        row = await conn.fetchrow(
                            "SELECT id, mcp_user_id FROM agents WHERE id=$1 AND mcp_user_id IS NOT NULL LIMIT 1",
                            int(env_ref[6:]),
                        )
                    else:
                        env_uuid = _maybe_uuid(env_ref)
                        row = (
                            await conn.fetchrow(
                                "SELECT id, mcp_user_id FROM agents WHERE env_id=$1 LIMIT 1", env_uuid,
                            )
                            if env_uuid is not None
                            else None
                        )
                    if row and row.get("mcp_user_id"):
                        agent_row = dict(row)
        except Exception:
            logger.exception(
                "[user-platform] task {} agent-by-env read failed", task.id
            )

        if agent_row is not None and agent_row.get("mcp_user_id"):
            principal_id = int(agent_row["mcp_user_id"])
            token_target = ("agent", str(agent_row["id"]))
        else:
            # 无 agent（评审/隔离/历史任务）：没有可复用的授权身份，不下发网关
            # 代理型 MCP——过去这里会退回空的 task principal，八服务全 403
            # 「看得见调不动」。stdio 型（节点本地 spawn，不走网关判权）不受影响。
            logger.warning(
                "[user-platform] task {} has no agent principal to reuse; "
                "gateway-proxied MCP services skipped (stdio unaffected)",
                task.id,
            )
            principal_id = None
            token_target = None

        if principal_id is None:
            return []

        try:
            service_ids = await mcp_plugin_store.list_services_for_mcp_user(int(principal_id))
        except Exception:
            logger.exception(
                "[user-platform] task {} principal service grants read failed", task.id
            )
            return []
        # 记忆是平台基础能力，派发侧恒含（与内置 agent 的运行时强制注入同口径）：
        # 即使 agent principal 没被勾 memory grant，也把 memory 服务补进下发集。
        try:
            mem_svc = await mcp_plugin_store.get_service_by_name("memory")
            if mem_svc and mem_svc.get("enabled") and int(mem_svc["id"]) not in service_ids:
                service_ids = [*service_ids, int(mem_svc["id"])]
        except Exception:
            logger.warning("[user-platform] mandatory memory service lookup failed task={}", task.id)
        # 任务协作三件套（worktask/collab/squad）同样恒挂（2026-11-15 A/B 档）：
        # 任务会话内读任务/发评论/看小队是协作前提，不是可选资源——没有它们
        # 队长读不了任务、发不了动态、派不了子任务（实测卡死路径）。写权限
        # 边界不在这里做：agent identity token 解析出的 owner 与任务 owner
        # 一致才能过 service 层的 owner 过滤（跨任务写天然被拦），方法面
        # 白名单（worktask._ALLOW / collab._ALLOW / squad._ALLOW）已收口。
        # 用户不勾也能用——任务协作是基础设施，不进环境资源勾选框。
        _core_service_ids: list[int] = []
        _core_service_names: list[str] = []
        for _core_name in ("worktask", "collab", "squad"):
            try:
                core_svc = await mcp_plugin_store.get_service_by_name(_core_name)
                if core_svc and core_svc.get("enabled"):
                    _core_service_ids.append(int(core_svc["id"]))
                    _core_service_names.append(str(core_svc.get("name") or _core_name))
                    if int(core_svc["id"]) not in service_ids:
                        service_ids = [*service_ids, int(core_svc["id"])]
            except Exception:
                logger.warning("[user-platform] mandatory task-core service '{}' lookup failed task={}", _core_name, task.id)
        # A 档（只读）随 service 行自动放行；B 档（写）需要方法级 tool_kind 行
        # （sse_gateway._tool_grant_allowed：write/execute 必须有 '<svc>:<kind>'
        # 授权，否则 tools/call 直接 permission_denied）。恒挂补 write 行——
        # 智能体要发评论/流转任务/建子任务；owner 隔离在 service 层兜底，这里
        # 放的是方法面不是对象面。幂等 upsert（ON CONFLICT DO NOTHING），
        # 绝不动用户已勾的行（set_principal_grants 是全量替换，不能在这用）。
        if _core_service_ids:
            try:
                from db import PostgresClient

                if PostgresClient.pool:
                    async with PostgresClient.pool.acquire() as conn:
                        await conn.executemany(
                            "INSERT INTO mcp_grants(principal_id, grant_key, grant_value) "
                            "VALUES($1, $2, $3) ON CONFLICT DO NOTHING",
                            [
                                (int(principal_id), "tool_kind", f"{_name}:write")
                                for _name in _core_service_names
                            ],
                        )
            except Exception:
                logger.warning("[user-platform] task {} tool_kind grant upsert failed", task.id)
        if not service_ids:
            return []
        from . import config
        from .resource_reference_service import _mcp_service_wire_spec, mcp_service_is_stdio

        # 节点自拼形态：默认（gateway_public_url 未显式配置非回环值）spec url
        # 只发相对路径，节点用服务端 hello 通告的网关 origin 拼绝对地址——远程
        # 节点不再拿到永远连不上的 127.0.0.1。管理员显式配置了对外网关地址的
        # 部署保持绝对 URL 旧形态（他们明说了网关在哪）。
        base = ""
        explicit_origin = config._explicit_gateway_origin()
        if explicit_origin:
            from urllib.parse import urlparse

            if not config._is_loopback_host(urlparse(explicit_origin).hostname):
                base = explicit_origin
        specs: list[dict] = []
        identity_token: str | None = None
        for service_id in service_ids:
            try:
                service = await mcp_plugin_store.get_service(int(service_id))
            except Exception:
                logger.exception(
                    "[user-platform] task {} granted service {} read failed",
                    task.id, service_id,
                )
                continue
            if not service or not service.get("enabled"):
                continue
            if mcp_service_is_stdio(service):
                specs.append(_mcp_service_wire_spec(service))
                continue
            if identity_token is None:
                try:
                    # 2026-11-21 终局简化（用户定案）：agent 的 MCP token 在
                    # principal 创建时签一次、明文落 mcp_users.token 列，之后
                    # **恒定不变**——派发直接读明文拼 spec。废除
                    # builtin_tool_tokens 现签/rotate/stale 清理三件套：
                    # * token 是平台自管的服务间凭据，明文只服务端内部读
                    #   （DTO/_select_columns 永不回显）；
                    # * token 恒定 = 在途 runtime 手里的明文永不过期，
                    #   redispatch/升级/等待-恢复全链路不再有自废式 403；
                    # * 授权改了即刻生效（网关每次请求实时查 grants），
                    #   与 token 无关。
                    # 历史行明文 NULL → 签一次并回填列，此后同样恒定。
                    principal_id_int = int(principal_id)
                    identity_token = await mcp_plugin_store.get_agent_principal_plaintext_token(
                        int(agent_row["id"]),
                    )
                    if not identity_token:
                        import builtin_tool_store

                        _row, identity_token = await builtin_tool_store.issue_token(
                            "agent", str(agent_row["id"]), display_token=False,
                        )
                        await mcp_plugin_store.set_agent_principal_plaintext_token(
                            principal_id_int, identity_token,
                        )
                except Exception:
                    logger.exception(
                        "[user-platform] task {} identity token issuance failed", task.id
                    )
                    identity_token = ""
            if not identity_token:
                # 不能静默吞掉——这是「工具选了但任务没挂上」的最常见根因
                # （token 签发失败）。留 warning 让排障能从日志直接定位，
                # 而不是对着空 mcps 猜。
                logger.warning(
                    "[user-platform] task {} granted service {} skipped: identity token issuance failed",
                    task.id, service_id,
                )
                continue
            specs.append(_mcp_service_wire_spec(
                service, identity_token=identity_token, gateway_base_url=base,
            ))
        return specs

    async def _sync_task_mcp_service_grants(self, task: Task, mcp_payload: object) -> None:
        """Translate an mcp_config request payload into principal grants.

        接受两种形态（create/update 两条路都会遇到）：routes_task 归一后的
        服务绑定（``{service_id}`` 或 ``{service_id, param_key, param_values}``——
        创建弹框「选工具后勾选实例」携带的实例绑定）和内部调用方直传的已解析
        spec（带 name）。service 行逐条写入；带 param_key 的条目把 param_values
        写成 param 行（多值=多实例，缺省=不收窄默认全量）。

        2026-11-21 目标改向：写**所属 agent 的 principal**（任务不再持有身份）。
        无 agent（评审/隔离/历史）则跳过——这些形态本就不该带 mcp_config。

        用 set_principal_grants 全量替换：创建弹框所见即所得。空列表合法——
        撤全部授权。Best-effort：失败记日志不阻断主流程。
        """
        if not isinstance(mcp_payload, list):
            return
        principal_id = await self._resolve_agent_principal_id(task)
        if not principal_id:
            return
        try:
            import mcp_plugin_store

            grants: list[dict] = []
            seen_services: set[int] = set()
            for entry in mcp_payload:
                if not isinstance(entry, dict):
                    continue
                # ① 直接绑定形态：{service_id[, param_key, param_values]}。
                sid_raw = entry.get("service_id")
                if sid_raw is not None and str(sid_raw).strip():
                    try:
                        sid = int(sid_raw)
                    except (TypeError, ValueError):
                        continue
                    if sid not in seen_services:
                        seen_services.add(sid)
                        grants.append({"grant_key": mcp_plugin_store.GRANT_SERVICE_KEY,
                                       "grant_value": str(sid)})
                    param_key = str(entry.get("param_key") or "").strip()
                    param_values = entry.get("param_values")
                    if param_key and isinstance(param_values, list) and param_values:
                        for value in param_values:
                            value = str(value).strip()
                            if value:
                                grants.append({"grant_key": param_key, "grant_value": value})
                    continue
                # ② 团队/用户引用形态：{resource_id} 不携带 wire spec，更不能静默丢弃。
                # 引用的 owned_entity_id 指向 mcp_services.id；先按当前用户的 team
                # 可见引用校验归属，再把它归一成同一条 service grant。这样 shared
                # 环境 MCP、团队市场 MCP、个人引用 MCP 与 service_id 工具走同一派发链。
                resource_id = str(entry.get("resource_id") or "").strip()
                if resource_id:
                    from .resource_reference_service import visible_references
                    team_id = await resolve_team_id(str(task.user_id))
                    visible = await visible_references(str(task.user_id), team_id, "mcp")
                    reference = next((row for row in visible if str(row.get("id")) == resource_id), None)
                    owned_id = str((reference or {}).get("owned_entity_id") or "").strip()
                    if not owned_id:
                        logger.warning("[user-platform] task {} MCP reference {} has no owned service", task.id, resource_id)
                        continue
                    try:
                        sid = int(owned_id)
                    except (TypeError, ValueError):
                        continue
                    if sid not in seen_services:
                        seen_services.add(sid)
                        grants.append({"grant_key": mcp_plugin_store.GRANT_SERVICE_KEY, "grant_value": str(sid)})
                    continue
                # ③ 已解析 spec 形态（带 name）：按 name 反查 service id（issue-workflow
                # 等 session overlay 不在目录里，跳过）。
                name = str(entry.get("name") or "").strip()
                if not name:
                    continue
                service = await mcp_plugin_store.get_service_by_name(name)
                if not service or service.get("id") is None:
                    continue
                sid = int(service["id"])
                if sid not in seen_services:
                    seen_services.add(sid)
                    grants.append({"grant_key": mcp_plugin_store.GRANT_SERVICE_KEY,
                                   "grant_value": str(sid)})
            if not grants and not mcp_payload:
                # 没有绑定也没有存量要清（principal 是新建的），跳过 DB 往返。
                return
            owner = str(task.user_id)
            try:
                await mcp_plugin_store.set_principal_grants(
                    int(principal_id), grants, owner_user_id=owner,
                )
            except LookupError:
                raise
            except ValueError:
                # param 校验失败（资源不存在/无权）通常是弹框与服务端资源状态
                # 竞态。降级为只写 service 行，保证任务还能派发（默认全量语义）。
                logger.warning(
                    "[user-platform] task {} param grants rejected, falling back to service-only",
                    task.id,
                )
                service_only = [g for g in grants if g["grant_key"] == mcp_plugin_store.GRANT_SERVICE_KEY]
                await mcp_plugin_store.set_principal_grants(
                    int(principal_id), service_only, owner_user_id=owner,
                )
        except Exception:
            logger.exception(
                "[user-platform] task {} mcp payload translation failed", task.id
            )

    async def _sync_task_mcp_service_grants_from_env(self, task: Task) -> None:
        """已退役（2026-11-22，授权抹除事故）：环境投影不再写 principal grants。

        事故链：本函数每次派发把环境 MCP 行全量替换进 principal 的 service
        grants——agent 31/41 的 8 个服务授权被清空（环境上 0 条 MCP 行 → 投影
        结果 = 空 service 集），全部 MCP 403（TASK-021 验证实证）。
        2026-11-21 定案后授权真相源就是 agent principal 的 mcp_grants 本身
        （能力面板勾的，网关每请求实时查），不存在「派发时重投影」的需求——
        环境资源同步（技能/插件装机）走 _sync_environment_for_dispatch，
        与 MCP 授权无关。保留签名兜调用点，body no-op。
        """
        return

    async def _disable_task_mcp_principal(self, task: Task) -> None:
        """已退役（2026-11-21）：任务不持有 principal，无需禁用。no-op 兜签名。"""
        return

    async def _enable_task_mcp_principal(self, task: Task) -> None:
        """已退役（2026-11-21）：任务不持有 principal，无需启用。no-op 兜签名。"""
        return

    async def _delete_task_mcp_principal(self, task: Task) -> None:
        """已退役（2026-11-21）：任务不持有 principal，无需删除。no-op 兜签名。

        存量 task principal 行由统一清理脚本处理（标 disabled），不在任务删除
        路径上逐个动——避免删到还在被历史会话引用的行。"""
        return

    async def _park_task_api_key(self, task: Task) -> None:
        """Disable the bound task child key on a terminal state (finished/error).

        Unlike the explicit revoke (``disable_task_api_key``), the
        ``api_key_id`` binding is kept so a later resume re-enables the same
        key. Idempotent and best-effort like the principal helpers: a failure
        here must not break the status transition itself.
        """
        key_id = getattr(task, "api_key_id", None)
        if not key_id:
            return
        try:
            from db import PostgresClient

            if await PostgresClient.set_api_key_disabled_by_id(int(key_id), True):
                await self._refresh_api_key_snapshot()
        except Exception:
            logger.exception(
                "[user-platform] task {} api key park failed", task.id
            )

    async def _resume_task_api_key(self, task: Task) -> None:
        """Re-enable the parked task child key before the runtime resumes.

        A key revoked via the explicit endpoint clears ``api_key_id``, so it
        never reaches this path; only a lifecycle-parked key flips back.
        """
        key_id = getattr(task, "api_key_id", None)
        if not key_id:
            return
        try:
            from db import PostgresClient

            if await PostgresClient.set_api_key_disabled_by_id(int(key_id), False):
                await self._refresh_api_key_snapshot()
        except Exception:
            logger.exception(
                "[user-platform] task {} api key resume failed", task.id
            )

    async def update_task(
        self, user_id: str, task_id: str, fields: dict, *, role: str | None = None,
        force_resync: bool = False,
    ) -> dict | None:
        """Patch task metadata and/or resource config; hot-resync live runtime.

        Resource configs (``skill_config``/``plugin_config``) are persisted as
        the authoritative base before any resync attempt, so a runtime that is
        offline, stopping, or restarting still picks up the new config on its
        next dispatch/restart. ``mcp_config`` no longer persists — it is
        translated into principal service grants (the single source of truth);
        a live runtime receives the newly granted set through
        ``apply_node_session_mcps`` (specs regenerated from grants, merged with
        the task's per-task overlay so issue-workflow survives) without a
        restart.

        ``force_resync``：自愈补偿开关（服务端内部调用方用）——运行中会话的
        token 失效（被轮换/过期 403）时，即使任务行已是 stopped/error，仍向仍
        活着的 runtime 会话热推新票。正常 PUT 路径不传，语义不变。
        """
        task = await self._owned_task(user_id, task_id, role)
        if task is None:
            return None
        changed: list[str] = []
        if "title" in fields:
            task.title = fields["title"]
            changed.append("title")
        if "summary" in fields:
            task.summary = fields["summary"]
            changed.append("summary")
        if "mode" in fields:
            task.mode = (fields["mode"] or "").strip() or None
            changed.append("mode")
        if "mode_label" in fields:
            task.mode_label = (fields["mode_label"] or "").strip() or None
            changed.append("mode_label")
        if "reasoning_effort" in fields:
            snapshot = dict(task.config_snapshot or {}) if isinstance(task.config_snapshot, dict) else {}
            snapshot["reasoning_effort"] = str(fields["reasoning_effort"] or "")
            task.config_snapshot = snapshot
            changed.append("config_snapshot")
        # 模型映射：详情页齿轮弹框改其余角色/目录条目时整体替换。校验收口在
        # _normalize_model_mapping（形状 + 每个模型值落在父 Key 可执行集合内 +
        # 兜底必填），与创建同一条路径。空 dict / None = 清除映射（回落 models
        # 白名单语义）。落库即生效：llm 配置按消息现算（send 每轮重建），不需要
        # 热下发或重启运行时。
        if "model_mapping" in fields:
            raw_mapping = fields["model_mapping"]
            if raw_mapping is None or (isinstance(raw_mapping, dict) and not raw_mapping):
                task.model_mapping = None
            else:
                task.model_mapping = await _normalize_model_mapping(
                    task.provider, raw_mapping, task.parent_api_key_id or task.api_key_id
                )
            changed.append("model_mapping")
        # Resource configs are retired: skills/plugins are installed by the
        # ENVIRONMENT (mc_task_environment_resources + node sync), not carried by
        # the task — the skill_config/plugin_config columns and their
        # active_* backfill are gone. mcp_config 不在此列：该列退役，任务 MCP 的
        # 真相源是 principal grants 的环境投影。
        resource_keys = ("mcp_config",)
        # 激活子集（active_skills/active_plugins）改由前端直传：这是「本次任务用
        # 环境的哪几个」的名字级收窄（不安装不卸载），创建时写 config_snapshot
        # （见 create_task），编辑时同样只写这两个键，不碰其他键的并发改动。
        if "active_skills" in fields or "active_plugins" in fields:
            snapshot = dict(task.config_snapshot or {}) if isinstance(task.config_snapshot, dict) else {}
            if "active_skills" in fields:
                snapshot["active_skills"] = _normalize_active_names(fields.get("active_skills"))
            if "active_plugins" in fields:
                snapshot["active_plugins"] = _normalize_active_names(fields.get("active_plugins"))
            task.config_snapshot = snapshot
            changed.append("config_snapshot")
        resync: dict[str, list[str]] = {"applied": [], "failed": [], "skipped": []}
        if changed:
            changed.append("updated_at")
            await task.save(update_fields=changed)
        # MCP config changed: translate the request payload into principal
        # service grants (the retired mcp_config column is never written).
        # Empty list is a legal clear-all. The translation accepts both the
        # resolved specs (routes_task runs the resolver before update) and raw
        # {service_id} bindings from internal callers.
        if "mcp_config" in fields:
            # No principal yet (legacy row created storage-only before the
            # create-time principal existed): mint one so grants have a home.
            await self._ensure_task_mcp_principal(task)
            await self._sync_task_mcp_service_grants(task, fields.get("mcp_config"))
        # Hot-resync only the config fields the caller actually changed, and
        # only against a live runtime. Stopped/errored tasks keep the persisted
        # config; it takes effect on the next restart.
        config_changed = [k for k in resource_keys if k in fields]
        node_session_id = (task.node_session_id or "").strip()
        live = node_session_id and task.status in ("pending", "processing")
        # 自愈补偿：运行中 token 失效（轮换/过期 403）时，stopped/error 的任务行
        # 也可能还挂着活着的 runtime 会话——force_resync=True 绕过状态门热推新票。
        # 只放开「有 node_session_id」这一条；没有会话 id 的行无从热刷，维持原语义。
        if force_resync and node_session_id:
            live = True
        if config_changed and not live:
            resync["skipped"].append("runtime_offline")
            return {"ok": True, "config_resync": resync}
        if config_changed:
            client = get_local_node_client()
            if not client.enabled:
                resync["skipped"].append("node_server_disabled")
            else:
                overlay = list(task.mcp_overlay_json or [])
                try:
                    if "mcp_config" in config_changed:
                        # 与派发同源：从 grants 现生成 kind-aware spec（网关 url +
                        # task identity token / stdio command 行），merge per-task
                        # overlay（issue-workflow 等）后热下发。
                        await client.apply_node_session_mcps(
                            node_session_id,
                            _merge_mcp_config(
                                await self._principal_mcp_specs(task), overlay,
                            ),
                        )
                    resync["applied"].append(node_session_id)
                except Exception as exc:  # noqa: BLE001 - 下发失败如实上报
                    resync["failed"].append(f"{node_session_id}: {exc}")
        return {"ok": True, "config_resync": resync}

    async def _stop_runtime(self, task: Task) -> None:
        """Stop the live process while preserving task placement and workspace."""
        session_id = (task.node_session_id or "").strip()
        if not session_id:
            return
        client = get_local_node_client()
        if not client.enabled:
            return
        # 诊断日志：停止前任务的关键状态。thread 绑定刻意保留（stop=暂停不是销毁，
        # 恢复后 runtime 应 resume 原 thread）；这条日志让"停止→重发 403 thread
        # mismatch"能直接对出 DB 保存的 thread 与 runtime 新带的 thread 差在哪。
        logger.info(
            "[user-platform] task-stop task={} node_session_id='{}' provider_thread_id='{}' "
            "first_request_seen={} workspace_state='{}'",
            task.id, session_id, str(task.provider_thread_id or "") or "<unbound>",
            bool(task.first_request_seen), task.workspace_state,
        )
        try:
            await client.delete_node_session(session_id)
        except Exception:
            logger.exception("[user-platform] task {} runtime stop failed", task.id)
            raise
        task.node_session_id = None
        if task.workspace_state == "pending":
            task.workspace_state = "ready"
        await task.save(update_fields=["node_session_id", "workspace_state", "updated_at"])

    async def _release_node(self, task_id: uuid.UUID) -> None:
        """Free a task's live runtime and any review lease (terminal-state hook).

        Deletes the daemon session best-effort so the node stops the run, then
        drops a webhook review's ``ReviewNodeLease`` if present. Normal tasks
        track their session on ``Task.node_session_id`` (no occupation row);
        reviews hold a per-node slot on ``ReviewNodeLease``. Safe to call when
        neither exists.
        """
        from .models_review import ReviewNodeLease

        task = await Task.get_or_none(id=task_id)
        lease = await ReviewNodeLease.get_or_none(task_id=task_id, status="active")
        session_id = ((task.node_session_id if task else None) or "") or (
            (lease.session_id if lease else None) or ""
        )
        if session_id:
            client = get_local_node_client()
            if client.enabled:
                try:
                    await client.delete_node_session(session_id)
                except Exception:
                    logger.exception(
                        "[user-platform] task {} session delete failed", task_id
                    )
        if lease is not None:
            await ReviewNodeLease.filter(id=lease.id).delete()

    async def stop_task(self, user_id: str, task_id: str, *, role: str | None = None) -> bool:
        task = await self._owned_task(user_id, task_id, role)
        if task is None:
            return False
        # Stopping a task tears down only its live runtime. The placement and
        # workspace remain so the task can resume without re-creating its environment.
        await self._stop_runtime(task)
        prev = task.status
        task.status = "stopped"
        await task.save(update_fields=["status", "updated_at"])
        await self._record_status_transition(
            task.id, "status", "stopped", frm=prev, reason="user stop",
        )
        # Stop = temporary pause: tear down the live runtime, then disable the
        # task principal so its MCP grants cannot be used while the task is idle.
        await self._disable_task_mcp_principal(task)
        # Fire the task.paused notification (user default in the mobile notify
        # catalogue). Backgrounded: a hanging webhook must not delay the stop.
        from .notify_core import emit_notification_background

        emit_notification_background(
            "task.paused",
            params={
                "task_id": str(task.id),
                "task": task.title or (task.content or "")[:80],
                "status": task.status,
                "provider": task.provider,
            },
            owner_type="user",
            owner_id=str(task.user_id),
            severity="warn",
            kind="task",
            source="task_service",
            message=f"任务「{task.title or (task.content or '')[:40]}」已暂停",
        )
        return True

    async def delete_task(self, user_id: str, task_id: str, *, role: str | None = None) -> bool:
        task = await self._owned_task(user_id, task_id, role)
        if task is None:
            return False
        # Release the node before dropping task rows so its session is stopped.
        await self._release_node(task.id)
        # Delete the task principal before the Task row so MCP grants do not
        # outlive the task they were minted for.
        await self._delete_task_mcp_principal(task)
        await ProjectTask.filter(task_id=task.id).delete()
        # 采用链路的跳转缓存：环境会话账本里 task_id 指着这条任务的行要清掉，
        # 否则环境页那行永远显示「已同步」、点「打开任务」404，再点同步还按
        # Task.source_editor_session_id 反查（Task 行已删，反查落空——但账本上
        # 的死 id 还在，缓存永远是坏的）。清掉 = 回到「未同步」，可以重新同步。
        # 这只清**引用**：会话行本身和它的历史副本（transcript）都留着——会话
        # 是编辑器在节点上跑出来的事实，删任务不删会话。
        try:
            from db import PostgresClient

            if PostgresClient.pool:
                async with PostgresClient.pool.acquire() as conn:
                    await conn.execute(
                        "UPDATE mc_ac_node_sessions SET task_id='' "
                        "WHERE task_id=$1",
                        str(task.id),
                    )
        except Exception:
            # 账本不可用（池没起/控制面表还没建）不该挡任务删除——那行缓存下次
            # adopt 时也会按反查兜底。
            logger.info("[user-platform] task {} ledger cleanup skipped", task.id)
        await task.delete()
        return True

    async def get_create_defaults(self, user_id: str, project_id: str | None, provider: str) -> dict:
        """读「创建任务」的上次配置缓存 → 表单态 dict；没有则空 dict。

        键 = (user, project, provider)。无项目用零 UUID 占位（见模型注释，NULL 不能
        当唯一键）。provider 空 = claude（弹框默认），与创建逻辑同口径。
        """
        from .models_task import TaskCreateDefaults

        scope = _defaults_scope(project_id, provider)
        row = await TaskCreateDefaults.get_or_none(
            user_id=uuid.UUID(user_id), project_id=scope[0], provider=scope[1]
        )
        if row is None or not isinstance(row.payload, dict):
            return {}
        return dict(row.payload)

    async def save_create_defaults(
        self, user_id: str, project_id: str | None, provider: str, payload: dict
    ) -> dict:
        """写「创建任务」的配置缓存（upsert）。payload 非 dict 视为清空。"""
        from .models_task import TaskCreateDefaults

        scope = _defaults_scope(project_id, provider)
        body = payload if isinstance(payload, dict) else {}
        row, _created = await TaskCreateDefaults.get_or_create(
            user_id=uuid.UUID(user_id), project_id=scope[0], provider=scope[1],
            defaults={"payload": body},
        )
        # get_or_create 命中已存在行时不会更新 defaults，这里补一次写。
        if not _created and row.payload != body:
            row.payload = body
            await row.save(update_fields=["payload", "updated_at"])
        return dict(row.payload or {})

    async def _owned_task_or_raise(self, user_id: str, task_id: str, role: str | None) -> Task:
        """Resolve an owned task or raise ValueError the route maps to 404/403."""
        task = await self._owned_task(user_id, task_id, role)
        if task is None:
            raise ValueError("task_not_found")
        return task

    async def _live_node_session_id(self, task: Task) -> str:
        """Return the node runtime handle for a task or raise a ValueError.

        The task itself persists across runtime restarts; this only guards the
        endpoints that drive the live runtime (messages/cancel/restart/events).
        A stopped task with no node_session_id is rejected so callers map it to
        a 409, not a silent dispatch to a dead handle.
        """
        node_session_id = (task.node_session_id or "").strip()
        if not node_session_id:
            raise ValueError("runtime_not_bound")
        return node_session_id

    @staticmethod
    async def _clear_stale_node_session(task: Task, session_id: str, reason: str) -> None:
        """Drop a persisted handle the control plane no longer knows about.

        ``task.node_session_id`` outlives the control plane's session binding:
        deleting the node cascades its ``mc_ac_node_sessions`` rows away, and an
        explicit teardown unbinds one directly. The task row keeps pointing at
        the vanished handle, so every later drive attempt hits a ``not_found``
        RPC. Clearing it here puts the task back in the ``runtime_not_bound``
        state the recovery paths (start / first message / recovery worker)
        already know how to dispatch from.
        """
        logger.info(
            "[user-platform] task {} node session {} is stale ({}); clearing handle",
            task.id, session_id, reason,
        )
        await Task.filter(id=task.id, node_session_id=session_id).update(node_session_id=None)
        task.node_session_id = None

    async def send_task_message(
        self,
        user_id: str,
        task_id: str,
        content: str,
        *,
        attachments: list[dict] | None = None,
        role: str | None = None,
        client_message_id: str | None = None,
    ) -> dict:
        """Deliver one user turn, idempotently.

        ``client_message_id``（发送端生成的 UUID）是端到端幂等键：先落
        ``mc_task_events``（部分唯一约束兜底并发），再投递 runtime。同 ID 重复
        请求按行上已有的 delivery_status 决定行为——已 received/running/completed
        的直接回现状不重投；pending/failed/cancelled 允许用同一 ID 重投递。这样
        HTTP 超时重试、网络重放、用户重复点击都不会把同一句话执行两遍。
        """
        task = await self._owned_task_or_raise(user_id, task_id, role)
        # 标题候选取自用户原话（在拼接附件块之前），空标题任务靠它补齐名字。
        title_candidate = _derive_task_title(content or "")
        content = (content or "").strip()
        workspace_paths: list[str] = []
        for item in attachments or []:
            if not isinstance(item, dict):
                continue
            url = str(item.get("url") or "").strip()
            if not url.startswith("workspace://"):
                continue
            rel = url[len("workspace://"):].replace("\\", "/").lstrip("/")
            if not rel or any(part == ".." for part in rel.split("/")):
                continue
            workspace_paths.append(rel)
        if workspace_paths:
            attachment_block = "\n".join(f"- {path}" for path in workspace_paths)
            content = f"{content}\n\n[Attachments in task workspace]\n{attachment_block}".strip()
        if not content:
            raise ValueError("content_required")
        # 幂等键：客户端没带就由服务端生成（兼容旧客户端），语义一致。
        client_message_id = (client_message_id or "").strip() or str(uuid.uuid4())
        # check → claim → deliver 全程持有每任务发送锁：同进程的并发同 ID 请求
        # 串行化；跨 API 进程的并发由下面的数据库原子领取（pending → dispatching）
        # 兜底。不能用 _runtime_dispatch_lock——它会在恢复派发
        # （_dispatch_persisted_task_runtime）里被再次获取，asyncio.Lock 不可
        # 重入，直接死锁；这里保持 发送锁 → 派发锁 的单向嵌套顺序。
        async with self._message_send_lock(task_id):
            message_row = await self._ensure_user_input_row(task, content, client_message_id)
            claim, attempt = await self._claim_message_for_dispatch(task, message_row)
            if claim in ("received", "running", "completed", "dispatching"):
                # 已在投递/执行/完成，或另一个请求正在投递（领取失败）：
                # 同一句话不执行第二遍，返回现有状态。
                return self._message_ack(task, client_message_id, claim, attempt)
            try:
                node_session_id = await self._ensure_task_runtime_for_send(task)
            except ValueError:
                # 恢复失败：消息行标 failed，保留原因；同 ID 可再试。
                await self._transition_message_status(
                    task.id, client_message_id, "failed",
                    delivery_attempt=attempt, failure_reason="runtime_unavailable",
                )
                raise
            try:
                await self._deliver_turn(
                    task, node_session_id, content, client_message_id, attempt, title_candidate,
                )
            except ValueError:
                # 投递前的前置校验失败（如子 Key 解析不到）。与恢复失败同款：消息行
                # 标 failed 保留原因，同 ID 可再试，别留下一条永远 pending 的行。
                await self._transition_message_status(
                    task.id, client_message_id, "failed",
                    delivery_attempt=attempt, failure_reason="deliver_precondition_failed",
                )
                raise
        return self._message_ack(task, client_message_id, "dispatching", attempt)

    def _message_ack(
        self, task: Task, client_message_id: str, delivery_status: str, delivery_attempt: int = 1,
    ) -> dict:
        return {
            "accepted": True,
            "task_id": str(task.id),
            "client_message_id": client_message_id,
            "delivery_status": delivery_status,
            "delivery_attempt": delivery_attempt,
        }

    async def _ensure_user_input_row(
        self, task: Task, content: str, client_message_id: str
    ) -> TaskEvent:
        """Persist (or fetch) the user_input row for one idempotent send.

        The user's input is part of the conversation timeline, so it must land
        in mc_task_events the same way agent items do — otherwise a page
        reopened after a turn only shows the agent's replies with no question
        above them. Written before the turn starts so seq orders it first; the
        partial unique index on (task_id, client_message_id) makes concurrent
        duplicate sends collapse onto one row.
        """
        return await self._persist_user_input_item(
            task.id, content, client_message_id=client_message_id, delivery_status="pending",
        )

    async def _claim_message_for_dispatch(self, task: Task, row: TaskEvent) -> tuple[str, int]:
        """Atomically claim a message row for delivery.

        Returns ``(effective_status, attempt)`` where status is what the caller
        should act on:
        - ``"pending"``  → 本请求赢得了领取，可以投递；
        - 其它状态       → 不投递，直接把该状态回给调用方（含另一请求刚领取的
          ``dispatching``）。跨进程的并发重复发送在这里收敛为一投递。

        状态机走条件 UPDATE：
        - failed/cancelled → pending：同 ID 显式重试，清旧原因并递增
          delivery_attempt——节点/runtime 按 (client_message_id, attempt)
          去重，传输层重放（同 attempt）不执行两遍，显式重试（新 attempt）可以；
        - pending → dispatching（唯一领取点）；
        - dispatching 但 ``started_at`` 已超过 _DISPATCHING_STALE_SECONDS → 结果
          未知（进程崩溃 / 投递超时），允许重新领取；真正的 exactly-once 由
          节点与 runtime 的 (message-id, attempt) 幂等兜底。
        """
        attempt = int(row.delivery_attempt or 1)
        status = (row.delivery_status or "").strip()
        if status in ("failed", "cancelled"):
            # 同 ID 显式重试：清掉旧失败原因，重新入队并递增尝试号。
            updated = await TaskEvent.filter(
                id=row.id, delivery_status__in=("failed", "cancelled"),
            ).update(
                delivery_status="pending",
                failure_reason=None,
                delivery_attempt=attempt + 1,
            )
            if updated:
                prev_status = status
                row.delivery_status = "pending"
                row.delivery_attempt = attempt + 1
                attempt += 1
                status = "pending"
                await self._record_status_transition(
                    row.task_id, "delivery_status", "pending",
                    frm=prev_status, reason="explicit retry",
                    message_id=row.client_message_id, delivery_attempt=attempt,
                )
        if status == "pending":
            # 原子领取：只有一个请求能把 pending → dispatching。
            claimed = await TaskEvent.filter(
                id=row.id, delivery_status="pending",
            ).update(delivery_status="dispatching", started_at=_utcnow())
            if claimed:
                row.delivery_status = "dispatching"
                await self._record_status_transition(
                    row.task_id, "delivery_status", "dispatching",
                    frm="pending", reason="claimed for dispatch",
                    message_id=row.client_message_id, delivery_attempt=attempt,
                )
                return "pending", attempt
        # 领取没赢（或不是 pending）：读一次最新状态决定行为。failed/cancelled
        # 并发重试有一个特殊窗口：另一个进程刚把它改成 pending、还没领取；本请求
        # 此时也必须再次做条件领取，不能把“看见 pending”误当成自己已拥有。
        fresh = await TaskEvent.get_or_none(id=row.id)
        status = (fresh.delivery_status if fresh else "") or status
        attempt = int((fresh.delivery_attempt if fresh else None) or attempt or 1)
        if status == "pending":
            claimed = await TaskEvent.filter(
                id=row.id, delivery_status="pending",
            ).update(delivery_status="dispatching", started_at=_utcnow())
            if claimed:
                row.delivery_status = "dispatching"
                row.delivery_attempt = attempt
                return "pending", attempt
            fresh = await TaskEvent.get_or_none(id=row.id)
            status = (fresh.delivery_status if fresh else "") or status
            attempt = int((fresh.delivery_attempt if fresh else None) or attempt or 1)
        if status == "dispatching":
            # mc_* 表按朴素 UTC（use_tz=False，见 database.py），naive 与 naive 比较。
            stale_before = _utcnow() - timedelta(seconds=self._DISPATCHING_STALE_SECONDS)
            started = fresh.started_at if fresh else None
            if started is not None and started < stale_before:
                # 投递结果未知（进程崩溃/超时）：用 started_at 条件原子重新
                # 领取。第一个请求把时间推到现在，后到者的 lt 条件立即失配；
                # 真正的去重由节点与 runtime 的 (message-id, attempt) 幂等继续兜底。
                reclaimed = await TaskEvent.filter(
                    id=row.id,
                    delivery_status="dispatching",
                    started_at__lt=stale_before,
                ).update(started_at=_utcnow())
                if reclaimed:
                    row.delivery_status = "dispatching"
                    return "pending", attempt
        return status or "pending", attempt

    async def _ensure_task_runtime_for_send(self, task: Task) -> str:
        """Ensure a healthy/running runtime handle for any non-deleted task.

        Always go through ``_dispatch_persisted_task_runtime`` even when the Task
        row still has a handle: that helper probes/starts the node-side runtime.
        A successful result frame leaves the session object + closed executor in
        the node map; trusting the mere string handle would write the new message
        to a closed stdin (node only logged the failure, while the control plane
        had already returned accepted) and silently lose it. Probe semantics:

        - running session → StartSessionRuntime is an idempotent no-op;
        - stopped session → starts the stream process again against the same
          workspace/state;
        - stale binding → clear + re-dispatch;
        - no handle → dispatch a fresh runtime.

        Delete is the only unrecoverable boundary (the task row no longer exists).
        """
        return await self._dispatch_persisted_task_runtime(task)

    async def _deliver_turn(
        self,
        task: Task,
        node_session_id: str,
        content: str,
        client_message_id: str,
        delivery_attempt: int,
        title_candidate: str,
    ) -> dict:
        """Push one human turn to the node with the current model/mode/llm snapshot."""
        client = get_local_node_client()
        wire_content = content
        active_model = await self._resolve_task_active_model(task, {})
        llm = None
        # Kept bound for the diagnostics log below even when the task has no
        # child key (api_key_id is optional — e.g. a task started before keys
        # were introduced); referencing it unconditionally used to raise
        # UnboundLocalError and fail the send after the turn was accepted.
        key_row = None
        if task.api_key_id:
            from db import PostgresClient

            key_row = await PostgresClient.get_api_key_by_id(int(task.api_key_id))
            if not (key_row and key_row.get("key")):
                # The row is read from the gateway's in-memory snapshot, which a
                # write in another process may not have refreshed yet. Retry once
                # through an explicit reload before concluding the key is gone.
                await self._refresh_api_key_snapshot()
                key_row = await PostgresClient.get_api_key_by_id(int(task.api_key_id))
            if key_row and key_row.get("key"):
                # 把已解析的默认模型传下去，保证本帧 model 与 llm.model 完全一致。
                llm = await self._task_llm_config(
                    {"model_id": active_model}, task, str(key_row["key"])
                )
            else:
                # A task with an api_key_id MUST deliver its own child key. Sending
                # `llm=None` used to look harmless — the node falls back to its own
                # session mirror — but that mirror is whatever the LAST successful
                # configure planted, so a turn delivered after a snapshot miss
                # authenticated as the previous key (observed as "the request log
                # shows the parent key"). Fail loudly instead: the send route maps
                # this to a retryable 503 and the message row records the reason.
                raise ValueError("task_api_key_unavailable")
        # 诊断日志：本轮投递**用哪把 Key**。这是「请求日志里显示的是父 Key」的
        # 唯一直接证据——上面所有分支都读 task.api_key_id，但只有打出来才能确认
        # 它此刻到底指向哪一行（父 Key 的 id 会与 parent_api_key_id 相同）。
        # 与下面那条 model 日志分开打：Key 的排查不该被模型值混淆。
        logger.info(
            "[user-platform] task-key dispatch task={} task.api_key_id={} "
            "task.parent_api_key_id={} resolved_key_id={} resolved_scope='{}' "
            "resolved_parent_id={} llm.apiKey_set={}",
            task.id, getattr(task, "api_key_id", None), getattr(task, "parent_api_key_id", None),
            (key_row or {}).get("id"), (key_row or {}).get("scope"),
            (key_row or {}).get("parent_id"), bool(llm and llm.get("apiKey")),
        )
        # 诊断日志：本轮投递的模型值与来源。线上任何"任务实际跑的不是所选模型"
        # 的报告，先用这条日志核对投递帧里的 model 与任务快照头部是否一致。
        _llm_model = str((llm or {}).get("model") or "") if isinstance(llm, dict) else ""
        _snap = getattr(task, "models_snapshot", None)
        logger.info(
            "[user-platform] task-model dispatch task={} provider={} snapshot={} "
            "active_model='{}' llm.model='{}' client_message_id={} attempt={}",
            task.id, getattr(task, "provider", None),
            list(_snap or []) if isinstance(_snap, list) else [],
            active_model, _llm_model, client_message_id, delivery_attempt,
        )
        try:
            result = await client.send_session_input(
                node_session_id,
                "human_message",
                wire_content,
                model=active_model,
                mode=task.mode or "",
                llm=llm,
                client_message_id=client_message_id,
                delivery_attempt=delivery_attempt,
            )
        except NodeServerUnavailable as exc:
            # Control plane unreachable (node-server down / refused): the
            # transport raises NodeServerUnavailable, NOT RPCError, so the
            # ``except RPCError`` arm below does not catch it — without this
            # handler the raw exception surfaced as a 500 with no reason.
            await self._transition_message_status(
                task.id, client_message_id, "failed",
                delivery_attempt=delivery_attempt, failure_reason=str(exc),
            )
            raise ValueError("node_server_unavailable") from exc
        except RPCError as exc:
            if exc.code == Code.UNAVAILABLE:
                # Node offline / control plane unreachable mid-send: retryable,
                # not a 500. Surface as a mapped unavailable state.
                await self._transition_message_status(
                    task.id, client_message_id, "failed",
                    delivery_attempt=delivery_attempt, failure_reason=str(exc),
                )
                raise ValueError("node_server_unavailable") from exc
            if exc.code != Code.NOT_FOUND:
                await self._transition_message_status(
                    task.id, client_message_id, "failed",
                    delivery_attempt=delivery_attempt, failure_reason=str(exc),
                )
                raise
            # The control plane no longer has a binding for this handle (node
            # deleted, session unbound on the node side). The task row still
            # points at it. Clear the stale handle and re-dispatch once so
            # this message lands as the first turn of a fresh session instead
            # of surfacing as a 500.
            await self._clear_stale_node_session(task, node_session_id, "not_found on send")
            try:
                node_session_id = await self._dispatch_persisted_task_runtime(task)
                result = await client.send_session_input(
                    node_session_id,
                    "human_message",
                    wire_content,
                    model=active_model,
                    mode=task.mode or "",
                    llm=llm,
                    client_message_id=client_message_id,
                    delivery_attempt=delivery_attempt,
                )
            except NodeServerUnavailable as exc2:
                await self._transition_message_status(
                    task.id, client_message_id, "failed",
                    delivery_attempt=delivery_attempt, failure_reason=str(exc2),
                )
                raise ValueError("node_server_unavailable") from exc2
            except RPCError as exc2:
                await self._transition_message_status(
                    task.id, client_message_id, "failed",
                    delivery_attempt=delivery_attempt, failure_reason=str(exc2),
                )
                if exc2.code == Code.UNAVAILABLE:
                    raise ValueError("node_server_unavailable") from exc2
                # A freshly re-dispatched session that still cannot be placed
                # means the control plane / node is not actually serving right
                # now. That is a retryable 503, not a "task has no runtime"
                # 409 — the handle was just rebuilt and the node cannot honour it.
                if exc2.code == Code.NOT_FOUND:
                    raise ValueError("node_server_unavailable") from exc2
                raise ValueError("runtime_not_bound") from exc2
        # 控制面已受理。不乐观置 received——「runtime 收到才有回应」：节点写
        # runtime stdin 成功后回 input_status(received)，node_server 在 choke
        # point 推进 DB 状态。这里保持 dispatching 直到 ACK 到达；同 ID 的
        # 重复请求在 stale 窗口内只回当前状态，不会重投。
        # A human turn is now in flight — this is what ``processing`` means. The
        # lazy-dispatch helper leaves the task ``pending`` (runtime up, idle); it
        # is this successful send, not the dispatch, that starts a turn, so the
        # promotion belongs here. Persist it so the list/detail badges reflect
        # "running" without waiting for a stream event.
        if title_candidate and not str(getattr(task, "title", "") or "").strip():
            # 补齐空标题：条件更新只认「仍是空标题」的行，并发首条消息
            # first-writer-wins，手动命名（或另一请求已写的标题）不会被覆盖。
            # 两次尝试分别覆盖 NULL 与空串两种历史空值形态。
            try:
                backfilled = await Task.filter(id=task.id, title__isnull=True).update(title=title_candidate)
                if not backfilled:
                    backfilled = await Task.filter(id=task.id, title="").update(title=title_candidate)
                if backfilled:
                    task.title = title_candidate
            except Exception:
                # 消息已经送达；标题是展示元数据，回填失败不能把成功的
                # 首条对话报告成失败。下次消息/刷新仍可再次尝试补齐。
                logger.warning("[user-platform] failed to backfill title for task {}", task.id)
        if task.status != "processing":
            prev = task.status
            task.status = "processing"
            await task.save(update_fields=["status", "last_active_at", "updated_at"])
            await self._record_status_transition(
                task.id, "status", "processing", frm=prev, reason="turn delivered",
            )
        else:
            await task.save(update_fields=["last_active_at", "updated_at"])
        # 上一轮正常收口后 runtime_stage 停在 idle（node_server 在
        # agent_turn_completed 写的「等待输入」）。本轮已经真的投递出去，就把它
        # 翻回 running——徽标立刻恢复「运行中」，不必等节点的 agent_turn_started
        # 帧回来（那个帧也会写一次，条件更新幂等）。只认 idle：准备阶段的值
        # （git_clone / runtime_start / 空串）一条都不动，避免把准备中误标成跑着。
        if (getattr(task, "runtime_stage", "") or "") == "idle":
            restored = await Task.filter(
                id=task.id, runtime_stage="idle", status__not_in=("finished", "error"),
            ).update(
                runtime_stage=RUNTIME_STAGE_READY,
                runtime_stage_detail=None,
                runtime_stage_ok=True,
            )
            if restored:
                task.runtime_stage = RUNTIME_STAGE_READY
                task.runtime_stage_detail = None
                task.runtime_stage_ok = True
                await self._record_status_transition(
                    task.id, "runtime_stage", RUNTIME_STAGE_READY,
                    frm="idle", reason="next turn delivered",
                )
        return {"accepted": result.get("accepted", True), "task_id": str(task.id)}

    async def cancel_task_turn(self, user_id: str, task_id: str, *, role: str | None = None) -> dict:
        task = await self._owned_task_or_raise(user_id, task_id, role)
        node_session_id = await self._live_node_session_id(task)
        client = get_local_node_client()
        try:
            result = await client.send_session_input(node_session_id, "cancel")
        except NodeServerUnavailable as exc:
            raise ValueError("node_server_unavailable") from exc
        except RPCError as exc:
            if exc.code == Code.UNAVAILABLE:
                # Node offline (control plane up, node disconnected): the service
                # reports it as a UNAVAILABLE envelope, not a transport error.
                # Same retryable mapping as NodeServerUnavailable.
                raise ValueError("node_server_unavailable") from exc
            if exc.code != Code.NOT_FOUND:
                raise
            # Stale handle (binding vanished node-side): there is nothing left
            # to cancel. Clear it so the task shows its real state instead of
            # erroring on every later drive attempt.
            await self._clear_stale_node_session(task, node_session_id, "not_found on cancel")
            raise ValueError("runtime_not_bound") from exc
        return {"accepted": result.get("accepted", True), "task_id": str(task.id)}

    async def restart_task_runtime(
        self,
        user_id: str,
        task_id: str,
        *,
        load_session: bool = True,
        role: str | None = None,
    ) -> dict:
        task = await self._owned_task_or_raise(user_id, task_id, role)
        node_session_id = await self._live_node_session_id(task)
        client = get_local_node_client()
        # Re-enable the task principal before the runtime resumes so MCP grants
        # are live again for the next turn.
        await self._enable_task_mcp_principal(task)
        # And the parked task child key — same closed loop: the restart's first
        # /v1 request must authenticate against a key the gateway knows.
        await self._resume_task_api_key(task)
        # Drop the previous bring-up trail before the node starts a new one.
        # Restart is the "重新运行" action offered after a failed step, so leaving
        # the old failure in place would keep the page saying the task is stuck at
        # a step that is now being retried — and if the fresh stage frames were
        # lost, it would say so forever.
        await self._clear_runtime_stage(task)
        try:
            result = await client.restart_node_session_runtime(
                node_session_id,
                fresh=not load_session,
            )
        except NodeServerUnavailable as exc:
            raise ValueError("node_server_unavailable") from exc
        except RPCError as exc:
            if exc.code == Code.UNAVAILABLE:
                # Node offline (control plane up, node disconnected): the service
                # reports it as a UNAVAILABLE envelope, not a transport error.
                # Same retryable mapping as NodeServerUnavailable.
                raise ValueError("node_server_unavailable") from exc
            if exc.code != Code.NOT_FOUND:
                raise
            await self._clear_stale_node_session(task, node_session_id, "not_found on restart")
            raise ValueError("runtime_not_bound") from exc
        # A "clear context" restart (load_session=False) makes the node run
        # restartRuntime(fresh=true) → resetRuntimeState, wiping the provider
        # state dir. The runtime therefore starts a BRAND-NEW provider thread,
        # so the Task's stored binding is now stale: the next gateway request
        # carries the new thread and 403s ("Task API Key 与 provider 会话不匹配")
        # against the old one. Forget the binding here so the next request
        # re-binds (the runtime reports its current thread on each turn, and the
        # node_server self-heal also re-binds on a mismatch — this just closes
        # the gap at the source, without waiting for a failing turn).
        if not load_session:
            from db import PostgresClient

            await PostgresClient.clear_task_provider_thread(str(task.id))
        return {
            "restarted": True,
            "load_session": load_session,
            "task_id": str(task.id),
            "detail": result,
        }

    async def switch_task_model(
        self, user_id: str, task_id: str, model_id: str, *, role: str | None = None
    ) -> dict:
        """Switch the active model (the one handed to the runtime next turn).

        切换只换「下一轮下发给运行时的是哪个模型」，不改任务能用哪些模型——
        下拉列表的口径是父 Key 目录，由 /chat/models 提供，与本函数无关。目标
        模型按父 Key（创建时的归属）校验：合法就直接切到头部，不必预先加入任
        何集合；原快照成员保留在后（顺序不变），只是不再拿快照当切换边界——
        曾要求目标先经「添加模型」进集合，切一次就把 UI 列表塌缩成集合本身，
        用户视角即「选过一次列表就只剩它了」。子 Key 白名单始终同步为整个快照，
        保证运行时按当前模型推理不被 Key 名单拦下。
        """
        task = await self._owned_task_or_raise(user_id, task_id, role)
        model_id = (model_id or "").strip()
        if not model_id:
            raise ValueError("model_required")
        snapshot = list(task.models_snapshot or []) if isinstance(task.models_snapshot, list) else []
        # 校验永远对父 Key（目录归属）：目录里列得出的就该切得过。子 Key 白名单
        # 只是快照的执行投影，不能反过来当边界。
        validate_key = task.parent_api_key_id or task.api_key_id
        # 只校验目标本身：带上快照成员会让历史成员（如父 Key 目录后来移除了它）
        # 连坐导致整个切换被拒——切到 X 不该被无关的 Y 是否仍合法影响。
        _, resolved = await _validate_models_for_key(
            validate_key, [model_id], active_model=model_id
        )
        if resolved != model_id:
            raise ValueError("model_not_available_for_key")
        _reject_claude_reserved_models(
            task.provider, [model_id], has_mapping=isinstance(task.model_mapping, dict)
        )
        # 配了映射的任务：claude 的「当前模型」= 主循环实际跑的那一档（opus）的
        # 平台模型（slots.opus.model），其余 provider = main。切换即改这里——同时
        # 把新模型写进快照头部，保证 _resolve_task_active_model 与展示一致。映射
        # 任务不收窄子 Key 白名单（槽里的角色模型不在快照里），只动快照、不动白名单。
        if isinstance(task.model_mapping, dict):
            mapping = _migrate_model_mapping(task.provider or "", dict(task.model_mapping))
            if (task.provider or "").strip().lower() == "claude":
                slots = mapping.get("slots") if isinstance(mapping.get("slots"), dict) else {}
                opus = slots.get("opus") if isinstance(slots.get("opus"), dict) else {}
                slots["opus"] = {**opus, "model": model_id}
                mapping["slots"] = slots
            else:
                mapping["main"] = model_id
            task.model_mapping = mapping
            # 快照头部同步成新模型：派发帧的 ``model`` 与 llm.model 都取自它，
            # 两者必须一致，否则「界面上切了、实际投递的 model 字段还是旧的」。
            task.models_snapshot = [model_id] + [m for m in snapshot if m != model_id]
            await task.save(update_fields=["model_mapping", "models_snapshot", "updated_at"])
            return {"task_id": str(task.id), "model_id": model_id,
                    "models": list(task.models_snapshot), "model_mapping": mapping}
        # 目标进头部（活跃），旧成员保序跟在后面：白名单是并集，活跃模型取头部。
        models = [model_id] + [m for m in snapshot if m != model_id]
        task.models_snapshot = models
        await task.save(update_fields=["models_snapshot", "updated_at"])
        # 配了模型映射的任务不收窄子 Key 白名单：映射里的角色模型（claude 的
        # ANTHROPIC_DEFAULT_*、codex catalog 条目等）不在快照里，按快照收窄会把
        # 这些角色的请求当场挡掉。映射任务的 Key 继承父 Key 全量。
        if task.api_key_id and not task.model_mapping:
            from db import PostgresClient

            await PostgresClient.update_task_key_model_whitelist(int(task.api_key_id), models)
            await self._refresh_api_key_snapshot()
        return {"task_id": str(task.id), "model_id": model_id, "models": models}

    async def add_task_models(
        self, user_id: str, task_id: str, model_ids: list[str], *, role: str | None = None
    ) -> dict:
        """Append models to the Task's explicitly-added set.

        候选按创建任务时的父 API Key 校验；合法者追加在尾部、不移动头部活跃
        模型，并同步更新任务子 Key 白名单。快照为空（不限制）时本次添加建立
        初始集合，首个新模型成为活跃模型。
        """
        task = await self._owned_task_or_raise(user_id, task_id, role)
        candidates: list[str] = []
        for raw in model_ids or []:
            name = str(raw or "").strip()
            if name and name not in candidates:
                candidates.append(name)
        if not candidates:
            raise ValueError("model_required")
        validate_key = task.parent_api_key_id or task.api_key_id
        legal, _ = await _validate_models_for_key(validate_key, candidates, active_model=None)
        _reject_claude_reserved_models(
            task.provider, legal, has_mapping=isinstance(task.model_mapping, dict)
        )
        snapshot = list(task.models_snapshot or []) if isinstance(task.models_snapshot, list) else []
        merged = list(snapshot)
        for model in legal:
            if model not in merged:
                merged.append(model)
        task.models_snapshot = merged
        await task.save(update_fields=["models_snapshot", "updated_at"])
        # 同 switch_task_model：配了模型映射的任务不收窄子 Key 白名单。
        if task.api_key_id and not task.model_mapping:
            from db import PostgresClient

            await PostgresClient.update_task_key_model_whitelist(int(task.api_key_id), merged)
            await self._refresh_api_key_snapshot()
        return {"task_id": str(task.id), "models": merged}

    async def _resolve_task_active_model(self, task: Task, req: dict) -> str:
        """Resolve the model for the next turn; empty snapshot means unrestricted.

        优先级：req.model_id → 映射 main（claude=档名，其余=平台模型）→
        ``models_snapshot`` 头部 → 最后兜底「Key 允许 ∩ 可供给」取确定性首个
        （按 ``sorted`` 取，跳过 #scheme: 派生节点；不再像旧版随机抓 set 第一个）。
        """
        explicit = str(req.get("model_id") or "").strip()
        if explicit:
            return explicit
        # 配了映射：主模型即映射的 main（claude 是档名别名，其余是平台模型）。
        # 这条永远在快照/兜底扫描之前命中——映射任务的快照本就为空（见
        # docs/model-mapping.md「不再收窄子 Key 白名单」），随机兜底扫到 embedding
        # 模型的 bug 由这条短路堵掉。
        raw_mapping = getattr(task, "model_mapping", None)
        mapping = raw_mapping if isinstance(raw_mapping, dict) else None
        if mapping:
            norm = _migrate_model_mapping(getattr(task, "provider", None) or "", mapping)
            main = str(norm.get("main") or "").strip()
            if main:
                return main
        snap = getattr(task, "models_snapshot", None)
        models = snap if isinstance(snap, list) else []
        active = models[0] if models else ""
        if isinstance(active, str):
            active = active.strip()
        if active:
            return active
        # 没映射、快照空：旧版从 ``available_model_ids()``（无序 set）随机抓一个，
        # 抓到过 embedding 模型（gemini-embedding-001）。改成 sorted 确定性 + 跳过
        # 内部派生节点；不在这里再做模态过滤——能配到这里的只剩「无映射且无快照」
        # 的极旧任务，确定性本身已够。
        try:
            from rate_limiter import ModelClientPool
            from model_catalog import is_internal_model_id
            from db import PostgresClient
            import config as gateway_config

            key_id = task.api_key_id or task.parent_api_key_id
            if not key_id:
                return ""
            key_row = await PostgresClient.get_api_key_by_id(int(key_id))
            if not key_row or key_row.get("disabled") or not str(key_row.get("key") or "").strip():
                return ""
            api_key = str(key_row["key"])
            candidates = sorted(
                c for c in ModelClientPool.available_model_ids()
                if c and not is_internal_model_id(c)
            )
            for candidate in candidates:
                if await gateway_config.Config.api_key_allows_model(api_key, candidate):
                    return candidate
        except Exception:
            logger.warning("[user-platform] task {} default model resolve failed", task.id)
        return ""

    async def task_events(self, user_id: str, task_id: str, *, role: str | None = None):
        """Yield decoded runtime events for a task (async generator).

        Bridges the control plane's FollowNodeSession server stream into dicts the
        SSE route serializes. Raises ValueError when the task is missing or has no
        live runtime so the route can respond before opening the stream. Emits are
        also durably appended to ``mc_task_events`` so a reconnecting client can
        replay history (``list_task_events``) without re-running the agent.
        """
        task = await self._owned_task_or_raise(user_id, task_id, role)
        node_session_id = await self._live_node_session_id(task)
        client = get_local_node_client()
        try:
            iterator = client.follow_session_events(node_session_id)
            async for event in iterator:
                await self._persist_task_event(task.id, event)
                kind = str(event.get("kind") or "message")
                # A node result is terminal only when it actually reports a
                # successful zero-exit run. The old code treated *every* result
                # as finished, so an instant startup failure
                # (success=false/exit_code=1, e.g. no agent runtime installed)
                # was falsely rendered as “已完成”. Keep this idempotent with
                # node_server.task_finalize: use a DB-side non-terminal guard so
                # an SSE follower with a stale Task instance cannot overwrite a
                # result already finalized by the control service.
                if kind == "result":
                    succeeded = event.get("success") is True and int(event.get("exit_code") or 0) == 0
                    terminal_status = "finished" if succeeded else "error"
                    prev_status = task.status
                    updated = await Task.filter(
                        id=task.id, status__not_in=("finished", "error")
                    ).update(status=terminal_status)
                    if updated:
                        from tortoise.connection import connections

                        await connections.get("user_platform").execute_query(
                            "UPDATE mc_tasks SET completed_at=now() WHERE id=$1 AND completed_at IS NULL",
                            [task.id],
                        )
                        task.status = terminal_status
                        node_reason = _runtime_failure_reason(
                            str(event.get("error") or ""),
                            int(event.get("exit_code") or 0),
                        ) if not succeeded else None
                        await self._record_status_transition(
                            task.id, "status", terminal_status, frm=prev_status,
                            reason=node_reason or "node result success",
                        )
                        if succeeded:
                            # 会话真正跑成功：重置失败重试预算（auto_retry_count 归零，
                            # 下一次瞬态失败重新按 60s→300s 退避），分类标记一并清掉。
                            await self._reset_retry_budget(task)
                        if not succeeded:
                            # Carry the node's reason to the UI. Without this the
                            # detail page can only say "失败" with no cause, which
                            # is useless to the person who has to fix it.
                            await self._record_runtime_error(task, node_reason or "")
                        await self._disable_task_mcp_principal(task)
                        # finished/error parks the task child key too: the LLM
                        # gateway must refuse it until the task resumes.
                        await self._park_task_api_key(task)
                        # Push the new status to the follower immediately. Without
                        # this the badge only advanced when the page re-fetched the
                        # detail on the result frame — a visible lag on a task that
                        # just ended, and no signal at all for the states in
                        # between.
                        yield _status_frame(task, terminal_status)
                elif kind == "error" and task.status != "error":
                    prev_status = task.status
                    updated = await Task.filter(
                        id=task.id, status__not_in=("finished", "error")
                    ).update(status="error")
                    if updated:
                        task.status = "error"
                        await self._record_status_transition(
                            task.id, "status", "error", frm=prev_status,
                            reason=str(event.get("error") or "") or "stream error frame",
                        )
                        # error 帧同样落原因 + 分类（重试判定读这里；result 帧路径
                        # 走的是上面 _record_runtime_error 的分支）。
                        await self._record_runtime_error(
                            task, str(event.get("error") or "") or "stream error frame"
                        )
                        await self._disable_task_mcp_principal(task)
                        await self._park_task_api_key(task)
                        yield _status_frame(task, "error")
                # A turn starting/ending is what "运行中" means. The runtime
                # reports it as a structured frame with this event_type; forward
                # it as a status update so the badge tracks the real turn
                # boundary instead of waiting for the terminal result.
                elif kind == "structured" and str(event.get("event_type") or "") == "agent_turn_started":
                    if task.status != "processing":
                        prev_status = task.status
                        task.status = "processing"
                        await Task.filter(id=task.id).update(status="processing")
                        await self._record_status_transition(
                            task.id, "status", "processing", frm=prev_status,
                            reason="turn started",
                        )
                    # 轮次真的开跑了：失败重试预算归零——「同会话自动重试上限」按
                    # 连续失败计，成功恢复过一次的会话应该重新拥有完整预算。
                    await self._reset_retry_budget(task)
                    yield _status_frame(task, "processing")
                yield event
                if kind == "result":
                    return
        except NodeServerUnavailable:
            # Control plane unreachable while streaming. Surfacing it as an
            # ``error`` event (instead of a silent close) lets the page tell
            # the user "节点控制面暂不可用" and stop reconnecting, rather
            # than retrying forever with no visible reason. Not persisted to
            # ``mc_task_events`` — it is a transport condition, not a runtime
            # event; the generator yields it straight to the SSE serializer.
            #
            # ``transport: True`` marks it as an infrastructure condition rather
            # than a conversation turn failing. The page uses it to disable the
            # composer and show the reason in its own banner, instead of dropping
            # a red error card into the transcript — a card there reads as "this
            # turn failed", which is both wrong and impossible to reply to.
            yield {
                "kind": "error",
                "message": "节点控制面暂不可用，请确认节点服务已启动后重试",
                "transport": True,
            }
            return
        except RPCError as exc:
            if exc.code != Code.NOT_FOUND:
                raise
            # The binding vanished node-side while the task row still points
            # at it. Clear the stale handle and stop the stream rather than
            # surfacing a 500; the client reconnects through start/first
            # message, which re-dispatches a fresh session.
            await self._clear_stale_node_session(task, node_session_id, "not_found on follow events")
            return

    async def _next_event_seq(self, task_id: uuid.UUID) -> int:
        """Monotonic per-task sequence; starts at 1.

        Uses the shared ``mc_task_events_seq`` PG SEQUENCE so allocation is
        atomic across the gateway and node_server (both write
        ``mc_task_events``). Previously ``MAX(seq)+1`` raced across two
        connections, producing duplicate seqs that broke the ``(seq, id)``
        paging cursor (rows repeated or skipped at a page boundary inside a
        tie). The value is globally unique + monotonic; per-task it is not
        contiguous once other tasks consume seqs, but the ``seq < before``
        cursor only needs monotonic + unique, which holds. ``task_id`` is
        kept for the signature; it no longer scopes the allocation.
        """
        from tortoise.connection import connections

        rows = await connections.get("user_platform").execute_query_dict(
            "SELECT nextval('mc_task_events_seq')"
        )
        return int(rows[0]["nextval"])

    async def _record_status_transition(
        self,
        task_id: uuid.UUID | str,
        field: str,
        to_val: str,
        *,
        frm: str = "",
        reason: str | None = None,
        message_id: str | None = None,
        delivery_attempt: int | None = None,
    ) -> None:
        """Append one accepted state transition to ``mc_task_status_history``.

        Four state machines (``status``, ``workspace_state``, ``runtime_stage``,
        ``delivery_status``) are all mutable columns updated in place, so a task
        that ended somewhere unexpected left no path behind — only surviving
        timestamps to guess from. Every writer calls this right after its UPDATE
        lands so the path is replayable: which machine moved, from where to where,
        why, and (via ``source='gateway'``) which process moved it.

        Strictly best-effort and never raises: diagnostics must not abort the
        state change they describe. Call it only when the transition actually
        took effect — for conditional updates that means after checking the
        affected-row count, so history does not claim moves the machine rejected.
        """
        try:
            await TaskStatusHistory.create(
                id=uuid.uuid4(),
                task_id=task_id if isinstance(task_id, uuid.UUID) else uuid.UUID(str(task_id)),
                field=field[:32],
                from_val=(frm or "")[:64],
                to_val=(to_val or "")[:64],
                reason=(reason or None),
                source="gateway",
                message_id=(message_id or None),
                delivery_attempt=delivery_attempt,
            )
        except Exception:  # noqa: BLE001
            logger.debug(
                "[user-platform] status history {} {}→{} for task {} not recorded",
                field, frm or "?", to_val, task_id,
            )

    async def seed_history_from_items(
        self, task_id: uuid.UUID, items: list[dict]
    ) -> int:
        """把一份**已导入的外部会话历史**灌进任务的对话轨迹。

        采用外部编辑器会话（环境会话「同步为任务」）时调用。那条会话的对话早就
        发生了，平台只是刚给它一个任务身份；不灌的话任务详情页是空的——用户点了
        「同步为任务」却看到一片空白，会以为历史丢了。

        与 :meth:`_persist_user_input_item` 同款落库形状，但有三点不同：

        * 内容是**内联**的（``kind='item'`` + payload），不进 ClickHouse——这是
          历史回放，不是运行时事件，没有"内容与索引分家"的必要；
        * 条目原样来自环境 transcript 的显示副本，已经是 NormalizedItem，id 也已
          是稳定 id（工具 ``call_id`` / 消息 ``env:指纹``），前端 ``reduceItems``
          直接吃，不需要再归一；
        * ``seq`` 走 ``mc_task_events_seq``，与运行时同源——用户之后发的第一条消息、
          agent 的新回复都会排在它后面，顺序天然正确。

        best-effort：单条失败只记日志，不阻断采用（历史显示不全好过采用失败）。
        返回写入条数。
        """
        from .models_task import TaskEvent

        written = 0
        for item in items:
            if not isinstance(item, dict):
                continue
            try:
                seq = await self._next_event_seq(task_id)
                logical = str(item.get("id") or f"seed:{seq}")[:128]
                envelope: dict[str, Any] = {
                    "item": item,
                    "agent_id": "",
                    "runtime_seq": seq,
                    "logical_event_id": logical,
                }
                # 透传 canonical 字段：读路径与前端都按它们路由（工具名、阶段、
                # 状态），缺了工具卡会退化成无标题。
                for key in ("event_kind", "tool_name", "phase", "status"):
                    value = item.get(key)
                    if value:
                        envelope[key] = value
                # 用条目自身的时间戳，让"多久前"对得上——否则整段历史都显示"刚刚"。
                # Tortoise 的 auto_now_add 只在值为 None 时才填，显式给值会保留。
                epoch = item.get("created_at")
                created_at = (
                    datetime.fromtimestamp(int(epoch), tz=UTC).replace(tzinfo=None)
                    if isinstance(epoch, (int, float)) and epoch else None
                )
                await TaskEvent.create(
                    id=uuid.uuid4(),
                    task_id=task_id,
                    seq=seq,
                    kind="item",
                    event_type=str(item.get("type") or "agent_message")[:64],
                    logical_event_id=logical,
                    payload=envelope,
                    delivery_attempt=1,
                    **({"created_at": created_at} if created_at else {}),
                )
                written += 1
            except Exception as exc:  # noqa: BLE001 — 历史显示不全好过采用失败
                logger.info("[task] seed history item skipped for {}: {}", task_id, exc)
        return written

    async def _persist_user_input_item(
        self,
        task_id: uuid.UUID,
        text: str,
        *,
        client_message_id: str | None = None,
        delivery_status: str = "pending",
    ) -> TaskEvent:
        """Append the user's turn to the conversation trail.

        The runtime never echoes user input — it only reports what the agent did.
        So the user's own message has to be recorded here, in the same timeline
        and the same normalized ``item`` shape the node writes agent items in.
        Without it a reopened task shows answers with no questions above them.

        Content goes to ClickHouse ``task_messages`` and the PostgreSQL row keeps
        state + index: ``client_message_id``, ``logical_event_id`` (the join key),
        the delivery state machine, and its timestamps. The machine has to stay in
        PostgreSQL — it advances by conditional UPDATE, which ClickHouse cannot
        do — and the content has to leave, so a long conversation stops growing
        the table the machine is queried from. If ClickHouse is unavailable the
        payload is written inline instead, and the row is then indistinguishable
        from a pre-split one; the read path handles both without branching.

        ``client_message_id`` is the sender-minted end-to-end idempotency key
        (partial unique index ``uq_mc_task_events_client_message_id`` guards it);
        the delivery state machine starts at ``pending`` and advances via
        :meth:`_transition_message_status`. The public send/create paths always
        provide an id (generating one server-side for legacy clients); direct
        legacy callers without an id retain the historical NULL-id row shape.

        Best-effort for history, but the row itself is returned so the send path
        can react to ``IntegrityError`` (duplicate id) instead of double-sending.
        """
        text = (text or "").strip()
        if not text:
            raise ValueError("content_required")
        seq = await self._next_event_seq(task_id)
        item_id = client_message_id or f"user:{seq}"
        item = {"id": item_id, "type": "user_input", "text": text}
        stored_in_clickhouse = await task_message_store.insert_row(
            task_message_store.build_row(
                task_id=str(task_id),
                logical_event_id=item_id,
                seq=seq,
                item_type="user_input",
                item=item,
            )
        )
        try:
            return await TaskEvent.create(
                id=uuid.uuid4(),
                task_id=task_id,
                seq=seq,
                # 'item_ref' = content in ClickHouse; 'item' = content inline here.
                kind="item_ref" if stored_in_clickhouse else "item",
                event_type="user_input",
                logical_event_id=item_id,
                payload=None if stored_in_clickhouse else {"item": item, "agent_id": ""},
                client_message_id=client_message_id or None,
                delivery_status=delivery_status if client_message_id else None,
                delivery_attempt=1,
            )
        except IntegrityError:
            # Same (task_id, client_message_id) already persisted: the sender
            # retried. Return the existing row; the caller decides from its
            # delivery_status whether to (re)deliver or just report state.
            # Legacy NULL-id rows are outside the partial unique index: an
            # IntegrityError there is unrelated and must not collapse onto an
            # arbitrary NULL-id row.
            # The ClickHouse row inserted above is harmless on this path: it
            # carries the same logical_event_id and seq as the first attempt's,
            # so ReplacingMergeTree(version=seq) collapses the pair on merge and
            # FINAL reads see one frame either way.
            if not client_message_id:
                raise
            existing = await TaskEvent.get_or_none(
                task_id=task_id, client_message_id=client_message_id
            )
            if existing is not None:
                return existing
            raise

    # Allowed delivery-status transitions live in the shared module so the
    # gateway and node control service can never drift apart.
    from .message_status_machine import MESSAGE_STATUS_TRANSITIONS as _MESSAGE_STATUS_TRANSITIONS

    _DISPATCHING_STALE_SECONDS = 120

    async def _transition_message_status(
        self,
        task_id: uuid.UUID,
        client_message_id: str,
        to_status: str,
        *,
        delivery_attempt: int | None = None,
        failure_reason: str | None = None,
    ) -> bool:
        """Advance one message's delivery_status through the allowed transitions.

        Conditional single-statement update: only rows currently in a state that
        may move to ``to_status`` are touched, so a replayed ACK or a race
        between the SSE consumer and the send path can never regress the state
        machine. Terminal states (completed/cancelled/failed) are only left by
        an explicit same-id re-send (→ pending). Returns whether the row moved.

        A move is appended to ``mc_task_status_history`` so a stuck message can be
        replayed after the fact. The pre-image is read before the update (same
        connection, cheap indexed lookup) purely for that trail; the update itself
        stays conditional on ``from_states`` and is what actually gates the move,
        so a lost race just means history records the state it saw.
        """
        # Reverse index: which states may transition INTO to_status.
        from_states = [
            state for state, targets in self._MESSAGE_STATUS_TRANSITIONS.items()
            if to_status in targets
        ]
        if not from_states:
            return False
        payload: dict[str, object] = {"delivery_status": to_status}
        # mc_* 表按朴素 UTC（use_tz=False，见 database.py 注释）。
        now = _utcnow()
        if to_status == "received":
            payload["received_at"] = now
        elif to_status == "running":
            payload["started_at"] = now
        elif to_status in ("completed", "cancelled"):
            payload["completed_at"] = now
        if failure_reason is not None:
            payload["failure_reason"] = failure_reason
        previous = await TaskEvent.filter(
            task_id=task_id, client_message_id=client_message_id
        ).values_list("delivery_status", flat=True)
        updated = await TaskEvent.filter(
            task_id=task_id,
            client_message_id=client_message_id,
            # 迟到的旧 attempt ACK 不推进新 attempt 的状态：重试后 attempt 已
            # 递增，旧帧（若节点还持有）会被这里挡住。
            **({"delivery_attempt": int(delivery_attempt)} if delivery_attempt else {}),
            delivery_status__in=from_states,
        ).update(**payload)
        if updated > 0:
            await self._record_status_transition(
                task_id,
                "delivery_status",
                to_status,
                frm=str(previous[0] or "") if previous else "",
                reason=failure_reason,
                message_id=client_message_id,
                delivery_attempt=int(delivery_attempt) if delivery_attempt else None,
            )
        return updated > 0

    async def _persist_task_event(self, task_id: uuid.UUID, event: dict) -> None:
        """Persist a live-stream event that node_server does not already record.

        Conversation items (``structured``) are written by node_server at the
        single upstream choke point, so they land whether or not a browser is
        following — recording them again here would double every row. Raw
        ``output`` is the same runtime NDJSON a second time. Both are skipped;
        what remains are transport-level conditions worth keeping in history.

        ``seq`` is allocated per write from the table's current maximum, not
        cached and self-incremented from the value read when the stream opened.
        node_server writes to the same table concurrently, so a cached counter
        drifted into seq values the node had already used: duplicates broke the
        strict ordering that ``list_task_events``' ``seq < before`` cursor relies
        on, which is how a row could reappear on the next page or be skipped.
        """
        kind = str(event.get("kind") or "message")
        if kind in ("structured", "output"):
            return
        payload = event.get("payload") if isinstance(event.get("payload"), (dict, list)) else dict(event)
        try:
            import json

            blob = json.dumps(payload, ensure_ascii=False, default=str)
            if len(blob) > 256 * 1024:  # 256 KiB cap per event
                payload = {"truncated": True, "kind": kind, "size": len(blob)}
        except Exception:
            payload = {"kind": kind}
        try:
            await TaskEvent.create(
                id=uuid.uuid4(),
                task_id=task_id,
                seq=await self._next_event_seq(task_id),
                kind=kind,
                event_type=str(event.get("event_type") or ""),
                payload=payload,
            )
        except Exception:
            # Persistence must never break the live stream.
            logger.exception("[user-platform] task {} event persist failed", task_id)

    async def list_task_events(
        self,
        user_id: str,
        task_id: str,
        *,
        before: int | None = None,
        limit: int = 50,
        role: str | None = None,
    ) -> dict:
        """Paginate persisted events for conversation replay (newest-first cursor).

        ``before`` is an exclusive ``seq`` upper bound; the caller pages backward
        by passing the oldest seq seen so far. Returns rows oldest-first for
        direct render, plus the next cursor.

        PostgreSQL is paged, not ClickHouse, because it is the *ordered index* over
        everything a replay must show: conversation frames sit interleaved with
        transport rows (stage / error / message) that exist only here, so paging the
        content store would silently drop them from history. What ClickHouse
        supplies is the content for the ``item_ref`` rows on the page, fetched in one
        batch by ``logical_event_id``.

        ``id`` breaks ties in the ordering. ``seq`` now comes from a shared
        ``mc_task_events_seq`` sequence so ties no longer occur, but rows written
        before that change can still share a value; with only ``seq`` to sort by,
        Postgres was free to return tied rows in a different order on each query,
        and a page boundary landing inside a tie could repeat a row on the next
        page or skip it. Sorting by ``(seq, id)`` keeps paging stable over them.
        """
        task = await self._owned_task(user_id, task_id, role)
        if task is None:
            return {"rows": [], "next_before": None}
        limit = max(1, min(limit, 200))
        query = TaskEvent.filter(task_id=task.id)
        if before is not None:
            query = query.filter(seq__lt=before)
        rows = await query.order_by("-seq", "-id").limit(limit)
        rows_list = [r for r in rows]
        # The cursor advances over raw rows, before any collapsing below, so a
        # page always consumes exactly ``limit`` rows of the index and the caller
        # cannot loop forever on a page that collapsed to fewer items.
        next_before = rows_list[-1].seq if len(rows_list) == limit else None
        ordered = list(reversed(rows_list))  # oldest-first for render

        contents = await self._load_frame_contents(task.id, ordered)
        seen_logical: set[str] = set()
        out: list[dict] = []
        for r in ordered:
            logical = str(r.logical_event_id or "")
            payload = r.payload
            if payload is None and logical:
                # Content lives in ClickHouse. Every frame of this logical item is
                # merged, not just the ones whose seq fell inside this page — a
                # page boundary between a tool call's opening and closing frame
                # would otherwise render an untitled card missing its input.
                payload = contents.get(logical)
                if payload is None:
                    # ClickHouse unreachable or the frame never landed. Say so
                    # rather than dropping the turn: an empty gap in a transcript
                    # reads as data loss, a marked one reads as a degraded store.
                    payload = {
                        "item": {
                            "id": logical,
                            "type": r.event_type or "agent_message",
                            "content_unavailable": True,
                        },
                        "agent_id": "",
                        "logical_event_id": logical,
                    }
            if logical:
                # One entry per logical item. Append-only means the index holds a
                # row per frame, and each resolves to the same merged content, so
                # emitting them all would repeat the bubble once per frame. The
                # first (lowest seq) row wins, which places the item where it
                # started in the conversation.
                if logical in seen_logical:
                    continue
                seen_logical.add(logical)
            out.append(
                {
                    "seq": r.seq,
                    "kind": r.kind,
                    "event_type": r.event_type,
                    "logical_event_id": r.logical_event_id,
                    "payload": self._backfill_canonical_envelope(payload),
                    "client_message_id": r.client_message_id,
                    "delivery_status": r.delivery_status,
                    "delivery_attempt": int(r.delivery_attempt or 1),
                    "failure_reason": r.failure_reason,
                    "created_at": r.created_at.isoformat() if r.created_at else None,
                }
            )
        return {"rows": out, "next_before": next_before}

    @staticmethod
    async def _load_frame_contents(task_id: uuid.UUID, rows: list) -> dict[str, dict]:
        """Merge the ClickHouse frames behind a page's ``item_ref`` rows.

        Only rows with a NULL ``payload`` need it — a non-NULL payload means the
        content is inline (written before the split, or while ClickHouse was
        down), and re-fetching it would be both wasteful and wrong. Returns
        ``logical_event_id`` → merged envelope; a missing key means the content
        could not be loaded, which the caller renders as unavailable rather than
        as an empty turn.
        """
        wanted = [
            str(r.logical_event_id)
            for r in rows
            if r.payload is None and r.logical_event_id
        ]
        if not wanted:
            return {}
        try:
            grouped = await task_message_store.fetch_by_logical_ids(str(task_id), wanted)
        except Exception:  # noqa: BLE001
            # fetch_by_logical_ids already degrades internally; this is the
            # backstop so a replay never fails outright on a content-store fault.
            logger.exception("[user-platform] task {} frame content load failed", task_id)
            return {}
        merged: dict[str, dict] = {}
        for logical, frames in grouped.items():
            envelope = task_message_store.merge_frames(frames)
            if envelope is not None:
                merged[logical] = envelope
        return merged

    @staticmethod
    def _backfill_canonical_envelope(payload: object) -> object:
        """Project the canonical envelope onto rows written before it existed.

        New rows carry ``logical_event_id``/``event_kind``/``tool_name``/
        ``subagent_id`` top-level in the payload; old rows only have the legacy
        ``agent_id`` alias and the raw item. The frontend routes on
        ``subagent_id`` alone (empty = root transcript, non-empty = sub-agent
        detail), so the derivation happens here, once, at the read boundary —
        never in the client. Rows that already carry the canonical fields pass
        through untouched; non-item payloads (transport conditions, usage rows)
        are returned verbatim.
        """
        if not isinstance(payload, dict) or not isinstance(payload.get("item"), dict):
            return payload
        if payload.get("subagent_id") is not None:
            return payload
        projected = dict(payload)
        projected["subagent_id"] = str(payload.get("agent_id") or "")
        projected["compat_derived"] = True
        return projected

    async def task_stats(self, user_id: str, task_id: str, *, role: str | None = None) -> dict:
        """最新一条消息的 token 用量（不是任务累计）。

        用户看这个数想知道「这轮上下文用了多少」，累计值回答不了（跑得越久越大，
        与当前这轮无关）。与对话区进度圈同口径——从事件行倒序找到第一条带 usage
        的 assistant 帧即止，主 agent 与子 agent 各自独立。
        """
        task = await self._owned_task(user_id, task_id, role)
        if task is None:
            return {}
        return await self._latest_message_usage(task.id)

    async def _latest_message_usage(self, task_id: uuid.UUID) -> dict:
        """倒序扫事件行，取最新一条带 usage 的帧（主 agent）。找不到返回空 dict。"""
        rows = await TaskEvent.filter(task_id=task_id).order_by("-seq", "-id").limit(40)
        contents: dict = {}
        # 内联 payload 的行直接读；item_ref 行（内容在 ClickHouse）批量取一次。
        logicals = [str(r.logical_event_id) for r in rows if r.payload is None and r.logical_event_id]
        if logicals:
            contents = await self._load_frame_contents(task_id, rows)
        for r in rows:
            payload = r.payload if r.payload is not None else contents.get(str(r.logical_event_id or ""))
            if not isinstance(payload, dict):
                continue
            item = payload.get("item")
            if not isinstance(item, dict):
                continue
            usage = item.get("usage")
            if not isinstance(usage, dict):
                continue
            return {
                "input_tokens": int(usage.get("input") or 0),
                "output_tokens": int(usage.get("output") or 0),
                "total_tokens": int(usage.get("total") or 0),
                "cache_read_tokens": int(usage.get("cache_read") or 0),
                "cache_creation_tokens": int(usage.get("cache_creation") or 0),
                "model": str(item.get("model") or ""),
            }
        return {}

    async def task_workspace_node_session_id(
        self, user_id: str, task_id: str, *, role: str | None = None
    ) -> str:
        """Resolve an owned Task's live session for workspace transports.

        The Task's workspace directory survives stop/delete of its runtime, but
        the files and terminal tunnel needs a live node session to address it.
        Callers map ``runtime_not_bound`` to a 409 and may restart the Task to
        reuse the same persistent workspace.
        """
        task = await self._owned_task_or_raise(user_id, task_id, role)
        return await self._live_node_session_id(task)

    async def disable_task_api_key(
        self, user_id: str, task_id: str, *, role: str | None = None
    ) -> dict:
        """Disable the Task's current child key (owner only).

        The key row is retained disabled so historical request-log lineage
        remains resolvable. A stopped Task keeps its key; this is only called
        by the explicit disable endpoint.
        """
        task = await self._owned_task_or_raise(user_id, task_id, role)
        from db import PostgresClient

        result = await PostgresClient.disable_task_api_key(str(task.id), str(task.user_id))
        if result is None:
            raise ValueError("task_key_not_found")
        # Without this the disabled key keeps authenticating from the stale
        # snapshot until the 60s reconcile — a revoke that does not revoke.
        await self._refresh_api_key_snapshot()
        return result

    async def rotate_task_api_key(
        self, user_id: str, task_id: str, *, role: str | None = None
    ) -> dict:
        """Stage a replacement task key and push it to the live runtime.

        The DB stages the new key with the old key still enabled, then we push
        the new LLM config to the live node session. Only on a successful
        configure do we disable the old key. A node-config failure (or an
        offline runtime) rolls back: the Task keeps its old key and the
        replacement is disabled.
        """
        task = await self._owned_task_or_raise(user_id, task_id, role)
        from db import PostgresClient

        staged = await PostgresClient.rotate_task_api_key(str(task.id), str(task.user_id))
        if staged is None:
            raise ValueError("task_key_not_found")
        old_key_id = staged.get("old_key_id")
        new_key_id = staged.get("new_key_id")
        # The replacement must be resolvable by auth before the runtime is told
        # to use it, or the first request on the new key 401s.
        await self._refresh_api_key_snapshot()
        # Best-effort live runtime reconfigure. If the runtime is offline the
        # Task keeps its old key; the staged replacement is rolled back.
        node_session_id = (task.node_session_id or "").strip()
        llm = await self._task_llm_config({}, task, staged["key"])
        if node_session_id:
            try:
                client = get_local_node_client()
                await client.configure_node_session_llm(node_session_id, llm)
            except Exception:
                logger.exception(
                    "[user-platform] task {} key rotation node-config failed; rolling back",
                    task.id,
                )
                if new_key_id is not None:
                    await PostgresClient.disable_api_key_by_id(new_key_id)
                if old_key_id is not None:
                    await PostgresClient.restore_task_api_key_id(
                        str(task.id), str(task.user_id), old_key_id
                    )
                await self._refresh_api_key_snapshot()
                raise ValueError("runtime_not_bound")
        # Runtime acked (or no live runtime to reconfigure): disable the old key.
        if old_key_id is not None and old_key_id != new_key_id:
            await PostgresClient.disable_api_key_by_id(old_key_id)
            await self._refresh_api_key_snapshot()
        return {
            "task_id": str(task.id),
            "key_id": new_key_id,
            "key": staged["key"],
            "key_masked": staged["key_masked"],
            "version": staged["version"],
            "expires_at": staged["expires_at"],
            "usage_limit": staged["usage_limit"],
        }



def _safe_subdir(name: str | None) -> str:
    """Sanitize a project name into a workspace-safe single path segment.

    The node clones associated repos into ``<workDir>/<subdir>``, so the value
    must not escape the workspace: path separators, ``..`` and control chars are
    replaced. Falls back to ``dep`` when nothing usable remains.
    """
    raw = (name or "").strip()
    cleaned = []
    for ch in raw:
        if ch.isalnum() or ch in "-_.":
            cleaned.append(ch)
        elif ch.isspace():
            cleaned.append("-")
    slug = "".join(cleaned).strip(".-_")
    # Reject traversal remnants like ".." after stripping separators.
    while ".." in slug:
        slug = slug.replace("..", ".")
    slug = slug.strip(".-_")
    return slug[:128] or "dep"


async def resolve_env_ref_to_agent_row(env_ref: str, owner_user_id: str | None = None):
    """把「环境引用」解析成 agents 行（TaskEnvironment 形态）。

    兼容三种形态（2026-11-21 目录标识切换）：
    * ``agent-<int_id>``（新形态，节点目录名）→ 按 agents.id 查；
    * 旧 env uuid → 按 agents.env_id 查（历史快照/历史目录兼容）；
    * 其它 → None。
    ``owner_user_id`` 提供时追加归属过滤（TaskEnvironment 语义）。查不到 → None。
    """
    ref = str(env_ref or "").strip()
    if not ref:
        return None
    from .models_environment import TaskEnvironment

    aid = ref[6:] if ref.startswith("agent-") else ""
    env_uuid: uuid.UUID | None = None
    if aid.isdigit():
        env_str = await _agent_env_uuid_async(int(aid))
        env_uuid = _maybe_uuid(env_str)
    else:
        env_uuid = _maybe_uuid(ref)
    if env_uuid is None:
        return None
    qs = TaskEnvironment.filter(id=env_uuid)
    if owner_user_id:
        qs = qs.filter(user_id=str(owner_user_id))
    return await qs.first()


async def _agent_env_uuid_async(agent_id: int | str) -> str:
    """agent int id → 该行 env_id（uuid 串）。查不到 → 空串。

    目录标识切换的桥：TaskEnvironment 的 pk 仍是 agents.env_id（节点历史身份），
    按 agent-N 形态解析回行要用它。"""
    from db import PostgresClient

    if not PostgresClient.pool:
        return ""
    async with PostgresClient.pool.acquire() as conn:
        row = await conn.fetchrow("SELECT env_id FROM agents WHERE id=$1", int(agent_id))
    return str(row["env_id"]) if row and row.get("env_id") else ""


def _maybe_uuid(value: Any) -> uuid.UUID | None:
    if not value:
        return None
    try:
        return uuid.UUID(str(value))
    except (ValueError, TypeError):
        return None


# ── 节点目录标识（2026-11-21 定案：env_id 值退役，目录按 agent 身份落）───────
#
# 历史形态：节点磁盘 envs/<env_uuid>/，env_uuid 是「环境实体」的 uuid。D6 合并后
# 环境实体=agents 行，这个 uuid 与 agent 的 int id 平行存在、靠 agents.env_id 列
# 关联——同一身份两套 id，读代码的人要来回翻译（用户定案：删）。
#
# 新形态：节点目录 envs/agent-<int_id>/，直接用 agent 的 int id。节点协议字段名
# 仍是 envId/env_id（节点二进制不动），只是值换成新标识。存量旧 uuid 目录成孤儿
# （磁盘浪费，agent 新目录自动重建 clone；测试环境无所谓）。
#
# git 代理同步适配：_resolve_environment 接收两种形态（旧 uuid 兼容 + agent-N 新）。
def node_env_ref_for_agent(agent_id: int | str | None) -> str:
    """agent 的节点目录标识：``agent-<int_id>``。id 缺失 → 空串（调用方跳过）。"""
    aid = str(agent_id or "").strip()
    if not aid.isdigit():
        return ""
    return f"agent-{aid}"


async def node_env_ref_for_task(task: "Task") -> str:
    """任务会话的节点目录标识（下发 session.envId / 环境管理的值）。

    有 agent → ``agent-<id>``；无 agent（评审/隔离/历史）→ 维持快照里的旧
    env uuid（这些形态没有 agent 目录可对应，历史行为不变）。
    """
    ref = node_env_ref_for_agent(getattr(task, "agent_id", None))
    if ref:
        return ref
    cfg = task.config_snapshot if isinstance(task.config_snapshot, dict) else {}
    return str(cfg.get("env_id") or "").strip()


# ── 任务频道的共享 follower ──────────────────────────────────────────────
# 一个任务同时只能有一个 ``task_events`` 驱动者：多端订阅（SSE / 统一 WS）都要
# 能看到事件，但同一个任务若被驱动两次，同一条事件会在统一 hub 上重复扇出、
# transport 行也会重复落库。引用计数：首个订阅者拉起，最后一个退订收线。
_task_followers: dict[str, dict[str, Any]] = {}


async def acquire_task_follower(task_id: str, user_id: str, role: str | None) -> None:
    """为 ``task_id`` 争取一个共享驱动者；已有活着的就只加引用。"""
    entry = _task_followers.get(task_id)
    if entry is None:
        entry = {"refs": 0, "task": None}
        _task_followers[task_id] = entry
    entry["refs"] += 1
    if entry["task"] is None or entry["task"].done():
        entry["task"] = asyncio.create_task(_drive_task_follower(task_id, user_id, role))


def release_task_follower(task_id: str) -> None:
    """退订一个任务频道；引用归零即收线（不留无人看的 node 流）。"""
    entry = _task_followers.get(task_id)
    if entry is None:
        return
    entry["refs"] -= 1
    if entry["refs"] <= 0:
        task = entry.get("task")
        _task_followers.pop(task_id, None)
        if task is not None and not task.done():
            task.cancel()


async def _drive_task_follower(task_id: str, user_id: str, role: str | None) -> None:
    """驱动 task_events 并把每个事件扇到统一 hub（channel="task"）。"""
    try:
        async for event in task_service.task_events(user_id, task_id, role=role):
            try:
                from agent_service_v2 import realtime

                await realtime.publish("task", task_id, event)
            except Exception:  # noqa: BLE001 — 扇出失败不影响事件本身
                pass
    except asyncio.CancelledError:
        raise
    except ValueError as exc:
        # runtime_not_bound / task_not_found：live 流起不来。订阅方已经拿到
        # 历史快照，这里补一条可见的错误帧而不是静默收线（§3.3 错误必达）。
        try:
            from agent_service_v2 import realtime

            await realtime.publish("task", task_id, {"kind": "error", "payload": {"message": str(exc)}})
        except Exception:  # noqa: BLE001
            pass
    except Exception:
        logger.exception("[task-follower] {} 驱动失败", task_id)
    finally:
        entry = _task_followers.get(task_id)
        if entry is not None and entry.get("task") is asyncio.current_task():
            entry["task"] = None


task_service = TaskService()
