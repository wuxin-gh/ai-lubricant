"""内置（lubricant）智能体的服务端 git 仓库绑定。

内置智能体跑在本服务进程里，工作根就是 ``data/agents/<id>/``（见
file_memory.agent_root 与 tools.run_dir），没有节点、没有 ``envs/<env_id>/``。
所以「内置 runtime 绑定 git 仓库」的落地方式和编辑器 runtime 完全不同：

* 编辑器：平台在**节点**上 clone 到 ``<节点工作根>/envs/<env_id>/repo``；
* 内置：平台在**本服务端** clone 到 ``data/agents/<id>/<仓库名>/``，
  仓库是 agent_root 的下一层子目录（多仓支持），``code_run``/文件工具的根
  仍在 agent_root——agent 在里面 cd 进任意仓库子目录。

凭据走人名下的 GitIdentity（平台不管仓库权限，token 能不能拉由远端 ACL 决定）。
安全红线：**token 绝不落盘**——clone 用一次性注入（extraHeader / 临时 URL），
完成后把 origin 改回无凭据的干净地址；仓库在 agent_root 之下，agent 能
file_read 到 ``.git/config``，所以那里必须没有 token。

多 git 配置：事实源是 ``mc_agent_git_repos``（AgentGitRepo），本模块提供
per-config 的准备（provision）与删除（remove）原语 + 聚合循环包装。
状态复用同套 provision_state/provision_error 三态，写在配置行上。
"""
from __future__ import annotations

import asyncio
import os
import re
import shutil
import uuid
from datetime import datetime
from pathlib import Path
from urllib.parse import quote, urlsplit, urlunsplit

from loguru import logger

try:
    from proc_window import no_window_flags
except ImportError:  # server/ 不在 sys.path（单文件测试/工具）：本地兜底
    import subprocess as _sp, os as _os

    def no_window_flags() -> int:  # type: ignore[misc]
        return (_sp.CREATE_NO_WINDOW | _sp.CREATE_NEW_PROCESS_GROUP  # type: ignore[attr-defined]
                if _os.name == "nt" else 0)


# clone 超时：内置仓库通常是中小项目，10 分钟兜住慢网；超时置 failed 可重试。
_CLONE_TIMEOUT_SECONDS = 600
_REPO_DIRNAME = "repo"

# 子目录名（仓库配置 name）：单段安全字符。语义与节点 safeSubdirSegment、
# 服务端 task_service._safe_subdir 同口径——绝不允许分隔符 / .. / 空白。
_SAFE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


def safe_repo_name(name: str) -> str:
    """清洗一个 git 配置的子目录名；不合法抛 ValueError。

    只接受单段、无空白、不以 .-_ 开头的 [A-Za-z0-9._-]（≤64 字符）——
    这个名字既当目录名又当节点 REMOVE_REPO 的 target，必须同口径校验。
    """
    text = (name or "").strip()
    if not _SAFE_NAME_RE.match(text):
        raise ValueError(f"仓库子目录名不合法：{text!r}（只允许字母数字._-，不以符号开头）")
    return text


def repo_name_from_url(repo_url: str) -> str:
    """从仓库 URL basename 派生子目录名（foo.git→foo）；派生不出回落 ``repo``。"""
    url = (repo_url or "").strip().rstrip("/")
    base = url.rsplit("/", 1)[-1] if url else ""
    if base.endswith(".git"):
        base = base[:-4]
    base = (base or "").strip()
    try:
        return safe_repo_name(base)
    except ValueError:
        return "repo"


async def unique_repo_name(agent_id: int, desired: str) -> str:
    """在 (agent_id, name) 唯一约束下给 desired 找空位（冲突加 -2/-3… 后缀）。"""
    from user_platform.models_environment import AgentGitRepo

    base = safe_repo_name(desired)
    candidate, seq = base, 1
    while await AgentGitRepo.filter(agent_id=agent_id, name=candidate).exists():
        seq += 1
        candidate = f"{base}-{seq}"
        if len(candidate) > 64:
            candidate = f"{base[:60]}-{seq}"
    return candidate


def repo_dir_for(agent_id: int, name: str = _REPO_DIRNAME) -> Path:
    """内置智能体某仓库配置的目录（agent_root 下一层子目录，随记忆目录同级）。

    ``name`` 缺省回落历史单仓目录名 ``repo``——存量调用（cdp_chat_service 等）
    不传 name 时行为不变；多仓链路必须显式传配置行的 name。
    """
    from agent_service_v2.file_memory import agent_root

    return agent_root(int(agent_id)) / safe_repo_name(name)


def _https_clone_url(repo_url: str) -> str:
    """归一为可注入凭据的 https 地址；git@ SSH 形态不支持（服务端没有密钥管理）。"""
    url = (repo_url or "").strip()
    if url.startswith("git@"):
        return ""
    if not url.startswith(("https://", "http://")):
        return ""
    if not url.endswith(".git"):
        url = url + ".git"
    return url


def _with_credentials(url: str, username: str, token: str) -> str:
    """把凭据注入 userinfo 段（仅存在于这一条命令的参数里，不落任何文件）。"""
    parts = urlsplit(url)
    user = quote(username or "oauth2", safe="")
    secret = quote(token, safe="")
    netloc = f"{user}:{secret}@{parts.netloc}"
    return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))


def _redact(text: str) -> str:
    """洗掉 URL userinfo 里的凭据——错误文本可能整条带 token 的 URL。"""
    text = re.sub(r"://[^/@\s]*@", "://", text or "")
    return re.sub(r"(?i)(token|password|auth)=([^&\s]+)", r"\1=[redacted]", text)


async def _run_git(*args: str, cwd: str | None = None, timeout: float = 60) -> tuple[int, str]:
    env = {
        **os.environ,
        # 无终端环境绝不允许弹密码提示（挂了就是失败，别占死事件循环）。
        "GIT_TERMINAL_PROMPT": "0",
        "GCM_INTERACTIVE": "never",
        # 服务端目录属主可能变化（容器/CI），跳过 ownership 校验。
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": "safe.directory",
        "GIT_CONFIG_VALUE_0": "*",
    }
    try:
        proc = await asyncio.create_subprocess_exec(
            "git", *args,
            cwd=cwd,
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            creationflags=no_window_flags(),
        )
    except FileNotFoundError:
        return 127, "git 未安装"
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        return 124, f"git {args[0] if args else ''} 超时"
    text = (out or b"").decode("utf-8", errors="replace")
    return int(proc.returncode or 0), _redact(text)


async def _resolve_credential(identity_id: str, owner_uid: str) -> tuple[str, str] | None:
    """取 owner 名下这份 GitIdentity 的 (username, token)；不属于 owner / 缺失 → None。

    所有权在这里二次硬校验：入参 identity_id 来自智能体行（可能是管理员代建的），
    clone 用的却是真 token，必须确认它归这个智能体的 owner。
    """
    from user_platform.models_git import GitIdentity

    try:
        iid = uuid.UUID(str(identity_id))
    except (TypeError, ValueError):
        return None
    row = await GitIdentity.get_or_none(id=iid)
    if row is None or str(row.user_id) != str(owner_uid):
        return None
    token = (row.access_token or "").strip()
    if not token:
        return None
    return (row.username or "oauth2"), token


async def _link_repo_registry(repo_url: str, *, agent_id: int, name: str, owner_uid: str) -> None:
    """把仓库挂到独立注册表 ``mc_git_repos`` 并回写配置行 ``repo_id``（best-effort）。

    跨用户按归一 URL 去重：命中复用（简介已存在则零成本），未命中建行并后台
    生成简介。这里补挂是因为 queryset ``.update()`` 不发 post_save 信号——
    绑定更新走 update（含换 URL）时信号挂不上，provision 链路是最后兜底。
    失败只记日志，绝不影响 provision 主流程。
    """
    from user_platform.models_environment import AgentGitRepo, find_or_create_repo

    try:
        reg, _ = await find_or_create_repo(repo_url, owner_user_id=owner_uid or None)
    except Exception as exc:  # noqa: BLE001 — 注册表挂接失败不影响 clone
        logger.warning("[builtin-git] registry link failed agent=%s name=%s: %s", agent_id, name, exc)
        return
    try:
        await AgentGitRepo.filter(agent_id=agent_id, name=name).exclude(
            repo_id=reg.id
        ).update(repo_id=reg.id)
    except Exception as exc:  # noqa: BLE001 — repo_id 回写失败只影响简介展示
        logger.warning("[builtin-git] repo_id backfill failed agent=%s name=%s: %s", agent_id, name, exc)


async def provision_builtin_repo(agent_id: int, *, caller_owner: str, row: dict) -> dict:
    """按 agents 行（repo_url + git_identity_id）把主仓库 clone 到 data/agents/<id>/<name>。

    主仓目录名取 repo URL basename（旧数据此前落在 repo/，首次准备时惰性迁移
    改名——本地改动全保留）。多 git 配置的逐仓循环走 :func:`provision_all_builtin`；
    本函数保留 agents 行签名，作为单仓语义的主入口（create/update/provision 端点）。

    幂等：目标目录已是 git 工作树就只做 fetch 更新；半成品目录先删再 clone。
    返回 ``{"ok": bool, "state": "ready|failed|skipped", "error": str, "name": str}``，
    并把状态写回 agents 行的 provision_state/provision_error 与主仓配置行。
    """
    from user_platform.models_environment import TaskEnvironment

    repo_url = str(row.get("repo_url") or "").strip()
    identity_id = str(row.get("git_identity_id") or "").strip()
    if not repo_url:
        return {"ok": True, "state": "skipped", "error": "", "name": ""}
    name = repo_name_from_url(repo_url)
    target = repo_dir_for(agent_id, name)
    clean_url = _https_clone_url(repo_url)
    # 注册表挂接（跨用户去重 + AI 简介触发）放在 clone 前：简介生成不阻塞 clone。
    await _link_repo_registry(repo_url, agent_id=agent_id, name=name, owner_uid=caller_owner)

    raw_env = row.get("env_id")
    env_uuid = raw_env if isinstance(raw_env, uuid.UUID) else uuid.UUID(str(raw_env)) if raw_env else None

    async def _finish(state: str, error: str = "") -> dict:
        if env_uuid is not None:
            try:
                await TaskEnvironment.filter(id=env_uuid).update(
                    provision_state=state, provision_error=error or None
                )
            except Exception:  # noqa: BLE001 — 状态写回失败只影响展示，不掩盖 clone 结果
                logger.warning("[builtin-git] provision state write failed agent=%s", agent_id)
        await _update_config_state(agent_id, name, state, error)
        return {"ok": state == "ready", "state": state, "error": error, "name": name}

    if not clean_url:
        return await _finish("failed", "内置智能体只支持 https 仓库地址（git@ SSH 不支持）")
    # 公开仓库不需要身份：无 token 直接 clone。绑了身份则按 owner 校验后注入凭据。
    username, token = "", ""
    if identity_id:
        cred = await _resolve_credential(identity_id, caller_owner)
        if cred is None:
            return await _finish(
                "failed", "Git 身份不存在、不属于该智能体 owner，或缺少 access token"
            )
        username, token = cred

    target.parent.mkdir(parents=True, exist_ok=True)
    # 存量惰性迁移：旧单仓目录 repo/ 在而目标 <name>/ 不在 → 整体改名（保住改动）。
    legacy = target.parent / _REPO_DIRNAME
    if (legacy / ".git").exists() and not target.exists():
        try:
            legacy.replace(target)
            logger.info("[builtin-git] legacy repo/ migrated to %s agent=%s", name, agent_id)
        except OSError as exc:
            logger.warning("[builtin-git] legacy migrate failed agent=%s: %s", agent_id, exc)
    # 已是完整工作树：fetch 一下就算成功（不重 clone，保住 agent 之前的工作）。
    # fetch 用注入凭据的 URL 作一次性参数（不写进 .git/config，与 clone 同口径）。
    if (target / ".git").exists():
        fetch_url = _with_credentials(clean_url, username, token) if token else clean_url
        code, out = await _run_git(
            "fetch", "--quiet", "--all", "--prune", fetch_url,
            cwd=str(target), timeout=_CLONE_TIMEOUT_SECONDS,
        )
        if code != 0:
            logger.warning("[builtin-git] fetch failed agent=%s: %s", agent_id, out[:300])
        return await _finish("ready")

    # 半成品残留（上次中断）：删掉重来。
    if target.exists():
        shutil.rmtree(target, ignore_errors=True)
    staging = target.parent / f".{_REPO_DIRNAME}-tmp-{uuid.uuid4().hex[:8]}"
    if staging.exists():
        shutil.rmtree(staging, ignore_errors=True)

    auth_url = _with_credentials(clean_url, username, token) if token else clean_url
    code, out = await _run_git(
        "clone", "--quiet", auth_url, str(staging),
        timeout=_CLONE_TIMEOUT_SECONDS,
    )
    if code != 0:
        shutil.rmtree(staging, ignore_errors=True)
        return await _finish("failed", f"clone 失败：{out.strip()[:300]}")

    # token 绝不留盘：origin 改回干净地址（agent 能读到 .git/config）。
    code, out = await _run_git("remote", "set-url", "origin", clean_url, cwd=str(staging), timeout=30)
    if code != 0:
        shutil.rmtree(staging, ignore_errors=True)
        return await _finish("failed", f"清理凭据失败：{out.strip()[:200]}")

    try:
        staging.replace(target)
    except OSError as exc:
        shutil.rmtree(staging, ignore_errors=True)
        return await _finish("failed", f"落位失败：{exc}")
    logger.info("[builtin-git] provisioned agent=%s repo=%s name=%s", agent_id, clean_url, name)
    return await _finish("ready")


async def _update_config_state(agent_id: int, name: str, state: str, error: str) -> None:
    """把准备结果写回对应配置行（行不存在 = 单仓行未回填的老路径，忽略）。"""
    from user_platform.models_environment import AgentGitRepo

    try:
        await AgentGitRepo.filter(agent_id=agent_id, name=name).update(
            provision_state=state, provision_error=error or None,
            provisioned_at=datetime.now() if state == "ready" else None,
        )
    except Exception:  # noqa: BLE001 — 状态写回失败只影响展示
        logger.warning("[builtin-git] config state write failed agent=%s name=%s", agent_id, name)


async def provision_builtin_config(agent_id: int, config, *, caller_owner: str) -> dict:
    """按一条 AgentGitRepo 配置把仓库 clone 到 data/agents/<id>/<name>。

    per-config 原语：状态写配置行（不碰 agents 行聚合——聚合由调用方统一算）。
    幂等语义与主仓版一致：已工作树 → fetch；半成品 → 先删再 clone。
    """
    from user_platform.models_environment import AgentGitRepo

    name = safe_repo_name(config.name)
    repo_url = str(config.repo_url or "").strip()
    identity_id = str(config.git_identity_id or "").strip()
    target = repo_dir_for(agent_id, name)
    # 注册表挂接（跨用户去重 + AI 简介触发）；queryset update 不发信号，这里兜底。
    await _link_repo_registry(repo_url, agent_id=agent_id, name=name, owner_uid=caller_owner)

    async def _finish(state: str, error: str = "") -> dict:
        await AgentGitRepo.filter(id=config.id).update(
            provision_state=state, provision_error=error or None,
            provisioned_at=datetime.now() if state == "ready" else None,
        )
        return {"ok": state == "ready", "state": state, "error": error, "name": name}

    clean_url = _https_clone_url(repo_url)
    if not clean_url:
        return await _finish("failed", "内置智能体只支持 https 仓库地址（git@ SSH 不支持）")
    username, token = "", ""
    if identity_id:
        cred = await _resolve_credential(identity_id, caller_owner)
        if cred is None:
            return await _finish(
                "failed", "Git 身份不存在、不属于该智能体 owner，或缺少 access token"
            )
        username, token = cred

    target.parent.mkdir(parents=True, exist_ok=True)
    if (target / ".git").exists():
        fetch_url = _with_credentials(clean_url, username, token) if token else clean_url
        code, out = await _run_git(
            "fetch", "--quiet", "--all", "--prune", fetch_url,
            cwd=str(target), timeout=_CLONE_TIMEOUT_SECONDS,
        )
        if code != 0:
            logger.warning("[builtin-git] fetch failed agent=%s name=%s: %s", agent_id, name, out[:300])
        return await _finish("ready")

    if target.exists():
        shutil.rmtree(target, ignore_errors=True)
    staging = target.parent / f".{_REPO_DIRNAME}-tmp-{uuid.uuid4().hex[:8]}"
    if staging.exists():
        shutil.rmtree(staging, ignore_errors=True)

    auth_url = _with_credentials(clean_url, username, token) if token else clean_url
    code, out = await _run_git("clone", "--quiet", auth_url, str(staging), timeout=_CLONE_TIMEOUT_SECONDS)
    if code != 0:
        shutil.rmtree(staging, ignore_errors=True)
        return await _finish("failed", f"clone 失败：{out.strip()[:300]}")

    code, out = await _run_git("remote", "set-url", "origin", clean_url, cwd=str(staging), timeout=30)
    if code != 0:
        shutil.rmtree(staging, ignore_errors=True)
        return await _finish("failed", f"清理凭据失败：{out.strip()[:200]}")

    try:
        staging.replace(target)
    except OSError as exc:
        shutil.rmtree(staging, ignore_errors=True)
        return await _finish("failed", f"落位失败：{exc}")
    logger.info("[builtin-git] provisioned config agent=%s name=%s repo=%s", agent_id, name, clean_url)
    return await _finish("ready")


async def provision_all_builtin(agent_id: int, *, caller_owner: str) -> dict:
    """逐配置准备全部 git 仓库（provision 端点/create/update 的循环入口）。

    返回聚合状态 + per-repo 明细；失败不连坐（一个仓 failed 不影响其余 clone）。
    """
    from user_platform.models_environment import AgentGitRepo

    configs = await AgentGitRepo.filter(agent_id=agent_id).order_by("created_at")
    if not configs:
        return {"ok": True, "state": "skipped", "results": []}
    results = []
    for cfg in configs:
        results.append(await provision_builtin_config(agent_id, cfg, caller_owner=caller_owner))
    failed = [r for r in results if not r["ok"]]
    aggregate = "failed" if failed else "ready"
    return {"ok": not failed, "state": aggregate, "results": results}


async def remove_builtin_config(agent_id: int, name: str) -> bool:
    """删除一个仓库配置对应的服务端目录（删除 git 配置时的同步动作）。

    目录名先过 safe_repo_name 校验（防路径逃逸），缺失视为已删（幂等）。
    """
    from agent_service_v2.file_memory import agent_root

    target = agent_root(int(agent_id)) / safe_repo_name(name)
    if not target.exists():
        return True
    shutil.rmtree(target, ignore_errors=True)
    logger.info("[builtin-git] removed config dir agent=%s name=%s", agent_id, name)
    return True
