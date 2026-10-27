# D15 测试平台整合

> 域：测试平台收进版本容器 + 生成链/缺陷流对接任务层。
> 依赖：D4（任务）/ D8（版本）。

## 1. 现状坐标（已厘清两层）

- `testing_platform/` 完整：
  - `assets/`（需求/用例/场景/测试点）
  - `generation/`（生成链 13 态 `mc_test_gen_run`，25号文）
  - `engine/`（执行）
  - `defects/`（7 态，对齐禅道）
  - `taskflow/`（任务层 26号文 `mc_test_task_run`，五段 create/plan/confirm/execute/apply）
  - `knowledge/`（KB 摄取）
- **两层任务不冲突**：`mc_test_task_run`（测试域**环节层**）∥ 新建 `mc_work_task`（平台**任务层**）。已有连接点模式：`taskflow` 的 `refs.gen_run_id`。

## 2. 目标

测试平台收进版本容器；测试任务作为 WorkTask 的一种 type；生成链对接任务层。

## 3. 改动清单

1. **version_id 关联**：需求/用例/场景/缺陷挂 version_id（D8 承接）。
2. **测试任务 type**：`mc_work_task.type` 扩 `test_execution`，refs 指向 `mc_test_task_run`（两层连接点）。
3. **生成链对接**：需求分析 WorkTask → 触发 generation 链 → 产出用例草稿 → 人确认发布 → 测试执行 WorkTask。
4. **缺陷流闭环**：测试执行发现问题 → 建 defect + bugfix WorkTask（D4 assignee 派发）→ 修复 → 重测。
5. **页面收编**：测试平台页面收进 `/versions/:id` 的测试 tab（**只读投影，数据归属不动**）。

## 4. 风险

| # | 风险 | 级 | 对策 |
|---|---|---|---|
| R10 | version_id 补齐迁移面 | 中 | 只读投影，不改归属；迁移单独排期 |
| — | 两层任务语义混淆 | 低 | 已厘清（mc_test_task_run=环节层，mc_work_task=平台层），不冲突 |

## 5. 验收

- 需求 WorkTask → 生成链出用例草稿 → 发布 → 测试执行 WorkTask → 发现缺陷 → bugfix WorkTask → 修复 → 重测。
- 版本详情测试 tab 看到该切片全部测试资产（需求/用例/场景/缺陷）。

## 6. 分期与工作量

version_id 关联（2-3d）→ WorkTask.type 扩展 + 生成链对接（3-4d）→ 缺陷流闭环（2-3d）→ 页面收编（2-3d）≈ **9-13 人天**。