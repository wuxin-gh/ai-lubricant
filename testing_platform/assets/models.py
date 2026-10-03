"""Tortoise models for the testing-platform **asset domain**.

Implements the tables defined in ``docs/ai-testing-platform/plans/01-asset-model.md``
§1–§4/§6 (cross-checked against ``design.md`` §15.3/§15.4/§15.12):

======  ==========================================================
表      说明
======  ==========================================================
``mc_test_tag``           标签（§1）
``mc_test_case``          用例——业务视角（§2，**不含步骤**）
``mc_test_case_tag``      用例↔标签 多对多（§2.2）
``mc_test_case_scenario`` 用例↔场景 多对多（§2.1）
``mc_test_scenario``      场景——实现视角（§3，含 local_vars/flow）
``mc_test_scenario_step`` 步骤——类型化（§4）
``mc_test_transport``     传输层/接口管理（design §15.4，含鉴权/公共数据）
``mc_test_method_module`` 方法脚本模块（§5.1：base 基础库 / project 项目库）
``mc_test_method``        方法注册表（§5.1）
``mc_test_dataset``       数据集（§6 / design §15.4）
``mc_test_change_record`` 变更记录（design §15.12，唯一版本机制）
======  ==========================================================

Conventions follow ``user_platform/models_project.py`` and the sibling
``testing_platform/knowledge/models.py``:

* ``id`` is a UUID primary key,
* ``mc_`` table prefix,
* JSONB payloads use ``JSONField``,
* every ``*_id`` that points at a table **not** built in this package
  (``dataset_id`` / ``transport_id`` / ``env_id``) stays a plain ``UUIDField``
  placeholder — see §2/§3 of the plan (``transport_id`` 明确「先留」).

``mc_test_scenario_step.scenario_id`` is a real FK (§4) to ``mc_test_scenario``;
the many-to-many link tables use plain UUID columns, mirroring
``mc_knowledge_edge``'s ``(from_id, to_id)`` style.

The same tables are exposed to the raw asyncpg path used by the main service:
``DDL`` + ``create_tables_via_pg()`` keep a ``PostgresClient``-only deployment
able to create the schema without Tortoise being initialized.
"""
from __future__ import annotations

from tortoise import fields
from tortoise.models import Model

# --------------------------------------------------------------------------
# Raw DDL mirroring the models below (for ``PostgresClient.pool`` deployments).
# Order matters: parent tables before children (scenario before step).
# --------------------------------------------------------------------------
DDL = [
    """
    CREATE TABLE IF NOT EXISTS mc_test_tag (
        id           UUID PRIMARY KEY,
        code         VARCHAR(64)  NOT NULL,
        project_id   UUID         NOT NULL,
        name         VARCHAR(128) NOT NULL,
        category     VARCHAR(32)  NOT NULL,
        description  TEXT,
        created_at   TIMESTAMPTZ  NOT NULL DEFAULT now(),
        updated_at   TIMESTAMPTZ  NOT NULL DEFAULT now(),
        UNIQUE (project_id, code)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS mc_test_case (
        id                UUID PRIMARY KEY,
        code              VARCHAR(32)  NOT NULL,
        project_id        UUID         NOT NULL,
        title             VARCHAR(512) NOT NULL,
        intent            TEXT,
        preconditions     JSONB        NOT NULL DEFAULT '{}'::jsonb,
        expected          JSONB        NOT NULL DEFAULT '{}'::jsonb,
        dataset_id        UUID,
        confirm_source    VARCHAR(32)  NOT NULL,
        confirm_ref       JSONB        NOT NULL DEFAULT '{}'::jsonb,
        priority          VARCHAR(8),
        automation_status VARCHAR(32)  NOT NULL DEFAULT 'not_automated',
        status            VARCHAR(32)  NOT NULL DEFAULT 'draft',
        version           INTEGER      NOT NULL DEFAULT 1,
        created_by        UUID         NOT NULL,
        created_at        TIMESTAMPTZ  NOT NULL DEFAULT now(),
        updated_at        TIMESTAMPTZ  NOT NULL DEFAULT now(),
        UNIQUE (project_id, code)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS mc_test_case_tag (
        id         UUID PRIMARY KEY,
        case_id    UUID NOT NULL,
        tag_id     UUID NOT NULL,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        UNIQUE (case_id, tag_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS mc_test_case_scenario (
        id           UUID PRIMARY KEY,
        case_id      UUID    NOT NULL,
        scenario_id  UUID    NOT NULL,
        is_primary   BOOLEAN NOT NULL DEFAULT false,
        "order"      INTEGER NOT NULL DEFAULT 0,
        created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
        UNIQUE (case_id, scenario_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS mc_test_scenario (
        id           UUID PRIMARY KEY,
        code         VARCHAR(32)  NOT NULL,
        project_id   UUID         NOT NULL,
        name         VARCHAR(512) NOT NULL,
        purpose      TEXT,
        transport_id UUID,
        env_id       UUID,
        local_vars   JSONB NOT NULL DEFAULT '{}'::jsonb,
        flow         JSONB NOT NULL DEFAULT '{}'::jsonb,
        exec_mode    VARCHAR(32)  NOT NULL DEFAULT 'script_only',
        status       VARCHAR(32)  NOT NULL DEFAULT 'draft',
        version      INTEGER      NOT NULL DEFAULT 1,
        created_at   TIMESTAMPTZ  NOT NULL DEFAULT now(),
        updated_at   TIMESTAMPTZ  NOT NULL DEFAULT now(),
        UNIQUE (project_id, code)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS mc_test_scenario_step (
        id           UUID PRIMARY KEY,
        scenario_id  UUID         NOT NULL REFERENCES mc_test_scenario(id) ON DELETE CASCADE,
        step_key     VARCHAR(128) NOT NULL,
        seq          INTEGER      NOT NULL,
        name         VARCHAR(512),
        description  TEXT,
        type         VARCHAR(32)  NOT NULL,
        params       JSONB        NOT NULL DEFAULT '{}'::jsonb,
        pre_cond     JSONB        NOT NULL DEFAULT '[]'::jsonb,
        post_checks  JSONB        NOT NULL DEFAULT '[]'::jsonb,
        post_cond    JSONB        NOT NULL DEFAULT '[]'::jsonb,
        on_error     VARCHAR(64),
        enabled      BOOLEAN      NOT NULL DEFAULT true,
        created_at   TIMESTAMPTZ  NOT NULL DEFAULT now(),
        updated_at   TIMESTAMPTZ  NOT NULL DEFAULT now(),
        UNIQUE (scenario_id, step_key)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS mc_test_change_record (
        id             UUID PRIMARY KEY,
        entity_type    VARCHAR(32) NOT NULL,
        entity_id      UUID        NOT NULL,
        change_reason  TEXT        NOT NULL,
        field_changes  JSONB       NOT NULL DEFAULT '{}'::jsonb,
        propagation    JSONB       NOT NULL DEFAULT '{}'::jsonb,
        rollback_ref   JSONB,
        created_at     TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS mc_test_transport (
        id              UUID PRIMARY KEY,
        code            VARCHAR(128) NOT NULL,
        project_id      UUID         NOT NULL,
        kind            VARCHAR(8)   NOT NULL DEFAULT 'http',
        auth            JSONB        NOT NULL DEFAULT '{}'::jsonb,
        common_headers  JSONB        NOT NULL DEFAULT '{}'::jsonb,
        common_params   JSONB        NOT NULL DEFAULT '{}'::jsonb,
        path_rewrite    JSONB        NOT NULL DEFAULT '{}'::jsonb,
        status          VARCHAR(32)  NOT NULL DEFAULT 'draft',
        version         INTEGER      NOT NULL DEFAULT 1,
        created_at      TIMESTAMPTZ  NOT NULL DEFAULT now(),
        updated_at      TIMESTAMPTZ  NOT NULL DEFAULT now(),
        UNIQUE (project_id, code)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS mc_test_method_module (
        id            UUID PRIMARY KEY,
        code          VARCHAR(128) NOT NULL,
        project_id    UUID,
        kind          VARCHAR(16)  NOT NULL,
        name          VARCHAR(256) NOT NULL,
        description   TEXT,
        source        TEXT         NOT NULL DEFAULT '',
        async_native  BOOLEAN      NOT NULL DEFAULT false,
        status        VARCHAR(32)  NOT NULL DEFAULT 'draft',
        version       INTEGER      NOT NULL DEFAULT 1,
        created_at    TIMESTAMPTZ  NOT NULL DEFAULT now(),
        updated_at    TIMESTAMPTZ  NOT NULL DEFAULT now(),
        UNIQUE (project_id, code)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS mc_test_method (
        id          UUID PRIMARY KEY,
        module_id   UUID         NOT NULL REFERENCES mc_test_method_module(id) ON DELETE CASCADE,
        name        VARCHAR(128) NOT NULL,
        full_ref    VARCHAR(256) NOT NULL,
        signature   JSONB        NOT NULL DEFAULT '{}'::jsonb,
        is_async    BOOLEAN      NOT NULL DEFAULT false,
        description TEXT,
        created_at  TIMESTAMPTZ  NOT NULL DEFAULT now(),
        updated_at  TIMESTAMPTZ  NOT NULL DEFAULT now(),
        UNIQUE (module_id, name)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS mc_test_dataset (
        id          UUID PRIMARY KEY,
        code        VARCHAR(128) NOT NULL,
        project_id  UUID         NOT NULL,
        "schema"    JSONB        NOT NULL DEFAULT '{}'::jsonb,
        rows        JSONB        NOT NULL DEFAULT '[]'::jsonb,
        version     INTEGER      NOT NULL DEFAULT 1,
        created_at  TIMESTAMPTZ  NOT NULL DEFAULT now(),
        updated_at  TIMESTAMPTZ  NOT NULL DEFAULT now(),
        UNIQUE (project_id, code)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_test_case_project     ON mc_test_case(project_id)",
    "CREATE INDEX IF NOT EXISTS idx_test_tag_project      ON mc_test_tag(project_id)",
    "CREATE INDEX IF NOT EXISTS idx_test_scenario_project ON mc_test_scenario(project_id)",
    "CREATE INDEX IF NOT EXISTS idx_test_step_scenario    ON mc_test_scenario_step(scenario_id)",
    "CREATE INDEX IF NOT EXISTS idx_test_case_tag_case    ON mc_test_case_tag(case_id)",
    "CREATE INDEX IF NOT EXISTS idx_test_case_tag_tag     ON mc_test_case_tag(tag_id)",
    "CREATE INDEX IF NOT EXISTS idx_test_cs_case          ON mc_test_case_scenario(case_id)",
    "CREATE INDEX IF NOT EXISTS idx_test_cs_scenario      ON mc_test_case_scenario(scenario_id)",
    "CREATE INDEX IF NOT EXISTS idx_test_change_entity    ON mc_test_change_record(entity_type, entity_id)",
    "CREATE INDEX IF NOT EXISTS idx_test_transport_project ON mc_test_transport(project_id)",
    "CREATE INDEX IF NOT EXISTS idx_test_module_project   ON mc_test_method_module(project_id)",
    "CREATE INDEX IF NOT EXISTS idx_test_method_module    ON mc_test_method(module_id)",
    "CREATE INDEX IF NOT EXISTS idx_test_method_fullref   ON mc_test_method(full_ref)",
    "CREATE INDEX IF NOT EXISTS idx_test_dataset_project  ON mc_test_dataset(project_id)",
]

#: ``mc_test_tag.category`` 枚举（§1 固定四类，design §15.3 决策 1）
TAG_CATEGORIES: tuple[str, ...] = ("purpose", "priority", "module", "type")

#: ``mc_test_case.confirm_source`` 枚举（§2，创建依据，必填）
CASE_CONFIRM_SOURCES: tuple[str, ...] = ("debug", "doc", "user_confirm")

#: ``mc_test_case.status`` 状态机（§2）
CASE_STATUSES: tuple[str, ...] = (
    "draft",
    "pending_confirmation",
    "active",
    "deprecated",
    "archived",
)

#: ``mc_test_case.automation_status`` 枚举（§2）
CASE_AUTOMATION_STATUSES: tuple[str, ...] = (
    "not_automated",
    "in_progress",
    "automated",
    "broken",
)

#: ``mc_test_scenario.exec_mode`` 三模（design §15.4）
SCENARIO_EXEC_MODES: tuple[str, ...] = ("script_only", "hybrid", "ai_only")

#: ``mc_test_scenario.status`` 状态机（§3 / design 十六「脚本」）
SCENARIO_STATUSES: tuple[str, ...] = (
    "draft",
    "verified",
    "active",
    "broken",
    "archived",
)

#: ``mc_test_scenario_step.type`` 步骤类型（§4.2）
STEP_TYPES: tuple[str, ...] = (
    "request",
    "page",
    "android",
    "ios",
    "wait",
    "script",
    "check",
    "sql",
    "ws",
    "custom",
)

#: ``mc_test_change_record.entity_type`` 枚举（design §15.12）
#: transport / dataset / method_module 都带 ``version``，其版本变更同走本表
#: （design §15.3「版本机制统一」：一处版本真相，不另建 revision 表）。
CHANGE_ENTITY_TYPES: tuple[str, ...] = (
    "case",
    "scenario",
    "method",
    "method_module",
    "custom_tool",
    "knowledge_item",
    "task",
    "transport",
    "dataset",
)

#: ``mc_test_transport.kind`` 枚举（design §15.4）
TRANSPORT_KINDS: tuple[str, ...] = ("http", "ws")

#: ``mc_test_transport.status`` 状态机（design §15.4；沿用场景式生命周期）
TRANSPORT_STATUSES: tuple[str, ...] = (
    "draft",
    "verified",
    "active",
    "broken",
    "archived",
)

#: ``mc_test_method_module.kind`` 枚举（§5.1：base 平台基础库 / project 项目库）
METHOD_MODULE_KINDS: tuple[str, ...] = ("base", "project")

#: ``mc_test_method_module.status`` 状态机（design §15.5）
METHOD_MODULE_STATUSES: tuple[str, ...] = (
    "draft",
    "verified",
    "active",
    "deprecated",
    "archived",
)


class TestTag(Model):
    """标签（§1）。任务按标签选例，不直接选用例。

    ``category`` 固定四类（purpose/priority/module/type）以支撑组合筛选，
    ``name`` 自由（smoke/regression/p0/payment/nightly…）。
    """

    __test__ = False  # 类名以 Test 开头：告知 pytest 这不是测试用例

    id = fields.UUIDField(pk=True)
    code = fields.CharField(max_length=64)
    project_id = fields.UUIDField()
    name = fields.CharField(max_length=128)
    category = fields.CharField(max_length=32)  # purpose|priority|module|type
    description = fields.TextField(null=True)
    created_at = fields.DatetimeField(auto_now_add=True)
    updated_at = fields.DatetimeField(auto_now=True)

    class Meta:
        app = "testing_platform"
        table = "mc_test_tag"
        unique_together = (("project_id", "code"),)
        indexes = (("project_id",), ("category",))


class TestCase(Model):
    """用例——业务视角（§2）：**数据 + 场景引用 + 标签，不含步骤**。

    ``code`` 形如 ``TC-0001``，按 ``project_id`` 内 max+1 自增（service 层）。
    步骤属于场景（§2.1 关联表）；标签走 ``mc_test_case_tag``。
    """

    __test__ = False

    id = fields.UUIDField(pk=True)
    code = fields.CharField(max_length=32)
    project_id = fields.UUIDField()
    title = fields.CharField(max_length=512)
    intent = fields.TextField(null=True)  # 意图：一句话测什么
    preconditions = fields.JSONField(default=dict)  # 业务级前置条件
    expected = fields.JSONField(default=dict)  # 业务级预期结果
    dataset_id = fields.UUIDField(null=True)  # → mc_test_dataset（未建，占位）
    confirm_source = fields.CharField(max_length=32)  # debug|doc|user_confirm（必填）
    confirm_ref = fields.JSONField(default=dict)  # question_id / 文档 / 调试记录
    priority = fields.CharField(max_length=8, null=True)  # P0-P3
    automation_status = fields.CharField(max_length=32, default="not_automated")
    status = fields.CharField(max_length=32, default="draft")
    version = fields.IntField(default=1)
    created_by = fields.UUIDField()  # 设计者 = 责任人
    created_at = fields.DatetimeField(auto_now_add=True)
    updated_at = fields.DatetimeField(auto_now=True)

    class Meta:
        app = "testing_platform"
        table = "mc_test_case"
        unique_together = (("project_id", "code"),)
        indexes = (("project_id",), ("status",))


class TestCaseTag(Model):
    """用例↔标签 多对多（§2.2）。任务「跑所有 smoke 用例」按此表选例。"""

    __test__ = False

    id = fields.UUIDField(pk=True)
    case_id = fields.UUIDField()
    tag_id = fields.UUIDField()
    created_at = fields.DatetimeField(auto_now_add=True)

    class Meta:
        app = "testing_platform"
        table = "mc_test_case_tag"
        unique_together = (("case_id", "tag_id"),)
        indexes = (("case_id",), ("tag_id",))


class TestCaseScenario(Model):
    """用例↔场景 多对多（§2.1）。

    一个用例可挂多个场景（正常流/异常流），一个场景可服务多个用例；
    ``is_primary`` 标主场景（默认执行）。``order`` 是关联的排列顺序。
    """

    __test__ = False

    id = fields.UUIDField(pk=True)
    case_id = fields.UUIDField()
    scenario_id = fields.UUIDField()
    is_primary = fields.BooleanField(default=False)
    order = fields.IntField(default=0)
    created_at = fields.DatetimeField(auto_now_add=True)

    class Meta:
        app = "testing_platform"
        table = "mc_test_case_scenario"
        unique_together = (("case_id", "scenario_id"),)
        indexes = (("case_id",), ("scenario_id",))


class TestScenario(Model):
    """场景——实现视角（§3）：**步骤集合 + 局部变量管理**。

    ``local_vars`` 存局部变量定义与初值（§3.1，``{{local.xxx}}`` 跨步骤传递）；
    ``flow`` 存编排（条件/分支/提前结束/引用前置场景）。
    ``transport_id`` / ``env_id`` 指向尚未在本包建的表，先留空占位。
    """

    __test__ = False

    id = fields.UUIDField(pk=True)
    code = fields.CharField(max_length=32)
    project_id = fields.UUIDField()
    name = fields.CharField(max_length=512)
    purpose = fields.TextField(null=True)
    transport_id = fields.UUIDField(null=True)  # → mc_test_transport（先留）
    env_id = fields.UUIDField(null=True)  # → mc_test_environment（先留）
    local_vars = fields.JSONField(default=dict)  # 局部变量定义 + 初值
    flow = fields.JSONField(default=dict)  # 编排：conditions/early_exit/pre_scenarios
    exec_mode = fields.CharField(max_length=32, default="script_only")
    status = fields.CharField(max_length=32, default="draft")
    version = fields.IntField(default=1)
    created_at = fields.DatetimeField(auto_now_add=True)
    updated_at = fields.DatetimeField(auto_now=True)

    class Meta:
        app = "testing_platform"
        table = "mc_test_scenario"
        unique_together = (("project_id", "code"),)
        indexes = (("project_id",), ("status",))


class TestScenarioStep(Model):
    """步骤——类型化（§4）。

    ``step_key`` 场景内唯一（被 ``flow`` 引用）；``seq`` 是执行顺序的唯一真相
    （引擎按其排序）；``type`` 决定 ``params`` 结构（§4.2）；``post_checks``
    必填 ≥1 由**校验器**强制（§4.4），模型层不重复该规则。
    """

    __test__ = False

    id = fields.UUIDField(pk=True)
    # Python 属性是 ``scenario``（FK 关系对象），DB 列名经 ``source_field``
    # 锁定为 ``scenario_id``（§4 字段名）。``step.scenario_id`` 取裸 UUID，
    # ``step.scenario`` 取关联模型 —— 标准 Tortoise idiom。
    scenario = fields.ForeignKeyField(
        "testing_platform.TestScenario",
        related_name="steps",
        on_delete=fields.CASCADE,
        source_field="scenario_id",
    )
    step_key = fields.CharField(max_length=128)
    seq = fields.IntField()
    name = fields.CharField(max_length=512, null=True)
    description = fields.TextField(null=True)  # 人读：这步在干啥
    type = fields.CharField(max_length=32)  # request|page|android|ios|wait|script|check|sql|ws|custom
    params = fields.JSONField(default=dict)  # 结构随 type 变，支持 {{变量}}/method_ref
    pre_cond = fields.JSONField(default=list)  # 前置条件（断言列表）
    post_checks = fields.JSONField(default=list)  # 类型化后置校验
    post_cond = fields.JSONField(default=list)  # 后置赋值→写局部变量（{{local.x}} = ...，§3.1 流转）
    on_error = fields.CharField(max_length=64, null=True)  # retry|reinit|evict|fail|skip|abort
    enabled = fields.BooleanField(default=True)
    created_at = fields.DatetimeField(auto_now_add=True)
    updated_at = fields.DatetimeField(auto_now=True)

    class Meta:
        app = "testing_platform"
        table = "mc_test_scenario_step"
        unique_together = (("scenario_id", "step_key"),)
        indexes = (("scenario_id",),)


class TestChangeRecord(Model):
    """变更记录（design §15.12）——**变更必有因 + 唯一的版本机制**。

    用例/场景/方法/工具的版本与变更理由统一走本表；``field_changes`` 即
    字段级 diff，可重建任意时刻状态（design 十八「变更传导」）。``propagation``
    记录受影响的下游与同步状态；``rollback_ref`` 指向可回滚依据。
    """

    __test__ = False

    id = fields.UUIDField(pk=True)
    entity_type = fields.CharField(max_length=32)  # case|scenario|method|custom_tool|knowledge_item|task
    entity_id = fields.UUIDField()
    change_reason = fields.TextField()  # 必填（变更门）
    field_changes = fields.JSONField(default=dict)  # 字段级 diff
    propagation = fields.JSONField(default=dict)  # 受影响下游 + 同步状态
    rollback_ref = fields.JSONField(null=True)  # 可回滚依据
    created_at = fields.DatetimeField(auto_now_add=True)

    class Meta:
        app = "testing_platform"
        table = "mc_test_change_record"
        indexes = (("entity_type", "entity_id"),)


class TestTransport(Model):
    """传输层 / 接口管理（design §15.4）。

    存连接方式 + 鉴权 + 公共数据，被多个场景复用（``scenario.transport_id``）。
    ``auth`` 是 JSONB 登录流程 + ``re_login_on``（凭据只存引用，不存明文）；
    ``path_rewrite`` 是路径替换规则（``{"/api/v1": "{{env.api_prefix}}/v1"}``）。
    """

    __test__ = False

    id = fields.UUIDField(pk=True)
    code = fields.CharField(max_length=128)
    project_id = fields.UUIDField()
    kind = fields.CharField(max_length=8, default="http")  # http|ws
    auth = fields.JSONField(default=dict)  # 登录流程 + re_login_on；凭据只存引用
    common_headers = fields.JSONField(default=dict)
    common_params = fields.JSONField(default=dict)
    path_rewrite = fields.JSONField(default=dict)
    status = fields.CharField(max_length=32, default="draft")
    version = fields.IntField(default=1)
    created_at = fields.DatetimeField(auto_now_add=True)
    updated_at = fields.DatetimeField(auto_now=True)

    class Meta:
        app = "testing_platform"
        table = "mc_test_transport"
        unique_together = (("project_id", "code"),)
        indexes = (("project_id",),)


class TestMethodModule(Model):
    """方法脚本模块（§5.1）——Python 代码的唯一居所。

    ``kind=base`` 平台基础库（请求管理/缓存/网页/Android/iOS/时间/随机/加解密），
    ``project_id=null`` 表示全局；``kind=project`` 项目库绑项目。``source`` 存
    Python 源码（design §15.5 / 01 §8 决策 2：DB text，不落对象存储）。
    """

    __test__ = False

    id = fields.UUIDField(pk=True)
    code = fields.CharField(max_length=128)  # base.crypto / proj.payment
    project_id = fields.UUIDField(null=True)  # null = 全局（base）
    kind = fields.CharField(max_length=16)  # base|project
    name = fields.CharField(max_length=256)
    description = fields.TextField(null=True)
    source = fields.TextField(default="")  # Python 源码
    async_native = fields.BooleanField(default=False)  # 是否异步原生
    status = fields.CharField(max_length=32, default="draft")
    version = fields.IntField(default=1)
    created_at = fields.DatetimeField(auto_now_add=True)
    updated_at = fields.DatetimeField(auto_now=True)

    class Meta:
        app = "testing_platform"
        table = "mc_test_method_module"
        unique_together = (("project_id", "code"),)
        indexes = (("project_id",), ("kind",))


class TestMethod(Model):
    """方法注册表（§5.1）——模块内方法的签名登记。

    ``full_ref`` 形如 ``base.crypto.sign``（被步骤 ``method_ref`` 引用）；
    ``signature`` 是参数/返回契约（JSONB，供校验器与方法白名单核对）。
    """

    __test__ = False

    id = fields.UUIDField(pk=True)
    # Python 属性是 ``module``（FK 关系对象），DB 列名经 ``source_field``
    # 锁定为 ``module_id``（§5.1 字段名）——同 TestScenarioStep.scenario 的 idiom。
    module = fields.ForeignKeyField(
        "testing_platform.TestMethodModule",
        related_name="methods",
        on_delete=fields.CASCADE,
        source_field="module_id",
    )
    name = fields.CharField(max_length=128)  # 方法名，如 sign
    full_ref = fields.CharField(max_length=256)  # base.crypto.sign
    signature = fields.JSONField(default=dict)  # 参数/返回契约
    is_async = fields.BooleanField(default=False)  # 同步/异步
    description = fields.TextField(null=True)
    created_at = fields.DatetimeField(auto_now_add=True)
    updated_at = fields.DatetimeField(auto_now=True)

    class Meta:
        app = "testing_platform"
        table = "mc_test_method"
        unique_together = (("module_id", "name"),)
        indexes = (("module_id",), ("full_ref",))


class TestDataset(Model):
    """数据集（§6 / design §15.4）——参数化数据，一个场景可跑多组。
    """

    __test__ = False

    id = fields.UUIDField(pk=True)
    code = fields.CharField(max_length=128)
    project_id = fields.UUIDField()
    # ``schema`` 是保留关键字，属性用 ``schema`` 会踩 builtin 提示但合法；
    # 为可读性用 source_field 锁定列名，属性名取 ``schema`` 直接对应 design 字段。
    schema = fields.JSONField(default=dict)  # product_id: string ...
    rows = fields.JSONField(default=list)  # [{...}, {...}]
    version = fields.IntField(default=1)
    created_at = fields.DatetimeField(auto_now_add=True)
    updated_at = fields.DatetimeField(auto_now=True)

    class Meta:
        app = "testing_platform"
        table = "mc_test_dataset"
        unique_together = (("project_id", "code"),)
        indexes = (("project_id",),)


async def create_tables_via_pg() -> None:
    """Create ``mc_test_*`` tables through the platform raw PG client.

    Used by deployments where Tortoise is not initialized (main service path).
    Matches the platform convention ``from db import PostgresClient``.
    """
    from db import PostgresClient

    if not PostgresClient.pool:
        raise RuntimeError("PostgresClient.pool is not initialized")
    async with PostgresClient.pool.acquire() as conn:
        for stmt in DDL:
            await conn.execute(stmt)
