# reasoning_effort 字段兼容处理 + 思考体系重构

## TL;DR

> **Quick Summary**: 构建双思考体系（thinking / reasoning）框架，根据模型 `owned_by` 和可配置的 `reasoning_owned_by` 列表决定参数映射策略，从根本上解决 `reasoning_effort` 被盲转发到不支持的上游渠道的问题。
>
> **Deliverables**:
> - 模型元数据新增 `is_thinking` 字段
> - 思考体系分类逻辑（thinking vs reasoning）
> - 全局思考默认值 + 开关
> - Admin UI 全局配置弹框（含 reasoning_owned_by 多选）
> - 单元测试 + 集成测试
>
> **Estimated Effort**: Medium
> **Parallel Execution**: YES - 3 waves
> **Critical Path**: Task 1 → Task 3 → Task 5 → Task 6 → Task 8 → F1-F4 → user okay

---

## Context

### Original Request
用户发现 OpenAI 协议中的 `reasoning_effort` 字段被直接转发到上游渠道，但很多模型不支持该字段，导致渠道处理异常。

### Interview Summary
**Key Discussions**:
- 双思考体系：thinking（thinking_enabled/mode/format）vs reasoning（reasoning_effort/research_mode）
- 体系归属通过模型元数据的 `owned_by` 匹配可配置的 `reasoning_owned_by` 列表决定
- 全局开关仅影响默认值填充，不影响客户端显式传参
- `is_thinking=False` 时强制禁用所有思考参数
- codex 客户端模拟时显式补齐所有体系参数
- 不改动 Qwen 现有逻辑（`map_reasoning_effort_to_qwen`）

**Research Findings**:
- `custom.py:OPENAI_PAYLOAD_KEYS` 包含 `"reasoning_effort"`（第137行）导致盲转发
- `main.py:_build_openai_kwargs()` 已通过 `map_reasoning_effort_to_qwen` 转换为 thinking 参数，但原始字段仍保留
- `model_metadata.py` 已有 `auto_thinking` 字段
- OpenRouter/models.dev 导入已有 reasoning 检测逻辑

### Metis Review
**Identified Gaps** (addressed):
- 确认体系分类必须在 Provider payload building 阶段执行（不是 main.py 阶段）
- 确认 is_thinking > global switch > owned_by match 的优先级
- 确认 non-OpenAI 协议（responses/anthropic）也需过滤 reasoning_effort
- 确认 reasoning_owned_by 更新后需要 Redis 缓存失效

---

## Work Objectives

### Core Objective
构建双思考体系框架，根据模型能力和配置智能决定 thinking/reasoning 参数映射，停止盲转发 `reasoning_effort` 到不支持的上游。

### Concrete Deliverables
- `model_metadata.py` / `model_metadata.json` — 新增 `is_thinking` 字段
- `model_metadata.py` — 导入时自动检测 reasoning 能力
- `main.py` — 全局思考默认值 + 开关逻辑
- `providers/custom.py` — 思考体系分类 + payload 构建时过滤
- `config.py` / `config_store.py` — reasoning_owned_by 配置存储
- `admin.py` / `static/admin.html` — 全局配置弹框 UI
- `tests/` — 单元测试 + 集成测试

### Definition of Done
- [ ] 模型元数据 `is_thinking` 字段新增并正确持久化
- [ ] OpenRouter/models.dev 导入时自动检测 reasoning 设置 is_thinking
- [ ] reasoning_owned_by 列表可配置（默认预填多个已知值）
- [ ] 思考体系分类在 Provider payload 构建时生效
- [ ] 全局开关控制默认值填充
- [ ] codex 客户端补齐所有体系参数
- [ ] 所有测试通过

### Must Have
- `reasoning_effort` 不再盲转发到不支持的上游
- 双思考体系正确分类（thinking vs reasoning）
- 模型元数据 `is_thinking` 字段
- 全局思考默认值 + 开关
- Admin UI 全局配置弹框
- 单元测试 + 集成测试

### Must NOT Have (Guardrails)
- 不改动 Qwen 现有 `map_reasoning_effort_to_qwen` 逻辑
- 不新增外部依赖
- 不改变客户端 API 接口
- 不引入新的 DB 表（复用现有配置存储机制）
- 全局开关不是硬开关，不影响客户端显式传参

---

## Verification Strategy (MANDATORY)

> **ZERO HUMAN INTERVENTION** - ALL verification is agent-executed.

### Test Decision
- **Infrastructure exists**: YES (pytest)
- **Automated tests**: YES (tests-after)
- **Framework**: pytest
- **Strategy**: Unit tests for parameter mapping + Integration tests for request flow

### QA Policy
Every task MUST include agent-executed QA scenarios. Evidence saved to `.omo/evidence/task-{N}-{scenario-slug}.{ext}`.

- **API/Backend**: Use Bash (curl) - Send requests, assert status + response fields
- **Library/Module**: Use Bash (pytest) - Run test suite, assert pass/fail

---

## Execution Strategy

### Parallel Execution Waves

```
Wave 1 (Foundation - can all start in parallel):
├── Task 1: 模型元数据 is_thinking 字段 + 导入检测 [quick]
├── Task 2: 全局配置存储 reasoning_owned_by + 思考默认值 [quick]
├── Task 3: 思考体系分类核心逻辑（thinking vs reasoning）[deep]
└── Task 4: 移除 OPENAI_PAYLOAD_KEYS 中的 reasoning_effort [quick]

Wave 2 (Core integration - depends on Wave 1):
├── Task 5: Provider payload 构建时应用体系分类 [unspecified-high]
├── Task 6: codex 客户端模拟补齐 [quick]
├── Task 7: 全局开关 + 默认值在请求处理中的应用 [unspecified-high]
└── Task 8: Admin UI 全局配置弹框 [visual-engineering]

Wave 3 (Testing + Finalization):
├── Task 9: 单元测试 [writing]
├── Task 10: 集成测试 [unspecified-high]
└── Task F1-F4: Final verification

Critical Path: Task 1 → Task 3 → Task 5 → Task 8 → F1-F4 → user okay
Parallel Speedup: ~60% faster than sequential
Max Concurrent: 4 (Wave 1)
```

### Dependency Matrix

- **1**: None - 3, 5, 6, 7
- **2**: None - 8
- **3**: 1 - 5, 7
- **4**: None - 5
- **5**: 1, 3, 4 - 9, 10
- **6**: 1 - 9, 10
- **7**: 1, 3 - 9, 10
- **8**: 2 - 10
- **9**: 5, 6, 7 - F1-F4
- **10**: 5, 6, 7, 8 - F1-F4

### Agent Dispatch Summary

- **Wave 1**: 4 tasks — T1→quick, T2→quick, T3→deep, T4→quick
- **Wave 2**: 4 tasks — T5→unspecified-high, T6→quick, T7→unspecified-high, T8→visual-engineering
- **Wave 3**: 2 tasks — T9→writing, T10→unspecified-high
- **FINAL**: 4 tasks — F1→oracle, F2→unspecified-high, F3→unspecified-high, F4→deep

---

## TODOs

- [x] 1. 模型元数据新增 is_thinking 字段 + 导入时自动检测 reasoning

  **What to do**:
  - 在 `model_metadata.py:FALLBACK_DEFAULT_MODEL_METADATA` 中新增 `is_thinking: True`
  - 在 `model_metadata.json` 中为所有模型条目补充 `is_thinking` 字段（默认 True）
  - 在 `model_metadata.py:normalize_openrouter_model()` 中，将 `auto_thinking` 检测逻辑同时写入 `is_thinking`：
    ```python
    "is_thinking": "reasoning" in supported or "include_reasoning" in supported,
    ```
  - 在 `model_metadata.py:normalize_modelsdev_model()` 中同样处理：
    ```python
    "is_thinking": bool(item.get("reasoning")),
    ```
  - 确保 `get_model_metadata()` 返回的元数据包含 `is_thinking` 字段

  **Must NOT do**:
  - 不要删除或修改现有的 `auto_thinking` 字段（向后兼容）
  - 不要修改 Qwen 相关逻辑

  **Recommended Agent Profile**:
  - **Category**: `quick`
    - Reason: 纯数据字段添加 + 导入逻辑扩展，范围明确
  - **Skills**: `[]`
  - **Skills Evaluated but Omitted**: N/A

  **Parallelization**:
  - **Can Run In Parallel**: YES
  - **Parallel Group**: Wave 1 (with Tasks 2, 3, 4)
  - **Blocks**: Tasks 3, 5, 6, 7
  - **Blocked By**: None (can start immediately)

  **References**:
  - `model_metadata.py:18-27` — FALLBACK_DEFAULT_MODEL_METADATA 定义位置
  - `model_metadata.py:259-286` — normalize_openrouter_model() 中 auto_thinking 检测模式
  - `model_metadata.py:325-345` — normalize_modelsdev_model() 中 reasoning 检测模式
  - `model_metadata.json` — 所有模型条目需要补充 is_thinking

  **Acceptance Criteria**:
  - [ ] `model_metadata.py` 中 `is_thinking` 默认值为 True
  - [ ] OpenRouter 导入的模型 `is_thinking` 正确反映 reasoning 能力
  - [ ] models.dev 导入的模型 `is_thinking` 正确反映 reasoning 能力
  - [ ] `get_model_metadata()` 返回中包含 `is_thinking`

  **QA Scenarios**:
  ```
  Scenario: 默认模型 is_thinking 为 True
    Tool: Bash (pytest)
    Preconditions: 测试环境已初始化
    Steps:
      1. 调用 get_default_metadata()
      2. 断言 is_thinking == True
    Expected Result: is_thinking 默认值为 True
    Evidence: .omo/evidence/task-1-default-thinking.txt

  Scenario: OpenRouter 导入时检测 reasoning
    Tool: Bash (pytest)
    Preconditions: 测试数据包含 reasoning 支持标记
    Steps:
      1. 用包含 "reasoning" 的 supported_parameters 调用 normalize_openrouter_model()
      2. 断言 is_thinking == True
      3. 用不包含 "reasoning" 的 supported_parameters 调用
      4. 断言 is_thinking == False
    Expected Result: is_thinking 正确反映 reasoning 能力
    Evidence: .omo/evidence/task-1-openrouter-reasoning.txt
  ```

  **Commit**: YES
  - Message: `feat(model-metadata): add is_thinking field with auto-detection on import`
  - Files: `model_metadata.py`, `model_metadata.json`

- [x] 2. 全局配置存储：reasoning_owned_by + 思考默认值

  **What to do**:
  - 在 `config.py` 中新增配置项：
    - `reasoning_owned_by`: list[str]，默认值 `["openai", "deepseek", "google"]`
    - `thinking_defaults`: dict，默认值：
      ```python
      {
          "thinking_mode": "Fast",
          "thinking_enabled": False,
          "auto_thinking": False,
          "thinking_format": "summary",
          "auto_search": False,
      }
      ```
    - `reasoning_defaults`: dict，默认值：
      ```python
      {
          "reasoning_effort": "xhigh",
          "research_mode": "normal",
      }
      ```
    - `thinking_global_enabled`: bool，默认 True
  - 在 `config_store.py` 中确保这些配置项可持久化到 Postgres
  - 提供 getter/setter 方法
  - 确保 `Config.get_tokenizer_rules()` 等现有方法不受影响

  **Must NOT do**:
  - 不要新建 DB 表，复用现有配置存储机制
  - 不要修改现有配置项的存储结构

  **Recommended Agent Profile**:
  - **Category**: `quick`
    - Reason: 纯配置项新增，范围明确
  - **Skills**: `[]`

  **Parallelization**:
  - **Can Run In Parallel**: YES
  - **Parallel Group**: Wave 1 (with Tasks 1, 3, 4)
  - **Blocks**: Task 8
  - **Blocked By**: None (can start immediately)

  **References**:
  - `config.py` — 现有配置项模式
  - `config_store.py` — 配置持久化模式
  - `main.py:1288-1291` — `get_tokenizer_rules()` 作为现有配置项的参考模式

  **Acceptance Criteria**:
  - [x] reasoning_owned_by 默认包含 openai, deepseek, google
  - [x] thinking_defaults 包含 thinking_mode/enabled/format/auto_search
  - [x] reasoning_defaults 包含 reasoning_effort/research_mode
  - [x] thinking_global_enabled 默认 True
  - [x] 所有配置项可通过 DB 持久化

  **QA Scenarios**:
  ```
  Scenario: 全局配置默认值正确
    Tool: Bash (pytest)
    Preconditions: 测试环境
    Steps:
      1. 调用 Config.get_reasoning_owned_by()
      2. 断言返回包含 "openai"
      3. 调用 Config.get_thinking_defaults()
      4. 断言 thinking_mode == "Fast"
      5. 调用 Config.get_reasoning_defaults()
      6. 断言 reasoning_effort == "xhigh"
    Expected Result: 所有默认值正确
    Evidence: .omo/evidence/task-2-defaults.txt
  ```

  **Commit**: YES - commit 210c4b27
  - Message: `feat(config): add reasoning_owned_by and thinking/reasoning defaults`
  - Files: `config.py`, `config_store.py`

- [x] 3. 思考体系分类核心逻辑

  **What to do**:
  - 在 `message_utils.py` 中新增分类函数 `classify_thinking_system(owned_by, reasoning_owned_by) -> str`
  - 在 `custom.py` 中新增 `apply_thinking_system_params()` 函数：
    - is_thinking=False: 强制禁用所有思考参数
    - thinking 体系: 使用 thinking_enabled/mode/format
    - reasoning 体系: 使用 reasoning_effort/research_mode
    - 全局开关控制是否填充默认值（仅当客户端未显式传参时）
  - 优先级: is_thinking > global switch > owned_by match

  **Must NOT do**:
  - 不要修改 Qwen 的 `map_reasoning_effort_to_qwen` 逻辑
  - 不要在 main.py 中过早执行体系分类

  **Recommended Agent Profile**:
  - **Category**: `deep`
  - **Skills**: `[]`

  **Parallelization**:
  - **Can Run In Parallel**: YES - Wave 1 (with T1, T2, T4)
  - **Blocks**: T5, T7
  - **Blocked By**: T1

  **References**: `message_utils.py:635-657`, `main.py:1602-1672`, `custom.py:133-141`

  **Acceptance Criteria**:
  - [ ] 分类函数正确识别 thinking/reasoning 体系
  - [ ] is_thinking=False 时强制禁用
  - [ ] reasoning 体系正确设置 reasoning_effort/research_mode
  - [ ] thinking 体系正确设置 thinking_enabled/mode/format

  **QA Scenarios**:
  ```text
  Scenario: 分类逻辑正确
    Tool: Bash (pytest)
    Steps:
      1. classify_thinking_system("openai", ["openai"]) => "reasoning"
      2. classify_thinking_system("qwen", ["openai"]) => "thinking"
      3. classify_thinking_system("deepseek", ["openai","deepseek"]) => "reasoning"
    Expected Result: 正确分类
    Evidence: .omo/evidence/task-3-classification.txt
  ```

  **Commit**: YES (group with T4)
  - Message: `feat(thinking): implement thinking system classification logic`
  - Files: `message_utils.py`, `custom.py`

- [x] 4. 移除 OPENAI_PAYLOAD_KEYS 中的 reasoning_effort

  **What to do**:
  - 从 `custom.py:OPENAI_PAYLOAD_KEYS` 中删除 "reasoning_effort"
  - 从 `main.py:_build_openai_kwargs()` 中删除第1653-1654行（不再传 reasoning_effort 到 kwargs）
  - 保留 `map_reasoning_effort_to_qwen()` 的调用（Qwen 兼容）

  **Must NOT do**:
  - 不要删除 `map_reasoning_effort_to_qwen()` 调用
  - 不要删除已有的 thinking_enabled/mode/auto_thinking 参数

  **Recommended Agent Profile**: `quick`, Skills: `[]`
  - Wave 1, parallel with T1/T2/T3, blocks T5

  **References**: `custom.py:133-141`, `main.py:1611-1654`

  **Acceptance Criteria**:
  - [ ] OPENAI_PAYLOAD_KEYS 不再包含 "reasoning_effort"
  - [ ] map_reasoning_effort_to_qwen 仍然被调用

  **QA**: `grep "reasoning_effort" custom.py` -> 不在 OPENAI_PAYLOAD_KEYS 中

  **Commit**: YES - commit e4c7f3db (grouped with T3)

- [x] 5. Provider payload 构建时应用体系分类

  **What to do**:
  - 在 `custom.py:_build_openai_payload()` 中集成思考体系分类
  - 在 `_build_anthropic_payload()` 和 `_build_responses_payload()` 中同样处理
  - 在 `base.py:apply_common_payload_params()` 中确保过滤 reasoning_effort（非 reasoning 体系时）
  - 多协议兼容：anthropic 无 reasoning_effort 字段，responses 通过 reasoning 对象传递

  **Must NOT do**:
  - 不要修改 QwenProvider 等内置 provider 的 payload 构建逻辑

  **Recommended Agent Profile**: `unspecified-high`, Skills: `[]`
  - Wave 2, parallel with T6/T7/T8, blocks T9/T10
  - Blocked By: T1, T3, T4

  **References**: `custom.py:1185-1202`, `custom.py:568-590`, `custom.py:1204-1219`

  **Acceptance Criteria**:
  - [x] reasoning 体系保留 reasoning_effort
  - [x] thinking 体系保留 thinking_enabled/mode
  - [x] Anthropic payload 不出现 reasoning_effort
  - [x] is_thinking=False 时所有协议均强制禁用

  **QA**:
  ```text
  Scenario: reasoning 体系 payload 正确
    Tool: Bash (pytest)
    Steps: 构建 OpenAI payload for openai owned_by => 断言含 reasoning_effort，不含 thinking_enabled
    Evidence: .omo/evidence/task-5-reasoning-payload.txt
  ```

  **Commit**: YES - commit 886cfa54 (grouped with T6)
  - Message: `feat(thinking): integrate classification into provider payload building`

- [x] 6. codex 客户端模拟补齐

  **What to do**:
  - 在 `custom.py` 中，当 `client_type == "codex-cli"` 时显式补齐当前体系的所有参数
  - 不依赖全局开关（codex 模拟不受开关限制）
  - 不覆盖客户端显式传入的参数

  **Recommended Agent Profile**: `quick`, Skills: `[]`
  - Wave 2, parallel with T5/T7/T8, blocks T9
  - Blocked By: T1, T3

  **References**: `custom.py:33-83`, `custom.py:99-131`

  **Acceptance Criteria**:
  - [x] codex-cli + reasoning 体系: payload 含 reasoning_effort
  - [x] codex-cli + thinking 体系: payload 含 thinking_enabled

  **QA**: codex 客户端补齐验证

  **Commit**: YES - commit 886cfa54 (grouped with T5)

- [x] 7. 全局开关 + 默认值在请求处理中的应用

  **What to do**:
  - 在 `main.py:_build_openai_kwargs()` 中集成全局开关逻辑
  - 开关 ON: 填充体系默认值（仅当客户端未显式传参时）
  - 开关 OFF: 不填充任何思考默认值
  - 不覆盖客户端显式传参

  **Recommended Agent Profile**: `unspecified-high`, Skills: `[]`
  - Wave 2, parallel with T5/T6/T8, blocks T9
  - Blocked By: T1, T3

  **References**: `main.py:69-70`, `main.py:1602-1672`

  **Acceptance Criteria**:
  - [x] 开关 ON 时默认值生效
  - [x] 开关 OFF 时无默认值
  - [x] 客户端显式参数优先

  **QA**:
  ```text
  Scenario: 开关 ON/OFF 行为正确
    Tool: Bash (pytest)
    Steps: 开关 OFF => 断言无默认值; 开关 ON => 断言有默认值
    Evidence: .omo/evidence/task-7-switch-behavior.txt
  ```

  **Commit**: YES - commit 37439acc (group with T5/T6)

- [x] 8. Admin UI 全局配置弹框

  **What to do**:
  - "Tokenizer 规则" 按钮改名为 "全局配置"
  - 弹框包含:
    1. Tokenizer 规则（现有不变）
    2. reasoning_owned_by 多选框（动态获取所有 owned_by 去重列表）
    3. 思考体系全局开关
    4. 默认值展示区（只读）
  - 新增 `admin.py` API: `GET/PUT /admin/config/thinking-global` + `GET /admin/config/owned-by-list`

  **Must NOT do**:
  - 默认值区域只读，不允许在 UI 中修改

  **Recommended Agent Profile**: `visual-engineering`, Skills: `[]`
  - Wave 2, parallel with T5/T6/T7, blocks T10
  - Blocked By: T2

  **References**: `static/admin.html`, `admin.py`

  **Acceptance Criteria**:
  - [x] 弹框包含 reasoning_owned_by 多选框
  - [x] 弹框包含 thinking 全局开关
  - [x] 配置可保存到 DB

  **QA**: Playwright 操作弹框并验证

  **Commit**: YES - commit 31f57c0e
  - Message: `feat(admin): add global config dialog for thinking system`

- [ ] 9. 单元测试

  **What to do**:
  - 新建 `tests/test_thinking_system.py`
  - 覆盖: 分类正确性、参数映射正确性、is_thinking=False、全局开关 OFF、回归测试

  **Recommended Agent Profile**: `writing`, Skills: `[]`
  - Wave 3, sequential after T5/T6/T7
  - Blocked By: T5, T6, T7

  **QA**: `pytest tests/test_thinking_system.py -v`

  **Commit**: YES (group with T10)
  - Message: `test(thinking): add unit and integration tests`

- [ ] 10. 集成测试

  **What to do**:
  - 补充集成测试：完整请求链路验证、codex 补齐、is_thinking=False 强制禁用

  **Recommended Agent Profile**: `unspecified-high`, Skills: `[]`
  - Wave 3, parallel with T9, blocks F1-F4
  - Blocked By: T5, T6, T7, T8

  **QA**: `pytest tests/test_thinking_system.py -v --include-integration`

  **Commit**: YES (group with T9)

---

## Final Verification Wave (MANDATORY — after ALL implementation tasks)

- [ ] F1. **Plan Compliance Audit** — `oracle`
  Read the plan end-to-end. For each "Must Have": verify implementation exists. For each "Must NOT Have": search codebase for forbidden patterns. Check evidence files exist in .omo/evidence/.
  Output: `Must Have [N/N] | Must NOT Have [N/N] | Tasks [N/N] | VERDICT: APPROVE/REJECT`

- [ ] F2. **Code Quality Review** — `unspecified-high`
  Run `pytest` + linter. Review all changed files for: `as any`/`@ts-ignore`, empty catches, console.log in prod, commented-out code, unused imports.
  Output: `Build [PASS/FAIL] | Lint [PASS/FAIL] | Tests [N pass/N fail] | Files [N clean/N issues] | VERDICT`

- [ ] F3. **Real Manual QA** — `unspecified-high`
  Start from clean state. Execute EVERY QA scenario from EVERY task — follow exact steps, capture evidence. Test cross-task integration. Test edge cases.
  Output: `Scenarios [N/N pass] | Integration [N/N] | Edge Cases [N tested] | VERDICT`

- [ ] F4. **Scope Fidelity Check** — `deep`
  For each task: read "What to do", read actual diff. Verify 1:1 — everything in spec was built, nothing beyond spec was built. Check "Must NOT do" compliance.
  Output: `Tasks [N/N compliant] | Contamination [CLEAN/N issues] | Unaccounted [CLEAN/N files] | VERDICT`

---

## Commit Strategy

- **1**: `feat(model-metadata): add is_thinking field with auto-detection on import` - model_metadata.py, model_metadata.json
- **2**: `feat(config): add reasoning_owned_by and thinking/reasoning defaults` - config.py, config_store.py
- **3-4**: `feat(thinking): implement thinking system classification logic` - main.py, custom.py, message_utils.py
- **5-7**: `feat(thinking): integrate classification into provider payload building` - custom.py, main.py, providers/base.py
- **8**: `feat(admin): add global config dialog for thinking system` - admin.py, static/admin.html
- **9-10**: `test(thinking): add unit and integration tests` - tests/

---

## Success Criteria

### Verification Commands
```bash
pytest tests/ -v  # Expected: All tests pass
```

### Final Checklist
- [ ] All "Must Have" present
- [ ] All "Must NOT Have" absent
- [ ] All tests pass
