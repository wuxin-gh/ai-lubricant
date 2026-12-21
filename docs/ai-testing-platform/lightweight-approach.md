# 不平台化：全本地方案（local-first 测试）

> 2026-11-23 定稿（用户口径：不再平台化，测试全流程的东西都存本机）。
> 本文回答：社区在"单机、无服务、本地存储"这个约束下怎么做完整测试流程。

## 一、社区模式一句话

**服务端平台 ≡ 一个 git 仓库 + 一组现成 CLI + 一个 agent。**
数据库、API 服务、调度器、任务队列、状态机、确认门——社区在单机场景下**全不要**。
"平台"退化成仓库里的约定目录 + `Makefile`/`Taskfile` + `CLAUDE.md`。

## 二、每样东西本地存哪、用什么（社区惯例）

| 东西 | 本地存法 | 工具 |
|---|---|---|
| 需求/测试点/用例 | `specs/*.md`，git 版本化 | git + PR review |
| 测试脚本 | `tests/` 下 `.py` / `.yaml` | pytest、Playwright、Maestro |
| 运行历史 | JUnit XML 落盘；要趋势再加**单文件 SQLite** | `pytest --junitxml`、`sqlite-utils insert`、DuckDB |
| 报告 | 静态 HTML 目录，不在线托管 | `allure serve`、`pytest-html`、`npx playwright show-report` |
| 截图/录像/trace | `test-results/`、`allure-results/`，gitignore | Playwright trace、Maestro 截图 |
| 测试数据/fixture | `fixtures/` + `.env` + direnv | pytest fixtures |
| 依赖/环境 | 项目内 `.venv`（uv 管理） | `uv sync`，锁文件入库 |
| 调度 | **操作系统定时器**，不写调度服务 | Windows 任务计划 / launchd / cron；开发期用 `watchexec`/`pytest-watch` |
| 门禁 | git hook / PR review | `pre-commit` 跑冒烟 |
| 缺陷 | issue tracker；纯单机可用 `bugs/*.md` | 现有 ProjectIssue 或本地 md |
| SOP/知识 | `CLAUDE.md` + skills，**不预建知识库** | agent 现场 grep 仓库 |
| 运行的“服务” | 只剩一个：设备桥（设备不在本机时才需要） | 本地 MCP/HTTP |

关键认知：**git 就是状态库，文件在=已确认，文件不在=没确认，历史=git log**；
**agent 就是编排器**，跑命令、读输出、修失败，替代状态机、门、暂存表、回炉链。

## 三、典型本地仓库结构

```
qa/（一个项目一个仓库，或一个仓库多 project 目录）
├── specs/
│   ├── REQ-101-login.md          # 测试点+用例，人 review 后即“确认”
│   └── REQ-102-payment.md
├── tests/
│   ├── unit/                     # pytest
│   ├── api/                      # pytest + httpx
│   └── e2e/
│       ├── web/                  # Playwright
│       └── mobile/               # Maestro *.yaml
├── fixtures/
├── .env                          # 不入库
├── Taskfile.yml                  # task smoke / task e2e / task report
├── CLAUDE.md                     # 测试 SOP：怎么读需求、怎么写脚本、怎么修失败
├── test-results/                 # gitignore
└── reports/                      # gitignore：junit.xml、allure-results/
```

## 四、单机上的等价比方

| 平台里的组件 | 本地等价物 |
|---|---|
| FastAPI + PG（58 表） | git 仓库 + 可选单文件 SQLite |
| gen_run 12 态状态机 | 会话（agent 一轮） |
| proposal 暂存表 | 草稿文件 / 未提交的 diff |
| 5 道确认门 + 校验器 | 1 次 PR review + `pytest --collect-only` |
| 波次/隔离区/准入/Retry Budget | `pytest -m smoke` / `-m slow`、`-x`、pytest-rerunfailures |
| 后台调度/节点派发 | 系统定时器 + 本机直跑 |
| report 快照表 | junitxml + `allure serve` |
| 7 角色工作流定义 | 一个 skill 的 7 个小节 |
| Graphify 知识摄取 | agent 生成时现场读代码 |

## 五、落到本项目：留什么、砍什么

**留（≈3k 行）：**
- `pytest_runner/`（1.6k）：本身就很薄——标准库 + pytest + 设备 HTTP 传输，
  只对 `engine.executor` 有 3 个状态常量的依赖，内联后即可当**独立 pip 包**本地安装。
- 设备桥（`device_control` 的 HTTP 面 / 节点上那部分）：**唯一保留的“服务”**，
  因为真机可能不插在这台电脑上；插在本机时可直接 `--in-process` 走本地。
- `defects` 思路：单机退化成本地 md 或一条 issue API 调用。

**砍（≈53k 行 + 57 张表）：**
- `surface/`（11.8k）→ 只剩 device + run 两三个方法；直接让 agent 跑 pytest CLI 更快。
- `generation/`（12.4k）→ 一个 skill 提示词。
- `engine/`（4.0k）→ 场景全部写成 pytest 后退役；先保留 3 个状态常量。
- `taskflow/`（1.7k）、`workflow/`（1.0k）、`quality/`（1.7k）、`knowledge/`（2.8k）、
  `strategy/`+`waves.py`（1.4k）、`reports/`+`design/`（2.1k）、其余表 → 全删。
- PG 的 58 张 `mc_test_*` 表 → 0；需要趋势时才建一张本地 `runs.sqlite(run_id, suite, status, started_at, duration, junit_path)`。

**终态：** 本机 `qa/` 仓库 + `pytest_runner` 包 + 设备桥 + `Taskfile` + `CLAUDE.md`（skill）。
agent 一轮会话完成 “读需求 → specs md → 脚本 → 真机跑通 → 修到绿 → 提交”。

## 六、单机约束的注意点

- **一机一锁**：单机天然只能跑一个 suite，用文件锁（`msvcrt/fcntl`）防定时任务与手动跑撞车。
- **并发**：pytest-xdist 只在 API/单测上开；真机必须串行（设备端已有锁）。
- **备份**：specs/tests 靠 git 远程；test-results（截图/录像）体积大且可重跑，按天轮转本地删除，不入库。
- **环境漂移**：锁 `uv.lock`/`requirements.txt`；真机依赖（adb/simctl/驱动）写进 `CLAUDE.md` 的“前置检查”。
- **可移植**：所有路径相对仓库根，唯一绝对依赖是设备桥地址（`.env` 里一行）。

## 七、迁移顺序（不推倒重来）

1. 建 `qa/` 骨架 + `Taskfile`（跑测试、出报告三条命令）。
2. `pytest_runner` 内联 `engine` 的 3 个常量、抽独立包，本机 `pip install -e`。
3. 设备桥保留现状，`.env` 指向它。
4. 写一个 Claude Code skill（提点标准 + 脚本纪律 R1-R7 + 修失败流程）——一天工作量。
5. 存量需求导出为 `specs/*.md` 后，平台服务侧代码冻结只读，逐域删除。
