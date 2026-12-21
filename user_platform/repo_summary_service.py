"""仓库 AI 简介生成服务（``mc_git_repos.description``）。

设计要点
--------
* **跨用户只生成一次**：简介挂在独立注册表 ``mc_git_repos`` 上（按归一 URL
  去重，见 ``models_environment.find_or_create_repo``），多个智能体/多个用户
  绑同一仓库共享同一份简介。
* **不阻塞绑定主流程**：绑定创建/更新链路只负责 ``find_or_create_repo``；
  本模块的 :func:`schedule_repo_summary` 以 fire-and-forget 后台任务生成，
  任何失败只记日志 + 落 ``failed``（可重试），绝不向调用方抛。
* **主链路（2026-11-17 用户拍板）＝智能体识别**：:func:`ensure_repo_provisioned`
  先确保仓库 clone 到**该智能体自己的执行环境**（内置 ``data/agents/<id>/<name>/``；
  节点型/编辑器走环境准备链路），再用 :func:`generate_via_agent` 给智能体起一轮
  会话，让它读**本地副本**后经 ``git.set_repo_description`` 回写——私有自托管
  GitLab 平台无凭据也能识别（不再抓登录页 HTML 当 README）。
* **平台 LLM 链路（降级为显式选择 use_agent=false）**：优先读已 provision 的
  本地副本；没有就只读远端 README 的 raw 内容（公开仓库，不带任何凭据）；
  远端返回 HTML/登录页（含 ``<html``/``<!doctype``）直接判 ``failed``，
  绝不把登录页写成简介；两者都取不到 → ``failed``。
* **安全红线**：素材只含 README 摘录、目录结构、技术栈标记、入口文件开头
  若干行；GitIdentity/token 永不进入生成上下文；产出只写「项目是什么 /
  技术栈 / 结构要点」，2-3 句中文。
# 状态机：pending → generating（已派给智能体，会话在途）→ generated（成功）/
# failed（失败，可重试）；manual（人手填写）永不自动覆盖。
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit

logger = logging.getLogger("user_platform.repo_summary")

# 远端 README 读取上限（只取开头，足够描述项目）；超时短——后台任务不能挂死。
_MAX_README_BYTES = 64 * 1024
_README_SNIPPET_CHARS = 4000
_README_NAMES = ("README.md", "readme.md", "README.rst", "README.txt", "README")
# 目录结构只列顶层前 60 项（足够判断项目形态）。
_MAX_TOP_ENTRIES = 60
# 入口文件最多读开头 40 行（判断语言/框架，不把代码喂给简介）。
_MAX_ENTRY_LINES = 40

# 技术栈标记文件 → 展示标签（命中即计入「技术栈」段落）。
_STACK_MARKERS: tuple[tuple[str, str], ...] = (
    ("package.json", "Node.js/前端"),
    ("tsconfig.json", "TypeScript"),
    ("pyproject.toml", "Python"),
    ("requirements.txt", "Python"),
    ("setup.py", "Python"),
    ("Pipfile", "Python"),
    ("go.mod", "Go"),
    ("Cargo.toml", "Rust"),
    ("pom.xml", "Java/Maven"),
    ("build.gradle", "Java/Gradle"),
    ("build.gradle.kts", "Kotlin/Gradle"),
    ("Gemfile", "Ruby"),
    ("composer.json", "PHP"),
    ("Dockerfile", "Docker"),
    ("docker-compose.yml", "Docker Compose"),
    ("CMakeLists.txt", "C/C++"),
)

# 常见入口文件（相对仓库根）；只读前若干行。
_ENTRY_FILES = (
    "main.py",
    "app.py",
    "manage.py",
    "index.js",
    "index.ts",
    "src/index.js",
    "src/index.ts",
    "src/main.ts",
    "src/main.py",
    "main.go",
    "cmd/main.go",
    "main.rs",
    "src/main.rs",
    "app/main.py",
)

_SYSTEM_PROMPT = """\
你是一个代码仓库简介助手。根据用户提供的仓库素材（README 摘录、顶层目录结构、
技术栈标记文件、入口文件开头几行），用**中文**写 2-3 句话的项目简介。

要求：
- 只描述「这个项目是什么 / 主要技术栈 / 目录或模块结构要点」；
- 不要引用具体代码内容，不要输出代码块、不要列清单、不要标题；
- 不要提及任何凭据、token、账号、内部地址；
- 直接输出简介正文（2-3 句，不超过 200 字），不要任何前后缀说明。"""


def _uuid_or_none(value):
    try:
        return value if isinstance(value, uuid.UUID) else uuid.UUID(str(value))
    except (TypeError, ValueError, AttributeError):
        return None


def _clean_summary(text: str) -> str:
    """清洗模型产出：去围栏/前后缀、压空白、限长（2-3 句中文）。"""
    out = str(text or "").strip()
    # 去掉 ``` 围栏（模型偶尔包一层）
    out = re.sub(r"^```[a-zA-Z]*\s*", "", out)
    out = re.sub(r"\s*```$", "", out)
    # 去掉「简介：」「项目简介：」之类前缀
    out = re.sub(r"^(项目)?简介[:：]\s*", "", out)
    # 多行压成一段（简介是几句话，不是 markdown）
    out = re.sub(r"\s*\n+\s*", " ", out)
    out = re.sub(r"\s{2,}", " ", out).strip()
    return out[:600]


# --------------------------------------------------------------------------
# 生成主流程
# --------------------------------------------------------------------------


async def generate_repo_summary(
    repo_id, *, force: bool = False, agent_row: dict | None = None
) -> dict:
    """生成（或强制重新生成）一个注册表仓库的 AI 简介。

    返回 ``{"ok", "state", "description", "model", "source", "error"}`` 的
    best-effort 结果 dict（不抛异常——后台任务语义）。规则：

    * ``manual``：永不覆盖，直接跳过；
    * ``generated`` 且 ``force=False``：零成本复用；
    * 成功 → ``generated``（description/description_at/description_model）；
    * 失败 → ``failed``（保留旧 description 不清空，页面仍可显示上一次结果）。

    ``agent_row``（agents 行 dict，可空）非空时优先用该智能体自己的网关 key +
    main_model 生成（source=agent）；拿不到回落平台默认配置（原行为）。
    """
    from user_platform.models_environment import (
        DESC_FAILED,
        DESC_GENERATED,
        DESC_MANUAL,
        GitRepoRegistry,
    )

    rid = _uuid_or_none(repo_id)
    if rid is None:
        return {"ok": False, "state": None, "error": "invalid_repo_id"}
    row = await GitRepoRegistry.get_or_none(id=rid)
    if row is None:
        return {"ok": False, "state": None, "error": "repo_not_found"}
    if row.description_state == DESC_MANUAL:
        return {
            "ok": True, "skipped": True, "state": DESC_MANUAL,
            "description": row.description or "",
        }
    if row.description_state == DESC_GENERATED and not force:
        return {
            "ok": True, "skipped": True, "state": DESC_GENERATED,
            "description": row.description or "",
        }

    try:
        material, source = await _collect_material(row.repo_url_normalized)
        if agent_row is None:
            # 保持旧调用形态（无 kwarg）：已有测试/调用方按 (material) 打桩不受影响。
            text, model = await _call_summary_llm(material)
        else:
            text, model = await _call_summary_llm(material, agent_row=agent_row)
        text = _clean_summary(text)
        if not text:
            raise RuntimeError("模型返回空简介")
        await GitRepoRegistry.filter(id=row.id).update(
            description=text,
            description_state=DESC_GENERATED,
            description_at=datetime.now(),
            description_model=model or None,
        )
        logger.info(
            "[repo-summary] generated repo=%s source=%s model=%s chars=%s",
            row.repo_url_normalized, source, model, len(text),
        )
        return {
            "ok": True, "state": DESC_GENERATED, "description": text,
            "model": model, "source": source,
        }
    except Exception as exc:  # noqa: BLE001 — 后台任务：失败落 failed，不炸调用方
        logger.warning(
            "[repo-summary] generate failed repo=%s: %s",
            getattr(row, "repo_url_normalized", repo_id), exc,
        )
        try:
            # 只改状态；旧简介保留（刷新失败不该把已有展示清空）
            await GitRepoRegistry.filter(id=row.id).update(description_state=DESC_FAILED)
        except Exception:  # noqa: BLE001
            logger.warning("[repo-summary] failed-state write failed repo=%s", rid)
        return {
            "ok": False, "state": DESC_FAILED,
            "description": row.description or "", "error": str(exc)[:300],
        }


async def refresh_repo_summary(repo_id) -> dict:
    """手动刷新入口：强制重新生成（``manual`` 除外，见 generate 内规则）。"""
    return await generate_repo_summary(repo_id, force=True)


# --------------------------------------------------------------------------
# 智能体识别链路：预下发本地副本 → 派识别任务 → 智能体经 git.set_repo_description
# 回写（私有自托管 GitLab 平台无凭据也能识别的正路）
# --------------------------------------------------------------------------

#: generating 的超时：超过该时长仍未回写（会话僵死/智能体没调上报方法）按
#: failed 收口，允许重新触发。
_STALE_GENERATING_MINUTES = 15


def _generating_is_stale(description_at, max_age_minutes: int) -> bool:
    """generating 状态是否已超时（description_at 缺失视为已僵死）。

    库里读出的值可能是 naive 也可能是带时区（SQLite/PG 差异）——按各自帧取
    「现在」比较，绝不因帧不同抛 TypeError（那会把在途识别误判成超时）。
    """
    if description_at is None:
        return True
    try:
        now = datetime.now(description_at.tzinfo) if description_at.tzinfo else datetime.now()
        return (now - description_at) > timedelta(minutes=max_age_minutes)
    except (TypeError, ValueError):
        return True


async def expire_stale_generating(
    *, max_age_minutes: int = _STALE_GENERATING_MINUTES
) -> int:
    """把超时的 generating 注册表行置 failed（超时兜底，可重试）。

    由 generate 入口 / 定时任务顺带调用；返回收口的行数。旧简介保留不清空。
    """
    from user_platform.models_environment import DESC_FAILED, GitRepoRegistry

    try:
        rows = await GitRepoRegistry.filter(description_state="generating")
    except Exception as exc:  # noqa: BLE001 — 表未就绪等：不炸调用方
        logger.info("[repo-summary] stale scan failed: %s", exc)
        return 0
    expired = 0
    for row in rows:
        if not _generating_is_stale(row.description_at, max_age_minutes):
            continue
        try:
            await GitRepoRegistry.filter(id=row.id).update(description_state=DESC_FAILED)
            expired += 1
            logger.warning("[repo-summary] stale generating expired repo=%s", row.id)
        except Exception:  # noqa: BLE001
            logger.warning("[repo-summary] stale write failed repo=%s", row.id)
    return expired


async def find_agent_repo_binding(agent_id, repo_url: str):
    """该智能体名下与 ``repo_url`` 归一后相同的绑定行（没有 → None）。"""
    from user_platform.models_environment import AgentGitRepo, normalize_repo_url

    try:
        normalized = normalize_repo_url(repo_url)
    except Exception:
        return None
    if not normalized:
        return None
    try:
        rows = list(await AgentGitRepo.filter(agent_id=int(agent_id)))
    except Exception:  # noqa: BLE001 — 读失败按没绑定处理（调用方给用户可读提示）
        return None
    for r in rows:
        try:
            if normalize_repo_url(r.repo_url) == normalized:
                return r
        except Exception:  # noqa: BLE001
            continue
    return None


async def ensure_repo_provisioned(agent_row: dict, repo_url: str) -> tuple[bool, str, str]:
    """确保仓库 clone 到**该智能体**的执行环境；返回 ``(ok, local_hint, error)``。

    * 内置 runtime（provider=lubricant、无节点）：复用
      :func:`user_platform.agent_git.provision_builtin_repo`（幂等：已工作树
      只 fetch）；本地副本相对路径提示 = ``<name>/``（agent 工作目录下一层）。
    * 内置 + 有节点 / 编辑器 runtime：副本在节点上（``envs/<env_id>/``），
      provision 走环境准备链路（``environment_service``）——本服务端没有廉价
      读法也**不需要读**，识别任务是智能体自己在环境里读。环境行未 provision
      且没有现成入口签名可用 → 直接报错「需要先在环境页 provision」。
    * 找不到绑定行 → error，调用方据此落 failed。

    ``repo_url`` 是原始地址（按归一 URL 匹配该 agent 的绑定行）。
    """
    from user_platform.models_environment import AgentGitRepo, normalize_repo_url

    agent_id = agent_row.get("id")
    if agent_id is None:
        return False, "", "agent_row 缺少 id"
    try:
        normalized = normalize_repo_url(repo_url)
    except Exception:
        normalized = ""
    if not normalized:
        return False, "", "仓库地址无法归一"
    try:
        rows = list(await AgentGitRepo.filter(agent_id=int(agent_id)))
    except Exception as exc:  # noqa: BLE001
        return False, "", f"绑定读取失败: {exc}"
    binding = None
    for r in rows:
        try:
            if normalize_repo_url(r.repo_url) == normalized:
                binding = r
                break
        except Exception:  # noqa: BLE001
            continue
    if binding is None:
        return False, "", "该智能体没有同 URL 的仓库绑定（先保存仓库配置）"

    provider = str(agent_row.get("provider") or "lubricant").strip().lower() or "lubricant"
    node_id = str(agent_row.get("node_id") or "").strip()
    if provider == "lubricant" and not node_id:
        # 服务端内置：副本在本机 data/agents/<id>/<name>/，provision 原语幂等。
        from user_platform.agent_git import provision_builtin_repo

        try:
            result = await provision_builtin_repo(
                int(agent_id),
                caller_owner=str(agent_row.get("user_id") or ""),
                row={
                    "repo_url": binding.repo_url,
                    "git_identity_id": str(binding.git_identity_id or "") or None,
                    "env_id": agent_row.get("env_id"),
                },
            )
        except Exception as exc:  # noqa: BLE001
            return False, "", f"内置仓库准备失败: {exc}"
        if not result.get("ok"):
            return False, "", result.get("error") or "内置仓库准备失败"
        return True, f"{binding.name}/", ""

    # 节点型内置 / 编辑器：副本在节点上。环境行已 ready 即满足（识别会话里
    # 智能体自己能读到）；否则明确要求用户先在环境页 provision——不在本函数
    # 私拉环境准备链路（那是环境域的入口契约，签名随时可能演进）。
    from user_platform.models_environment import TaskEnvironment

    env_id = str(agent_row.get("env_id") or "").strip()
    if not env_id:
        return False, "", "该智能体缺少运行环境（env_id），无法预下发仓库"
    try:
        env_row = await TaskEnvironment.get_or_none(
            id=str(env_id), user_id=str(agent_row.get("user_id") or "")
        ) or await TaskEnvironment.get_or_none(id=str(env_id))
    except Exception as exc:  # noqa: BLE001
        return False, "", f"环境行读取失败: {exc}"
    if env_row is None:
        return False, "", "未找到该智能体的环境行"
    state = str(getattr(env_row, "provision_state", "") or "ready")
    if state != "ready":
        return False, "", "环境尚未准备完成（需要先在环境页 provision），无法派识别任务"
    return True, f"{binding.name}/", ""


def _agent_identification_brief(repo_name: str, local_hint: str, repo_url_normalized: str) -> str:
    """识别任务的会话首条消息（任务简报模板）。"""
    return (
        f"请阅读你工作目录下的仓库 {repo_name}（相对路径：{local_hint}）。\n"
        "读取 README、目录结构、主要入口/构建文件，提炼：项目是干什么的、"
        "技术栈、核心模块。\n"
        "输出 2-3 句中文简介（不超过 200 字），然后必须调用 git.set_repo_description "
        f"上报（参数 repo_url={repo_url_normalized}, description=<简介>）。\n"
        "只读，不修改任何代码；不要执行构建。"
    )


async def generate_via_agent(agent_row: dict | None, repo_row) -> dict:
    """智能体识别主流程：预下发 → 派会话（回写由 git.set_repo_description 完成）。

    :param agent_row: agents 行 dict（来自 ``_require_agent_manage``）。
    :param repo_row: 注册表 ``GitRepoRegistry`` 行（或带 id/repo_url_normalized/
        description_state 的替身）。
    :returns: ``{"ok", "status", "session_id"?, "error"?}`` best-effort，
        绝不抛——端点据此返回 generating/400。

    * provisioning 失败 → 注册表 ``failed``（错误只落日志，不写进 description
      字段——那是给人看/给 AI 看的简介内容）；
    * 同一仓库已有在途识别（``generating`` 且未超时）→ 幂等返回；
    * ``manual`` 状态不覆盖（识别跳过）。
    """
    from user_platform.models_environment import (
        DESC_FAILED,
        DESC_GENERATING,
        DESC_MANUAL,
        GitRepoRegistry,
    )

    rid = _uuid_or_none(getattr(repo_row, "id", None))
    if rid is None:
        return {"ok": False, "status": "failed", "error": "invalid_repo_id"}
    # 以库里的最新状态为准（端点传进来的可能只是 {id, repo_url_normalized} 引用）。
    reg = None
    try:
        reg = await GitRepoRegistry.get_or_none(id=rid)
    except Exception:  # noqa: BLE001 — 测试替身/表未就绪：退回行上的字段
        reg = None
    if reg is not None:
        state = str(reg.description_state or "pending")
        description_at = reg.description_at
        display_name = str(reg.display_name or "")
        url_norm = str(reg.repo_url_normalized or "")
    else:
        state = str(getattr(repo_row, "description_state", "") or "pending")
        description_at = getattr(repo_row, "description_at", None)
        display_name = str(getattr(repo_row, "display_name", "") or "")
        url_norm = str(getattr(repo_row, "repo_url_normalized", "") or "")
    if state == DESC_MANUAL:
        return {"ok": True, "status": "skipped_manual", "error": ""}
    if state == DESC_GENERATING:
        if not _generating_is_stale(description_at, _STALE_GENERATING_MINUTES):
            # 幂等：已有在途识别，不重复派。
            return {"ok": True, "status": "generating", "deduped": True, "error": ""}
        # 僵死在途：先收口 failed 再重派。
        await expire_stale_generating()
    # 先置 generating + 打时间戳（会话还没起——这就是超时兜底的锚点）。
    try:
        await GitRepoRegistry.filter(id=rid).update(
            description_state=DESC_GENERATING, description_at=datetime.now()
        )
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "status": "failed", "error": f"状态写入失败: {exc}"}

    if agent_row is None:
        await _mark_failed(rid, "缺少智能体上下文（use_agent=false 不走智能体识别）")
        return {"ok": False, "status": "failed", "error": "missing_agent_context"}

    ok, local_hint, error = await ensure_repo_provisioned(agent_row, url_norm)
    if not ok:
        await _mark_failed(rid, error)
        return {"ok": False, "status": "failed", "error": error}

    from user_platform.agent_dispatch import start_agent_brief

    content = _agent_identification_brief(
        display_name or url_norm.rsplit("/", 1)[-1], local_hint, url_norm
    )
    try:
        dispatch = await start_agent_brief(
            agent_id=int(agent_row["id"]),
            owner_user_id=str(agent_row.get("user_id") or ""),
            content=content,
            title=f"识别仓库 {url_norm.rsplit('/', 1)[-1]}",
        )
    except Exception as exc:  # noqa: BLE001
        error = f"派发识别会话失败: {exc}"
        await _mark_failed(rid, error)
        return {"ok": False, "status": "failed", "error": error}
    logger.info(
        "[repo-summary] agent identification dispatched repo=%s agent=%s session=%s",
        url_norm, agent_row.get("id"), dispatch.get("session_id"),
    )
    return {
        "ok": True, "status": "generating",
        "session_id": str(dispatch.get("session_id") or ""), "error": "",
    }


async def _mark_failed(repo_id, error: str) -> None:
    """把注册表行落 failed；错误只进日志不进 description 字段。"""
    from user_platform.models_environment import DESC_FAILED, GitRepoRegistry

    try:
        await GitRepoRegistry.filter(id=repo_id).update(description_state=DESC_FAILED)
    except Exception:  # noqa: BLE001
        logger.warning("[repo-summary] failed-state write failed repo=%s", repo_id)
    if error:
        logger.warning("[repo-summary] agent identify failed repo=%s: %s", repo_id, error)


def schedule_via_agent(agent_row: dict | None, repo_row) -> bool:
    """把 :func:`generate_via_agent` 丢后台（fire-and-forget，不阻塞端点）。

    返回是否真的排上了；无运行中事件循环时 False（端点自行兜底报错）。
    """
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return False

    async def _runner() -> None:
        try:
            await generate_via_agent(agent_row, repo_row)
        except Exception:  # noqa: BLE001 — generate_via_agent 内部已兜底
            logger.exception("[repo-summary] background agent identify crashed")

    task = loop.create_task(_runner())

    def _done(t: asyncio.Task) -> None:
        try:
            t.result()  # 取走异常，避免 "exception never retrieved" 噪音
        except Exception:  # noqa: BLE001
            pass

    task.add_done_callback(_done)
    return True


async def set_manual_description(repo_id, text: str) -> dict:
    """人手写简介：置 ``manual`` 状态，此后自动生成永不覆盖。"""
    from user_platform.models_environment import DESC_MANUAL, GitRepoRegistry

    rid = _uuid_or_none(repo_id)
    if rid is None:
        return {"ok": False, "error": "invalid_repo_id"}
    body = str(text or "").strip()
    if not body:
        return {"ok": False, "error": "empty_description"}
    updated = await GitRepoRegistry.filter(id=rid).update(
        description=body[:2000],
        description_state=DESC_MANUAL,
        description_at=datetime.now(),
        description_model=None,
    )
    if not updated:
        return {"ok": False, "error": "repo_not_found"}
    return {"ok": True, "state": DESC_MANUAL, "description": body[:2000]}


# --------------------------------------------------------------------------
# 后台调度（fire-and-forget；绑定创建链路只调这个，不 await 生成本身）
# --------------------------------------------------------------------------

# 进程内 per-repo 去重：同一仓库同时只跑一个生成任务。
_RUNNING: dict[str, asyncio.Task] = {}


def schedule_repo_summary(
    repo_id, *, force: bool = False, agent_row: dict | None = None
) -> bool:
    """把生成任务丢到后台（不阻塞调用方）；同一 repo 已在跑则跳过。

    返回是否真的排上了任务。无运行中事件循环 / 无 PG 连接池（SQLite 测试、
    纯工具进程没有 LLM 配置来源）时直接不排——生成依赖 PG 里的
    ``agent_llm_configs``，那些环境反正也生成不了。

    ``agent_row`` 非空且带可用网关 key 时，生成用该智能体自己的模型
    （见 :func:`_resolve_summary_llm_for_agent`），否则回落平台默认。
    """
    key = str(repo_id or "")
    if not key:
        return False
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return False
    running = _RUNNING.get(key)
    if running is not None and not running.done():
        return False
    try:
        from db import PostgresClient

        if getattr(PostgresClient, "pool", None) is None:
            return False
    except Exception:  # noqa: BLE001 — db 模块不可用（测试/工具进程）：不排任务
        return False

    async def _runner() -> None:
        try:
            await generate_repo_summary(repo_id, force=force, agent_row=agent_row)
        except Exception:  # noqa: BLE001 — generate 内部已兜底，这里再兜一层
            logger.exception("[repo-summary] background task crashed repo=%s", key)

    task = loop.create_task(_runner())

    def _done(t: asyncio.Task) -> None:
        _RUNNING.pop(key, None)
        try:
            t.result()  # 取走异常，避免 "exception never retrieved" 噪音
        except Exception:  # noqa: BLE001
            pass

    _RUNNING[key] = task
    task.add_done_callback(_done)
    return True


# --------------------------------------------------------------------------
# 素材收集：本地副本优先 → 远端 README raw → failed
# --------------------------------------------------------------------------


async def _collect_material(repo_url_normalized: str) -> tuple[str, str]:
    """收集生成素材，返回 ``(material_text, source)``；都拿不到则抛异常。"""
    local = await _collect_local_material(repo_url_normalized)
    if local:
        return local, "local"
    remote = await _collect_remote_readme(repo_url_normalized)
    if remote:
        return remote, "remote-readme"
    raise RuntimeError(
        "没有可读的本地副本（未 provision），远端 README 也取不到"
    )


async def _collect_local_material(repo_url_normalized: str) -> str:
    """从某个已 provision 的本地副本扫素材（内置 runtime 的 data/agents/<id>/<name>/）。

    节点型（编辑器 runtime）的副本在节点机器上，服务端没有廉价读法——不读
    （见报告「放弃项」），这类仓库走远端 README 兜底。绝不为生成专门 clone。
    """
    from user_platform.agent_git import repo_dir_for
    from user_platform.models_environment import AgentGitRepo, normalize_repo_url

    try:
        rows = list(await AgentGitRepo.all())
    except Exception:  # noqa: BLE001 — 表未就绪/查询失败 → 当作没有本地副本
        return ""
    candidates = []
    for row in rows:
        try:
            if normalize_repo_url(row.repo_url) != repo_url_normalized:
                continue
        except Exception:  # noqa: BLE001
            continue
        candidates.append(row)
    # 已 provision 的优先（ready 在 provisioning/failed 前面）
    candidates.sort(
        key=lambda r: (
            str(getattr(r, "provision_state", "") or "") != "ready",
            getattr(r, "created_at", None) or datetime.min,
        )
    )
    for row in candidates:
        try:
            root = repo_dir_for(int(row.agent_id), str(row.name))
        except Exception:  # noqa: BLE001 — 非法目录名等：跳过该副本
            continue
        if not root.is_dir():
            continue
        text = _scan_local_tree(root)
        if text:
            return text
    return ""


def _scan_local_tree(root: Path) -> str:
    """扫本地副本：顶层结构 + 技术栈标记 + README 摘录 + 入口文件开头。"""
    lines: list[str] = ["仓库本地副本目录：" + root.name]

    # 顶层结构（忽略点目录/点文件，只列名字，不递归）
    try:
        entries = [
            p for p in sorted(root.iterdir(), key=lambda x: (not x.is_dir(), x.name.lower()))
            if not p.name.startswith(".")
        ]
    except OSError:
        return ""
    top = [p.name + ("/" if p.is_dir() else "") for p in entries[:_MAX_TOP_ENTRIES]]
    if top:
        lines.append("顶层结构：" + ", ".join(top))

    # 技术栈标记
    stacks = [label for name, label in _STACK_MARKERS if (root / name).exists()]
    if stacks:
        # 去重保序
        lines.append("技术栈标记：" + ", ".join(dict.fromkeys(stacks)))

    # package.json 的 name/description（JSON 摘要，不含脚本/依赖明细）
    pkg = root / "package.json"
    if pkg.is_file():
        try:
            data = json.loads(pkg.read_text(encoding="utf-8", errors="replace")[:8192])
            if isinstance(data, dict):
                meta = {k: str(data.get(k) or "")[:200] for k in ("name", "description") if data.get(k)}
                if meta:
                    lines.append("package.json 摘要：" + json.dumps(meta, ensure_ascii=False))
        except Exception:  # noqa: BLE001 — 非法 JSON 等：忽略
            pass

    # README 摘录（大小写不敏感找第一个命中的）
    readme = _find_readme(root)
    if readme is not None:
        try:
            snippet = readme.read_text(encoding="utf-8", errors="replace")[:_README_SNIPPET_CHARS]
            if snippet.strip():
                lines.append("README 摘录：\n" + snippet.strip())
        except OSError:
            pass

    # 入口文件开头若干行（判断语言/框架用）
    for rel in _ENTRY_FILES:
        entry = root / rel
        if not entry.is_file():
            continue
        try:
            head = entry.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        lines.append(f"入口文件 {rel} 开头：\n" + "\n".join(head[:_MAX_ENTRY_LINES]))
        break  # 一个入口足够，别把整个仓库喂进去

    return "\n".join(lines).strip()


def _find_readme(root: Path) -> Path | None:
    """顶层找 README（任意大小写/后缀形态），找不到回落 docs/ 下的。"""
    try:
        for p in root.iterdir():
            if p.is_file() and p.name.lower().startswith("readme"):
                return p
    except OSError:
        return None
    for sub in ("docs", "doc"):
        d = root / sub
        try:
            if d.is_dir():
                for p in d.iterdir():
                    if p.is_file() and p.name.lower().startswith("readme"):
                        return p
        except OSError:
            continue
    return None


def _looks_like_login_html(text: str) -> bool:
    """远端抓回的正文是不是 HTML 页面（含登录页特征）。

    私有自托管 GitLab 的 raw 地址在未登录时返回**登录页 HTML**——把它当 README
    喂给 LLM 就会产出「该仓库位于 GitLab 登录页…」的垃圾简介（2026-11-17
    用户实测）。特征：``<html`` / ``<!doctype html`` 出现在开头。
    """
    head = (text or "")[:2000].lower()
    return "<!doctype html" in head or "<html" in head


async def _collect_remote_readme(repo_url_normalized: str) -> str:
    """只读远端 README 的 raw 内容（公开仓库、不带凭据）；取不到返回空串。

    返回的正文若是 HTML 登录页（:func:`_looks_like_login_html`）直接按取不到
    处理——调用方得不到素材就 ``failed``，绝不把登录页写成简介。
    """
    parts = urlsplit(repo_url_normalized)
    host = (parts.hostname or "").lower()
    path = (parts.path or "").strip("/")
    if not host or not path:
        return ""
    if host.endswith("github.com"):
        urls = [
            f"https://raw.githubusercontent.com/{path}/HEAD/{name}" for name in _README_NAMES
        ]
    elif host.endswith("gitee.com"):
        urls = [f"https://gitee.com/{path}/raw/HEAD/{name}" for name in _README_NAMES]
    elif "gitlab" in host:
        urls = [f"https://{host}/{path}/-/raw/HEAD/{name}" for name in _README_NAMES]
    else:
        urls = [f"https://{host}/{path}/raw/HEAD/{name}" for name in _README_NAMES]
    try:
        import aiohttp
    except Exception:  # noqa: BLE001 — 无 aiohttp 环境（极简工具进程）直接放弃
        return ""
    timeout = aiohttp.ClientTimeout(total=10)
    try:
        async with aiohttp.ClientSession(timeout=timeout) as sess:
            for url in urls:
                try:
                    async with sess.get(url) as resp:
                        if resp.status != 200:
                            continue
                        raw = await resp.content.read(_MAX_README_BYTES)
                        text = (raw or b"").decode("utf-8", errors="replace").strip()
                        if not text:
                            continue
                        if _looks_like_login_html(text):
                            logger.info(
                                "[repo-summary] remote readme looks like login HTML, skip %s",
                                repo_url_normalized,
                            )
                            continue
                        return (
                            "仓库地址：" + repo_url_normalized
                            + "\nREADME 摘录：\n" + text[:_README_SNIPPET_CHARS]
                        )
                except Exception:  # noqa: BLE001 — 单个候选失败继续下一个
                    continue
    except Exception as exc:  # noqa: BLE001 — 网络层失败按取不到处理
        logger.info("[repo-summary] remote readme fetch failed %s: %s", repo_url_normalized, exc)
    return ""


# --------------------------------------------------------------------------
# LLM 调用：平台"默认 Agent LLM 配置"里的第一个启用模型（单轮、非流式）
# --------------------------------------------------------------------------


async def _resolve_summary_llm() -> tuple[dict, str]:
    """取生成用 LLM：默认 agent_llm_configs 行 + 第一个启用模型。

    优先环境变量 ``GIT_REPO_SUMMARY_MODEL`` 指定模型名（便于换便宜模型）；
    未指定则用该配置下第一个启用模型。这条链路与 ``mcp_runtime.security_review``
    的后台 AI 检查一致——平台内部任务不占用户网关 key。
    """
    from db import PostgresClient

    cfg = await PostgresClient.get_default_agent_llm_config()
    if not cfg:
        raise RuntimeError("未配置默认 Agent LLM（agent_llm_configs），无法生成仓库简介")
    model = (os.environ.get("GIT_REPO_SUMMARY_MODEL") or "").strip()
    if not model:
        models = await PostgresClient.list_agent_llm_models(cfg.get("id"), enabled_only=True)
        if not models:
            raise RuntimeError("默认 LLM 配置下没有启用模型，无法生成仓库简介")
        row = models[0]
        model = str(row.get("model") or row.get("name") or row.get("model_id") or "").strip()
    if not model:
        raise RuntimeError("默认 LLM 模型配置缺少模型名")
    return cfg, model


async def _resolve_summary_llm_for_agent(agent_row: dict | None) -> tuple[dict, str, str] | None:
    """按智能体自己的主模型解析生成用 LLM；拿不到返回 None（由调用方回落平台默认）。

    ``agent_row`` 是 agents 行 dict（``main_api_key_id`` + ``main_model``）。
    智能体绑定的是**网关 api_keys**（不是 agent_llm_configs），所以这里把
    「网关明文 key + 模型名」装配成 :class:`GatewayLLMBridge` 需要的参数形态，
    以 ``(bridge_kwargs, model, "agent")`` 返回；key 缺失/禁用/模型为空/
    解析异常一律返回 None——生成链路继续走平台默认配置，绝不因此中断。

    返回的三元组里第一项可直接展开给 ``GatewayLLMBridge(**kw)``：

    * ``api_key``/``api_key_name``：该智能体 main_api_key_id 对应的网关 key；
    * ``model``：智能体 main_model（编辑器型只有映射、没有 main_model 时回落默认）。
    """
    row = agent_row or {}
    try:
        key_id = row.get("main_api_key_id")
        model = str(row.get("main_model") or "").strip()
        if not key_id or not model:
            logger.info(
                "[repo-summary] agent llm unavailable (key=%s model=%r) source=platform_default",
                key_id, model,
            )
            return None
        from db import PostgresClient

        key_row = await PostgresClient.get_api_key_by_id(int(key_id))
        if not key_row or not key_row.get("key") or key_row.get("disabled"):
            logger.info(
                "[repo-summary] agent llm unavailable (key row missing/disabled) key_id=%s source=platform_default",
                key_id,
            )
            return None
        return (
            {
                "api_key": key_row["key"],
                "api_key_name": key_row.get("name") or "",
                "model": model,
                "session_id": f"repo-summary-{uuid.uuid4().hex[:12]}",
            },
            model,
            "agent",
        )
    except Exception as exc:  # noqa: BLE001 — 解析失败只回落，不影响生成链路
        logger.info("[repo-summary] agent llm resolve failed (%s) source=platform_default", exc)
        return None


async def _call_summary_llm(
    material: str, agent_row: dict | None = None
) -> tuple[str, str]:
    """单轮调用 LLM 生成简介；返回 ``(正文, 模型名)``。

    模型来源：``agent_row`` 带可用网关 key 时用智能体自己的 main_model（经网关
    限流/计费/请求日志，与它自己的对话同链路，日志 source=agent）；拿不到则
    回落平台默认 LLM 配置（原行为，source=platform_default）。

    * agent 链路用 :class:`GatewayLLMBridge`（进程内 dispatch，与
      ``agent_service_v2.agent_main._resolve_gateway_bridge`` 同源）；
    * 平台默认链路用 :class:`LLMBridge`（OpenAI 兼容单轮 chat，原行为）。
    """
    messages = [
        {"role": "system", "content": _SYSTEM_PROMPT},
        {"role": "user", "content": material[:_README_SNIPPET_CHARS + 4000]},
    ]
    resolved = await _resolve_summary_llm_for_agent(agent_row)
    if resolved is not None:
        bridge_kwargs, model, source = resolved
        from agent_service_v2.llm_bridge import GatewayLLMBridge

        bridge = GatewayLLMBridge(**bridge_kwargs)
    else:
        from agent_service_v2.llm_bridge import LLMBridge

        cfg, model = await _resolve_summary_llm()
        source = "platform_default"
        bridge = LLMBridge(
            cfg, model, session_id=f"repo-summary-{uuid.uuid4().hex[:12]}"
        )
    logger.info("[repo-summary] llm source=%s model=%s", source, model)
    resp = await bridge.chat(messages)
    return str(getattr(resp, "content", "") or ""), model