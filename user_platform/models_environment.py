"""Tortoise models for user-owned task execution environments.

An *environment* is what a user picks before creating a task. It decides which
HOME the editor runs against, and (for the shared tier) carries a reusable set
of skill/MCP/plugin references so a user does not re-pick them per task.

Three tiers exist, but only ONE of them needs a database row:

* ``system``   — the editor runs against the node operator's real HOME, using
  whatever the operator already installed there. No environment row: there is
  nothing to *configure*. What the node observes there IS recorded, per node, in
  :class:`NodeSystemEnvEntry` — otherwise a system-env task's real capability set
  would stay invisible to both the server and the user.
* ``isolated`` — a throwaway per-session HOME. This is the *initial* environment
  (a clean slate every run), so there is nothing to manage or sync.
* ``shared``   — a named, persistent HOME reused across tasks. This is the only
  tier with a configured resource set here: it has an id, a user-facing name, and
  a resource list the user maintains over time.

Two truth sources, on purpose
-----------------------------
:class:`TaskEnvironment` + :class:`TaskEnvironmentResource` are the *desired*
state (what the user configured, shown and edited server-side).
:class:`TaskEnvironmentInstalled` mirrors what a node actually reported on disk
for that environment. Neither can be derived from the other — disk carries no
``resource_id``/manifest version, and the ledger cannot know what someone
installed by hand from a maintenance shell — so the environment page diffs them
to show 已安装 / 待安装 / 多余.

Credentials are deliberately absent
-----------------------------------
MCP entries store only a *reference*, never a token. Skills and plugins are
files that live in the environment HOME; MCP is config, so it is never
materialized into a shared HOME at all. Each task mints its own MCP token from
its own principal at dispatch time and writes it to that task's private
``stateRoot`` — so two tasks sharing an environment never share or overwrite
each other's credentials.
"""
from __future__ import annotations

import asyncio
import logging
import uuid
from urllib.parse import urlsplit, urlunsplit

from tortoise import fields
from tortoise.models import Model

logger = logging.getLogger("user_platform.models_environment")

# Environment tiers. Only ``shared`` has rows in these tables; the other two are
# resolved directly from the tier name at dispatch time.
ENV_TIER_SYSTEM = "system"
ENV_TIER_ISOLATED = "isolated"
ENV_TIER_SHARED = "shared"
ENV_TIERS = (ENV_TIER_SYSTEM, ENV_TIER_ISOLATED, ENV_TIER_SHARED)

# Resource kinds an environment can carry. Skills/plugins are files synced into
# the environment HOME; MCP is config resolved per task (never written there).
ENV_RESOURCE_SKILL = "skill"
ENV_RESOURCE_MCP = "mcp"
ENV_RESOURCE_PLUGIN = "plugin"
ENV_RESOURCE_KINDS = (ENV_RESOURCE_SKILL, ENV_RESOURCE_MCP, ENV_RESOURCE_PLUGIN)

# How a session's working tree is materialized. ``shared`` is the historic
# per-session clone; ``worktree`` shares one checkout across the environment's
# tasks. Kept as plain strings (not a DB enum) so a node that predates the
# feature simply ignores the tag it does not know.
WORKSPACE_MODE_SHARED = "shared"
WORKSPACE_MODE_WORKTREE = "worktree"

# ── provision_state：平台管理的代码目录（clone）备好了没有 ────────────────────
# clone 属于**建环境**这一侧（异步跑、页面可见、失败可重试）；任务派发只切
# worktree 不 clone，非 ready 的环境直接拒——环境没备好就不该接任务。
PROVISION_READY = "ready"
PROVISION_PROVISIONING = "provisioning"
PROVISION_FAILED = "failed"
PROVISION_STATES = (PROVISION_READY, PROVISION_PROVISIONING, PROVISION_FAILED)
WORKSPACE_MODE_EXTERNAL = "external"
# 「新建」：目录是全新的，由节点 clone 到用户指定的路径。与 ``external``（导入 =
# 用节点上已有的目录）构成同一个概念的两面——见 :func:`resolve_isolated`。
WORKSPACE_MODE_FRESH = "fresh"
WORKSPACE_MODES = (
    WORKSPACE_MODE_SHARED,
    WORKSPACE_MODE_WORKTREE,
    WORKSPACE_MODE_EXTERNAL,
    WORKSPACE_MODE_FRESH,
)


def resolve_isolated(workspace_mode: str) -> bool:
    """这个环境是否隔离，由目录是谁的直接决定——不是第二个独立选项。

    环境就是「一个工作目录 + 一套编辑器配置」，目录的归属决定了配置的归属：

    * ``fresh``（新建）—— 目录由我们 clone 出来，配置也给我们自己一套（隔离）。
    * ``external``（导入）—— 目录是节点操作者自己的 checkout，配置跟着他的全局
      走（不隔离）；把操作者的代码配成一套独立配置才别扭。
    * ``shared``/``worktree``（历史形态）—— 平台托管的目录，配置也归环境（隔离）。

    单一真相源：建环境时不必传隔离，读环境时也不必再问。字段本身保留只为历史
    数据，任何新写入都以本函数为准。
    """
    mode = str(workspace_mode or "").strip().lower()
    if mode == WORKSPACE_MODE_EXTERNAL:
        return False
    return mode != ""  # shared / worktree / fresh 都隔离

# Editor providers an environment can be built for. Mirrors the node runtime's
# runner set; an environment is "one editor's landing on one node", so this is
# what decides which CLI actually runs and which config paths it reads.
# 与节点 runner 集合一致（nodes/runtime/javascript/src/runners）与前端
# SUPPORTED_EDITORS（nodes/types.ts）同口径——少一个就会让该编辑器的环境建不出来。
ENV_PROVIDERS = ("claude", "codex", "gemini", "opencode", "cursor", "dsh", "lubricant")


class TaskEnvironment(Model):
    """One user-owned environment: a project's landing on one node.

    **D6 合并（智能体 = 环境）**：本模型改指 ``agents`` 表——环境不再是独立实体，
    而是智能体的运行后端。模型 ``id``（UUID pk）映射 ``agents.env_id``，即节点磁盘
    身份（节点目录 envs/<uuid>/、任务 config_snapshot.env_id、git 代理都按它寻址）；
    agents 自己的 int ``id`` 是 UI 路由身份（/agents/:id）。两层身份由迁移统一写，
    读写环境即读写 agents 行，环境表 mc_task_environments 退役。

    ``project_id`` is what the environment is *of*. It is nullable only so rows
    predating this field keep working; an environment without a project has no
    repository, which is exactly the pre-project behavior.

    ``enabled`` is the lifecycle gate, and it is enforced live rather than by
    invalidating anything: the git proxy checks this row on every request (see
    ``node_server.git_proxy._resolve``), so disabling an environment revokes its
    git access immediately and re-enabling restores it — no token reissue.
    """

    # pk → agents.env_id（节点运行时身份）。Tortoise pk 不必是 DB 主键，只要求
    # 唯一非空——迁移已把 env_id 设为 NOT NULL + UNIQUE + 默认 gen_random_uuid()。
    id = fields.UUIDField(pk=True, source_field="env_id")
    # agents.id（int，2026-11-21 映射进来）：节点目录标识的新值源（envs/agent-<id>/）。
    # 旧 env uuid 仍是磁盘/协议兼容身份（下发节点字段名不变），但值已切换。
    # null=True 纯为 SQLite 测试库建行兼容（source_field 指向 pk 列，ORM 建行
    # 不显式给值时约束会炸）；PG 真实列 NOT NULL，读到 None 的行不存在。
    agent_id = fields.IntField(source_field="id", null=True)
    # user_id：agents 列是 TEXT（list_agents_for_caller 等 raw SQL 按 text 比，未改 UUID）；
    # 环境侧的 owner 比较用 str 即可——值都是 36 字符 UUID 串（迁移已校验无脏值）。
    user_id = fields.CharField(max_length=64)
    node_id = fields.CharField(max_length=128)
    # The project this environment is a landing of. NULL = no repository bound
    # (legacy rows, and environments used only for their HOME/resources).
    project_id = fields.UUIDField(null=True)
    name = fields.CharField(max_length=255)
    description = fields.TextField(null=True)
    # Lifecycle gate. False revokes this environment's git credential and
    # refuses new sessions; the checkout on disk is left alone.
    enabled = fields.BooleanField(default=True)
    # How a session's working tree is materialized on the node:
    #   ``shared``   — the session clones its own tree (the historic behavior).
    #   ``worktree`` — the environment holds ONE durable checkout and each task
    #                  gets a git worktree cut from it, so the object database
    #                  (and the clone transfer) is paid for once per environment
    #                  instead of once per task.
    #   ``external`` — the environment adopts a directory that already exists on
    #                  the node (``external_path``); sessions run directly in it
    #                  and nothing is cloned. Only meaningful together with
    #                  ``external_path``; mutually exclusive with ``worktree``,
    #                  which would have to fetch into the operator's tree.
    # ``shared``/``worktree`` need a bound project; ``external`` does not (the
    # tree is already there, carrying its own git state).
    workspace_mode = fields.CharField(max_length=16, default=WORKSPACE_MODE_SHARED)
    # Set when the environment's working tree is a directory the node did NOT
    # create (a path the operator already had). Delete then unbinds instead of
    # removing the tree — deleting a user's own checkout would be data loss.
    external_path = fields.TextField(null=True)
    # The editor this environment runs: claude / codex / opencode. Empty for
    # legacy rows (predating the field); an environment without a provider is
    # resolved by the task at dispatch, but the environment page can only manage
    # a single editor's config, so newly created rows always carry one.
    provider = fields.CharField(max_length=32, default="")
    # Whether the editor's own HOME/config (skills, plugins, login state) is
    # isolated into the environment's own directory (true) or runs against the
    # node operator's real HOME (false).
    #
    # **Derived, never chosen**: a stored copy of :func:`resolve_isolated`'s
    # answer, written at create time so old rows stay readable. Every read path
    # recomputes it (the field exists for the historic three-tier data, which
    # stored the tier instead of the reason).
    isolated = fields.BooleanField(default=True)
    # Same-host submodule paths the project's ``.gitmodules`` declares, in
    # ``owner/repo.git`` form. Derived once at bind time and read by the git
    # proxy to decide whether an ``r/<path>`` request is a submodule this
    # environment's repo actually declared — the proxy never trusts a
    # node-supplied list. Mirrors ``mc_tasks.config_snapshot.submodule_paths``.
    submodule_paths = fields.JSONField(default=list)
    # Per-environment init commands (dependency links, config copies). Run once
    # when the working tree is first prepared; see the plan doc §5.
    init_commands = fields.JSONField(default=list)
    # 平台管理的代码目录（worktree 模式的 envs/<id>/repo、fresh 模式的 external_path
    # clone）备好了没有。clone 是**建环境**这一侧的事、异步跑：
    #   provisioning — clone 在途（建环境后、重试后）
    #   ready        — 目录可用（external/shared 没有可准备的，建好即 ready）
    #   failed       — clone 失败，原因在 provision_error，可重试
    # 派发闸门按它判定：非 ready 的环境不接任务（节点只切不 clone，见
    # prepareWorktree）——clone 属于环境，任务路径不再兜底。
    provision_state = fields.CharField(max_length=16, default="ready")
    provision_error = fields.TextField(null=True)
    provisioned_at = fields.DatetimeField(null=True)
    # Bumped on every resource-set edit. The node reports back the revision it
    # last synced so the page can say "配置已改，待同步".
    revision = fields.BigIntField(default=0)
    synced_revision = fields.BigIntField(default=0)
    last_synced_at = fields.DatetimeField(null=True)
    # Last sync error text (redacted), surfaced on the environment page so a
    # failed install is visible instead of silently missing.
    last_sync_error = fields.TextField(null=True)
    # 本环境的会话后台同步间隔（秒）。NULL = 跟随全局默认
    # （``settings.env_session_sync_interval``）；0 = 本环境关闭定时同步；
    # >0 = 本环境专用间隔（覆盖全局）。纯显示副本的对账节奏，改动立即生效，
    # 不影响节点、不影响手动「同步数据」按钮。
    session_sync_interval = fields.IntField(null=True)
    # agents.metadata JSONB（合并后随行暴露）：部分编辑器专属属性 +
    # 智能体身份级开关（use_editor_credentials 等）。环境读取方用得少但
    # 派发路径（create_task 的 keyless 判定）要读，声明进模型免 raw SQL。
    metadata = fields.JSONField(default=dict)
    # 智能体自己的 git 绑定（D6 后智能体即环境；用户口径：git 跟人走，
    # 智能体选最多一个仓库）。git_identity_id 指人名下的凭据，repo_url 是
    # 显式仓库地址——都空 = 不绑仓库（纯对话/工具型）；clone 链路取凭据时
    # 优先这里，回落人默认，再回落项目（历史行为）。
    git_identity_id = fields.UUIDField(null=True)
    repo_url = fields.TextField(null=True)
    created_at = fields.DatetimeField(auto_now_add=True)
    updated_at = fields.DatetimeField(auto_now=True)

    class Meta:
        table = "agents"
        # 名字不再唯一：env_id 才是节点运行时身份。
        indexes = (("node_id",), ("project_id",))


class AgentGitRepo(Model):
    """智能体的一个 git 仓库配置（多仓支持：工作目录下一层子目录）。

    ``mc_agent_git_repos`` 是**唯一事实源**；``agents.repo_url/git_identity_id``
    是主仓（``is_primary=true``）的反规范化副本——保留它们让 git 代理 main
    scope、``_env_git_spec`` 回落链、``_build_session`` 主仓派发等大量单仓读
    路径不用动。增删改配置时同步写回主仓列。

    ``name`` 是 clone 目标子目录名（工作目录的下一层），单段安全字符
    （语义同节点 ``safeSubdirSegment``、服务端 ``_safe_subdir``），agent 内唯一；
    从 repo URL basename 自动派生，UI 可改。``git_identity_id`` 指人名下的
    GitIdentity（owner 硬校验在取凭据处，见 ``agent_git._resolve_credential``）。

    目录布局（由 clone 链路消费本表）：
    * 内置（server 模式）：``data/agents/<id>/<name>/``
    * 节点（worktree 模式）：共享 checkout ``envs/<env_id>/repos/<name>/``，
      任务 worktree ``envs/<env_id>/worktrees/<task_id>/<name>/``
    """

    id = fields.UUIDField(pk=True)
    # agents.id（int UI 路由身份），不是 env_id——配置挂在智能体名下。
    agent_id = fields.IntField()
    name = fields.CharField(max_length=64)
    repo_url = fields.TextField()
    # 独立仓库注册表（mc_git_repos）的外键。repo_url 保留为过渡：历史行可能
    # 尚未回填 repo_id（ensure_registry_backfill 幂等收敛），所有新写入都会
    # 在绑定创建/更新链路上填好。跨用户去重按注册表归一 URL 做，简介只存一份。
    repo_id = fields.UUIDField(null=True)
    git_identity_id = fields.UUIDField(null=True)
    branch = fields.CharField(max_length=256, null=True)
    is_primary = fields.BooleanField(default=False)
    # per-repo provision 状态（语义同 agents 行那套三态）；agents.provision_state
    # 变聚合值（任一 failed→failed，任一 provisioning→provisioning，否则 ready）。
    provision_state = fields.CharField(max_length=16, default="ready")
    provision_error = fields.TextField(null=True)
    provisioned_at = fields.DatetimeField(null=True)
    created_at = fields.DatetimeField(auto_now_add=True)

    class Meta:
        table = "mc_agent_git_repos"
        unique_together = (("agent_id", "name"),)


class TaskEnvironmentResource(Model):
    """A skill/MCP/plugin the user added to an environment (desired state).

    Stores a *reference* (``resource_id`` into ``mc_resource_references``), not a
    resolved wire spec — the same rule tasks already follow. Resolution to a full
    spec (and, for MCP, minting a token) happens per dispatch, so no credential
    is ever persisted here.
    """

    id = fields.UUIDField(pk=True)
    env_id = fields.UUIDField()
    kind = fields.CharField(max_length=16)
    resource_id = fields.UUIDField()
    # Display snapshot so the page can render without re-resolving every row.
    name = fields.CharField(max_length=255, default="")
    version = fields.CharField(max_length=64, default="")
    created_at = fields.DatetimeField(auto_now_add=True)

    class Meta:
        table = "mc_task_environment_resources"
        unique_together = (("env_id", "kind", "resource_id"),)
        indexes = (("env_id", "kind"),)


class TaskEnvironmentInstalled(Model):
    """What a node last reported as physically present in an environment HOME.

    This is the *observed* side of the diff. It is replaced wholesale by each
    inventory report, so a row here means "the node saw this on disk at
    ``reported_at``" — including things installed by hand, which show up as
    extras with no matching :class:`TaskEnvironmentResource`.

    MCP never appears here: it is not a file, so there is nothing on disk to
    inventory.
    """

    id = fields.UUIDField(pk=True)
    env_id = fields.UUIDField()
    kind = fields.CharField(max_length=16)
    # Directory name on the node, which is what the runtime activates by name.
    name = fields.CharField(max_length=255)
    version = fields.CharField(max_length=64, default="")
    reported_at = fields.DatetimeField()

    class Meta:
        table = "mc_task_environment_installed"
        unique_together = (("env_id", "kind", "name"),)
        indexes = (("env_id",),)


class NodeSystemEnvEntry(Model):
    """One resource a node reported present in its operator's real HOME.

    The system tier (``env_mode="system"``) has no environment row — it *is* the
    operator's HOME — so this table is keyed by ``node_id`` rather than
    ``env_id``: one node, one operator HOME. It exists because the providers
    already discover whatever the operator installed there (claude reads
    ``~/.claude/skills``, others read ``~/.agents/{skills,plugins}``, gemini
    ``~/.gemini/extensions``, MCP ``~/.mcp.json``), yet none of it was visible to
    the server — a system-env task silently got capabilities nobody could see.

    Replaced wholesale by each inventory report, like
    :class:`TaskEnvironmentInstalled`: a row means "the node saw this at
    ``reported_at``".

    ``platform_managed`` separates what we installed from what the operator did.
    It is the authorization boundary for removal: the node refuses to delete
    anything absent from its own manifest, so an operator's hand-installed
    resource can be shown but never removed through the API.

    Unlike the shared-tier table this DOES carry MCP rows — display only, because
    writing the operator's MCP config would leak per-task credentials into a
    directory other things read.

    Identity is (node_id, kind, provider, name): the node reports MCP entries
    keyed (provider, name) on purpose — the same server name in two editors'
    configs is two capabilities, because each runtime loads its own definition
    — so ``provider`` must be part of the unique key or such a report dies on
    insert. File kinds can never collide across providers (the node merges
    same-name files into one row), so the wider key costs nothing there.
    """

    id = fields.UUIDField(pk=True)
    node_id = fields.CharField(max_length=128)
    kind = fields.CharField(max_length=16)  # skill | plugin | mcp
    name = fields.CharField(max_length=255)
    version = fields.CharField(max_length=64, default="")
    # Provider whose discovery path this was found under — i.e. which editor's
    # own config/directory declared it. Empty only for the .agents standard tree
    # (no single owner); ~/.mcp.json is claude's project-level config, so MCP
    # rows always carry an editor here.
    provider = fields.CharField(max_length=32, default="")
    # Editors that would actually LOAD this entry in a system-env session,
    # comma-joined ("" for rows reported by a node predating the field). The
    # node owns this fact — it knows the scan targets and the runtime read
    # rules — and the console groups its per-editor tabs by it.
    readers = fields.CharField(max_length=64, default="")
    # HOME-relative path, so the console can explain where an entry came from.
    path = fields.CharField(max_length=512, default="")
    # Best-effort human description (SKILL.md frontmatter / plugin manifest);
    # empty is normal — MCP configs carry none.
    description = fields.CharField(max_length=1024, default="")
    platform_managed = fields.BooleanField(default=False)
    # Set once a local resource has been archived into the platform library, so
    # the UI can show 已入库 and other nodes/environments can reuse it.
    archived_reference_id = fields.UUIDField(null=True)
    reported_at = fields.DatetimeField()

    class Meta:
        table = "mc_node_system_env_entries"
        unique_together = (("node_id", "kind", "provider", "name"),)
        indexes = (("node_id",),)


# ═══════════════════════════════════════════════════════════════════════════
# 独立仓库注册表（mc_git_repos）：跨用户按归一 URL 去重，一仓只生成一次 AI 简介。
#
# 为什么放在本模块而不是新开 models_git_registry.py：本模块已登记进
# ``database.py`` 的 ``MODEL_MODULES``——generate_schemas 负责建表、
# ``_ensure_additive_columns`` 负责给 ``mc_agent_git_repos`` 补 ``repo_id``
# 列，新模块就得再走 models_work_task_wakeup 那套手动自举 + 登记
# ``MODEL_MODULES``（后者不归本批次改），收益为零。表与函数都收在这里。
# ═══════════════════════════════════════════════════════════════════════════

# AI 简介状态机：pending（待生成）→ generating（已派智能体识别，会话在途）→
# generated（成功）/ failed（失败，可重试）；manual（人手填写）永不自动覆盖。
DESC_PENDING = "pending"
DESC_GENERATING = "generating"
DESC_GENERATED = "generated"
DESC_FAILED = "failed"
DESC_MANUAL = "manual"
DESCRIPTION_STATES = (DESC_PENDING, DESC_GENERATING, DESC_GENERATED, DESC_FAILED, DESC_MANUAL)


def normalize_repo_url(repo_url: str) -> str:
    """仓库地址归一：同一仓库的多种写法收敛成同一个 key。

    规则：git@host:path / ssh:// 形态翻成 https；scheme+host 小写；
    http 统一成 https（裸 http 只是写法差异，仓库还是同一个）；去 .git 尾、
    去末斜杠、去 query/fragment。path 保留原大小写——GitLab/Gitee 对
    namespace 大小写敏感，不能整体 lower。

    归一不出 http(s) 形态（空串、file:// 等）返回空串，调用方据此跳过。
    """
    text = str(repo_url or "").strip()
    if not text:
        return ""
    # scp 形态：git@host:owner/repo(.git) → https://host/owner/repo
    if text.startswith("git@") and ":" in text:
        host, _, path = text[4:].partition(":")
        text = f"https://{host.strip()}/{path.strip()}"
    # ssh://git@host/owner/repo → https://host/owner/repo
    if text.startswith("ssh://"):
        parts = urlsplit(text)
        if not (parts.hostname or ""):
            return ""
        text = f"https://{parts.hostname.lower()}{parts.path}"
    parts = urlsplit(text)
    host = (parts.hostname or "").lower()
    if not host:
        return ""  # 无 host（相对路径 / file:// 等）不是远端仓库
    scheme = "https"  # 统一 https
    port = parts.port
    netloc = host if port in (None, 443, 80) else f"{host}:{port}"
    path = (parts.path or "").rstrip("/")
    if path.lower().endswith(".git"):
        path = path[:-4]
    path = path.rstrip("/")
    return urlunsplit((scheme, netloc, path, "", ""))


def display_name_from_url(repo_url: str) -> str:
    """从（归一）URL basename 派生展示名，派生不出回落 host；与 agent_git 同口径。"""
    normalized = normalize_repo_url(repo_url)
    if not normalized:
        return ""
    base = normalized.rsplit("/", 1)[-1] if "/" in normalized else normalized
    base = base or normalized.rsplit("/", 1)[-1] or ""
    return base[:128] or "repo"


def _coerce_uuid(value) -> "uuid.UUID | None":
    """宽容地把任意输入转成 UUID（拿不准就 None——owner 只是记录字段）。"""
    if value is None:
        return None
    if isinstance(value, uuid.UUID):
        return value
    try:
        return uuid.UUID(str(value))
    except (TypeError, ValueError, AttributeError):
        return None


class GitRepoRegistry(Model):
    """独立仓库注册表 — ``mc_git_repos``。

    一行 = 一个**远端仓库**（按 :func:`normalize_repo_url` 归一后唯一去重），
    与具体智能体解耦：多个智能体（跨用户也行）绑同一个仓库时共享这一行的
    AI 简介，避免一仓多绑重复生成、也避免把凭据语境带进简介。

    ``AgentGitRepo.repo_id`` 指向本表（可空，存量行由
    :func:`ensure_registry_backfill` 幂等回填）；``AgentGitRepo.repo_url``
    保留为过渡，等消费方全部改读 repo_id 后再退役。

    简介字段由 ``user_platform.repo_summary_service`` 后台生成：pending →
    generated / failed（可重试）；manual 由人写入，自动生成永不覆盖。
    """

    id = fields.UUIDField(pk=True)
    # 归一后的仓库地址（唯一索引 = 跨用户去重的 key）
    repo_url_normalized = fields.CharField(max_length=512, unique=True)
    # URL basename 展示名（description 生成前也能显示点东西）
    display_name = fields.CharField(max_length=128, default="")
    # 2-3 句中文简介（项目是什么/技术栈/结构要点）；不含代码内容与凭据
    description = fields.TextField(default="")
    # pending / generated / failed / manual（manual 永不自动覆盖）
    description_state = fields.CharField(max_length=16, default=DESC_PENDING)
    # 上次生成时间 / 生成用模型（审计用，可空）
    description_at = fields.DatetimeField(null=True)
    description_model = fields.CharField(max_length=128, null=True)
    # 首个添加者（仅记录来源，不做权限判定——注册表本身跨用户共享）
    owner_user_id = fields.UUIDField(null=True)
    created_at = fields.DatetimeField(auto_now_add=True)
    updated_at = fields.DatetimeField(auto_now=True)

    class Meta:
        table = "mc_git_repos"

    def to_dict(self) -> dict:
        """注册表行 → API 契约 dict（时间 ISO 字符串；含简介与状态）。"""
        return {
            "id": str(self.id),
            "repo_url_normalized": self.repo_url_normalized,
            "display_name": self.display_name or "",
            "description": self.description or "",
            "description_state": self.description_state or DESC_PENDING,
            "description_at": (
                self.description_at.isoformat() if self.description_at else None
            ),
            "description_model": self.description_model,
            "owner_user_id": str(self.owner_user_id) if self.owner_user_id else None,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "updated_at": self.updated_at.isoformat() if self.updated_at else None,
        }


async def find_or_create_repo(
    repo_url: str,
    *,
    owner_user_id=None,
    trigger_summary: bool = True,
) -> tuple[GitRepoRegistry, bool]:
    """按归一 URL 找到（或建出）注册表行。返回 ``(row, created)``。

    绑定创建/更新链路在写 ``mc_agent_git_repos`` 前后调它：
    * 命中 → 复用（简介已存在则零成本，绝不重生成）；
    * 未命中 → 建行（``description_state=pending``）并触发后台生成任务
      （fire-and-forget，不阻塞绑定主流程；失败只记日志）。

    并发同 URL 由唯一索引兜底：撞唯一约束时重读既有行（不报错）。
    """
    normalized = normalize_repo_url(repo_url)
    if not normalized:
        raise ValueError("仓库地址无法归一（空或非 http(s)/git@ 形态）")
    _ensure_backfill_scheduled()
    existing = await GitRepoRegistry.get_or_none(repo_url_normalized=normalized)
    if existing is not None:
        return existing, False
    try:
        row = await GitRepoRegistry.create(
            repo_url_normalized=normalized,
            display_name=display_name_from_url(normalized),
            description="",
            description_state=DESC_PENDING,
            owner_user_id=_coerce_uuid(owner_user_id),
        )
    except Exception:  # noqa: BLE001 — 并发建行撞唯一索引：重读既有行
        row = await GitRepoRegistry.get_or_none(repo_url_normalized=normalized)
        if row is None:
            raise
        return row, False
    if trigger_summary:
        try:
            from user_platform.repo_summary_service import schedule_repo_summary

            schedule_repo_summary(str(row.id))
        except Exception as exc:  # noqa: BLE001 — 调度失败不影响绑定主流程
            logger.warning("[git-registry] schedule summary failed repo=%s: %s", row.id, exc)
    return row, True


# 进程级回填标记：成功跑满一轮后不再重复全表扫描（force=True 可重跑）。
_BACKFILL_STATE = {"done": False, "running": False}


def _ensure_backfill_scheduled() -> None:
    """首次访问时把回填丢后台（fire-and-forget，best-effort）。

    这样绑定创建路径不必显式 await 回填；没有事件循环（同步上下文）时跳过，
    测试可显式 await ensure_registry_backfill()。
    """
    if _BACKFILL_STATE["done"] or _BACKFILL_STATE["running"]:
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return

    async def _runner() -> None:
        try:
            await ensure_registry_backfill()
        except Exception:  # noqa: BLE001 — ensure_registry_backfill 内部已兜底
            logger.warning("[git-registry] background backfill crashed", exc_info=True)

    task = loop.create_task(_runner())

    def _done(t: "asyncio.Task") -> None:
        try:
            t.result()
        except Exception:  # noqa: BLE001
            pass

    task.add_done_callback(_done)


async def ensure_registry_backfill(*, force: bool = False) -> dict:
    """存量 ``mc_agent_git_repos`` → 注册表收敛（幂等、best-effort）。

    按归一 URL 把每条绑定收敛进 ``mc_git_repos``（同 URL 多行 → 同一 repo_id），
    并把 ``repo_id`` 写回绑定行（ queryset update，不触发信号防递归）。跑满
    一轮后置进程级标记，后续调用直接跳过；失败不置标记，下次再试。
    ``force=True`` 重跑（测试/手动修复用）。

    启动/首次访问时调用：绑定创建路径（信号 + provision 链路）与本模块首次
    使用都会走到。任何失败只记日志，绝不炸绑定主流程。
    """
    if (_BACKFILL_STATE["done"] or _BACKFILL_STATE["running"]) and not force:
        return {"ok": True, "skipped": True, "repos": 0, "linked": 0}
    if _BACKFILL_STATE["running"]:
        return {"ok": True, "skipped": True, "repos": 0, "linked": 0}
    _BACKFILL_STATE["running"] = True
    linked = total = 0
    try:
        rows = list(await AgentGitRepo.all())
        for row in rows:
            total += 1
            try:
                reg, _ = await find_or_create_repo(row.repo_url, trigger_summary=True)
            except ValueError:
                continue  # 归一不出 http(s) 形态（脏数据）——跳过不炸
            except Exception as exc:  # noqa: BLE001 — 单行失败不连坐
                logger.warning(
                    "[git-registry] backfill row failed agent=%s name=%s: %s",
                    row.agent_id, row.name, exc,
                )
                continue
            if str(row.repo_id or "") != str(reg.id):
                await AgentGitRepo.filter(id=row.id).update(repo_id=reg.id)
                linked += 1
        _BACKFILL_STATE["done"] = True
        logger.info(
            "[git-registry] backfill done: %s binding(s) scanned, %s linked",
            total, linked,
        )
        return {"ok": True, "skipped": False, "repos": total, "linked": linked}
    except Exception as exc:  # noqa: BLE001 — 表缺失/连不上等：下次再试
        logger.warning("[git-registry] backfill aborted: %s", exc)
        return {"ok": False, "skipped": False, "repos": total, "linked": 0, "error": str(exc)}
    finally:
        _BACKFILL_STATE["running"] = False


async def get_repo_summaries(repo_ids) -> dict[str, dict]:
    """批量读注册表简介：``{repo_id: {"display_name", "description"}}``。

    供展示侧（小队/任务页等）读用；id 给非法值直接跳过（best-effort）。
    """
    wanted: list[uuid.UUID] = []
    for rid in repo_ids or []:
        coerced = _coerce_uuid(rid)
        if coerced is not None:
            wanted.append(coerced)
    if not wanted:
        return {}
    rows = await GitRepoRegistry.filter(id__in=list(dict.fromkeys(wanted)))
    return {
        str(row.id): {
            "display_name": row.display_name or "",
            "description": row.description or "",
            # 状态带上（pending/generated/failed/manual）：展示侧区分「人工」
            # 小标与「识别中」。多出的键对旧调用方无影响（只取所需键）。
            "description_state": row.description_state or DESC_PENDING,
        }
        for row in rows
    }


def _schedule_registry_link(instance) -> None:
    """把绑定行的注册表挂接丢到后台（fire-and-forget，schedule_repo_summary 同款）。

    无运行中事件循环（同步上下文/SQLite 测试）时退化为同步 await 语义不可用，
    直接跳过——回填与后续 save 兜底。repo_id 回写在后台任务里做，失败只日志。
    """
    url = str(instance.repo_url or "").strip()
    if not url:
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return

    async def _runner() -> None:
        try:
            reg, _ = await find_or_create_repo(url)
            if str(instance.repo_id or "") != str(reg.id):
                # queryset update：不发信号（防递归），也不惊动 updated_at 之外的列
                await AgentGitRepo.filter(id=instance.id).update(repo_id=reg.id)
                instance.repo_id = reg.id
        except Exception as exc:  # noqa: BLE001 — 挂接失败不影响绑定主流程
            logger.warning(
                "[git-registry] signal hook failed agent=%s name=%s: %s",
                getattr(instance, "agent_id", "?"), getattr(instance, "name", "?"), exc,
            )

    task = loop.create_task(_runner())

    def _done(t: "asyncio.Task") -> None:
        try:
            t.result()
        except Exception:  # noqa: BLE001
            pass

    task.add_done_callback(_done)


def _register_agent_git_repo_signal() -> None:
    """给 ``AgentGitRepo`` 挂 post_save 信号：绑定行落库即挂注册表（后台）。

    为什么用信号而不是改创建端点：``mc_agent_git_repos`` 的唯一写入端点在
    ``agent_service_v2/api.py``（本批次禁止改动），信号在 ORM 层覆盖所有
    ``AgentGitRepo.create()/save()``（含各测试与未来的新写入点），无需碰
    那个文件。queryset ``.update()`` 不发信号——URL 变更由 provision 链路
    （agent_git）补挂。

    处理器绝不抛异常、绝不阻塞保存：挂接丢后台（fire-and-forget），保存路径
    零新增等待；注册表挂接失败只影响简介，不影响绑定。
    """
    try:
        from tortoise.signals import post_save
    except Exception:  # noqa: BLE001 — 老版本 Tortoise 没有信号：退化成仅靠回填
        logger.warning("[git-registry] tortoise signals unavailable; backfill only")
        return

    @post_save(AgentGitRepo)
    async def _agent_git_repo_saved(sender, instance, created, using_db, update_fields):
        # 改后台（fire-and-forget）：绑定行落库的挂接不再阻塞保存主流程——
        # 保存路径零新增等待；repo_id 回写仍做，失败只记日志。
        try:
            _schedule_registry_link(instance)
        except Exception as exc:  # noqa: BLE001 — 挂接失败不影响绑定主流程
            logger.warning(
                "[git-registry] signal hook failed agent=%s name=%s: %s",
                getattr(instance, "agent_id", "?"), getattr(instance, "name", "?"), exc,
            )


_register_agent_git_repo_signal()

