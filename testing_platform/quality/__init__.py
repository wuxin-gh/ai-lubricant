"""AI 测试平台 · 质量校验器（07 validators-and-gates）。

「AI 不裁判，框架裁判」：校验器是确定性代码，对入库的每个资产跑规则，
不过不过库（07 §1）。

对外导出：

- `ValidationIssue` / `ValidationResult` —— 结构化错误（07 §1 的 JSON 形态）
- `validate(scenario, tools, assertions, methods=None)` —— 纯函数校验入口（07 §2/§4）
- `ValidationRegistries` / `RegistryView` —— 注册表查询适配（07 §6 registry.py）
- `STEP_TYPES` / `EPHEMERAL_SCOPES` / `KNOWN_SCOPES` —— 规则用到的枚举真相

校验门（07 §5）落在「场景/步骤/方法入库」处：AI 生成后、编辑器保存后、导入后、
存量回扫都跑同一套 `validate()`。
"""

from .errors import (
    SEVERITY_ERROR,
    SEVERITY_WARN,
    ValidationIssue,
    ValidationResult,
)
from .registry import RegistryView, ValidationRegistries
from .validators import (
    CUSTOM_TOOL_PREFIX,
    EPHEMERAL_SCOPES,
    KNOWN_SCOPES,
    STEP_TYPES,
    validate,
)

__all__ = [
    "SEVERITY_ERROR",
    "SEVERITY_WARN",
    "ValidationIssue",
    "ValidationResult",
    "RegistryView",
    "ValidationRegistries",
    "STEP_TYPES",
    "EPHEMERAL_SCOPES",
    "KNOWN_SCOPES",
    "CUSTOM_TOOL_PREFIX",
    "validate",
]
