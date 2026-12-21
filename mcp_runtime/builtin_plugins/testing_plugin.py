"""内置 MCP 服务「testing」—— 测试域方法面（白名单版）。

2026-10-30 定版：testing 从「排除制」改「白名单制」。口径 = 用户拍的
「增删改查就够，最多加变更历史」+ 用例核心模型（用例 = 数据 + 场景引用 + 标签）：

* 保留域：case / scenario / api+api_folder / run / report / method_module /
  env / dataset / tag / script —— 共 49 个方法。
* 2026-11-18 pytest_runner 接入：+6（pytest.save/get/list/validate/verify +
  run.execute_pytest）→ 55。`device.command` 不进本面：真机命令走
  device_control 服务自己的 MCP token 通道（双 token 语义，见该插件）。
* 2026-11-19：`requirement.list`/`requirement.get` 从 agent 面退役——需求已搬
  wiki（2026-10-29 定版），agent 检索入口收敛到 kb.* 服务；旧方法仍读迁移前的
  mc_test_requirement（不更新），投影带正文易撑爆 MCP SSE。注册表方法保留给
  前端旧页与用例生成链。
* 收走的域：project / workflow / task / strategy / taskrun / comment / analyst /
  source / knowledge / craft / catalog / transport / release / reliability /
  tool / custom_tool / explore / genrun / proposal / question / coverage —— 平台已有对应域
  （任务/自动化/项目/知识库）或随需求/测试点迁 wiki 一并处理。
* `env.save` 是环境合并后的唯一写入口（环境本体 + 变量一次写全，全量替换）；
  `env.create/update/var.*` 仍在注册表与 HTTP 面（前端用），但不进 MCP。
* 变更历史只保留有实体表的：`api.changes` / `method_module.changes`。
* `run.get` 已含 status/summary；`run.scenarios` / `run.steps` 是执行的
  场景级/步骤级下钻（`run.get` 不嵌套它们，不能省）。

与其它六个域服务同源同一注册表；缺陷在 ``defect`` 服务（bug.*），不在本面。
"""
from __future__ import annotations

from mcp_runtime.builtin_plugins.platform_service_plugin import project_domain
from mcp_runtime.plugin_loader import PluginRegistrar

#: agent 动词白名单（方法全名，testing 面工具名=完整点号名）。
_ALLOW = frozenset({
    # ── 用例（数据 + 场景引用 + 标签 = 用例本体）──
    "case.create", "case.update", "case.get", "case.list",
    "case.link_scenario", "case.unlink_scenario", "case.scenarios",
    "case.tag", "case.tags",
    # ── 场景（步骤是场景本体）──
    "scenario.create", "scenario.update", "scenario.get", "scenario.list",
    "scenario.create_steps",
    # ── 执行（get 含 status/summary；scenarios/steps 是结果下钻）──
    "run.execute", "run.get", "run.list", "run.scenarios", "run.steps",
    # ── 报告 ──
    "report.generate", "report.get", "report.list",
    # ── 方法库（变更历史：changes）──
    "method_module.create", "method_module.update", "method_module.delete",
    "method_module.get", "method_module.list", "method_module.changes",
    # ── 接口（变更历史：changes；import_openapi 是批量建接口的入口）──
    "api.create", "api.update", "api.get", "api.list", "api.delete",
    "api.changes", "api.import_openapi",
    "api_folder.create", "api_folder.update", "api_folder.list", "api_folder.delete",
    # ── 环境（save = 一次写全：本体+变量全量替换，取代 var.* 四个来回）──
    "env.save", "env.list", "env.delete", "env.vars.resolve",
    # ── 数据/标签 ──
    "dataset.create", "dataset.update", "dataset.list", "dataset.delete",
    "tag.list",
    # ── 校验 ──
    "script.validate",
    # ── 交付小队（2026-11-05）：生成链只读 + 触发动词；人门三方法
    #    （testpoint.confirm / case.verdict / case.import）**不进本面**——
    #    「AI 不裁判」落到白名单层，确认/判决/入库永远是人。
    "case.generate", "case.enumerate", "scenario.generate",
    "testpoint.list", "testpoint.get",
    "proposal.list",
    "question.raise", "question.list",
    "coverage.summary", "coverage.report",
    "run.execute_waves",
    # 需求检索不在本面：需求已搬 wiki（2026-10-29 定版）。agent 唯一检索入口
    # 是 kb.* 服务（kb.search 元数据 → kb.doc.list 按模块分页 → kb.doc.get 正文）。
    # 旧的 requirement.list/get 读 mc_test_requirement（迁移前的表，不再更新），
    # 投影还带正文/脑图/九要素（单条 ~1.7KB，全量 1193 条 2.1MB，撑爆 MCP SSE
    # 单行）——agent 面退役（2026-11-19）；注册表方法与前端旧页/生成链保留。
    # ── pytest 场景脚本（2026-11-18 pytest_runner 接入）：生成链新环节的
    #    「写脚本 → 校验 → 收集级快检 → 真跑 → 回写」闭环。人门方法（confirm/
    #    verdict/import）不在此列；设备命令走 device_control 服务自己的 token
    #    通道（device.command 不进本面）。
    "pytest.save", "pytest.get", "pytest.list", "pytest.validate",
    "pytest.collect", "pytest.verify",
    "run.execute_pytest",
})


def register(reg: PluginRegistrar) -> None:
    # strip_prefix=False：testing 是多子域聚合（case/api/run...），
    # 去首个前缀会让 project.create 与 case.create 撞成两个 create。
    # 工具名保留完整点号名——与既有 /api/v1/testing/mcp 的命名一致。
    # 白名单与前缀取交集（"" 前缀匹配全部，实际全靠 allow 精确圈定）。
    project_domain(reg, ("",), allow=_ALLOW, strip_prefix=False)
