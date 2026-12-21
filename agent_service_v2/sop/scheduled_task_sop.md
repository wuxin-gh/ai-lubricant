# Scheduled Task SOP

## Purpose

定时/周期触发的运行**统一走 automation/workflow 的 cron 触发**。曾经的
内置调度器任务面（按 `capability_call` 调用的 `调度器.*` 动作）已随调度器退役——
不要再找它，也不要再让模型发起任何调度器动作（create/list/cancel/run_now 等）。

## How a recurring run is defined

1. 在网页端（或经 automation 域一级工具）建一条 `automation` 工作流：图节点是
   要跑的动作，`triggers` 里配 cron（标准 5 段：分 时 日 月 周）。
2. 工作流保存时调度器幂等重载该 def 的 job：到点触发一次运行，按图执行。
3. 历史/运行状态走 automation 域的运行历史方法，或网页端自动化页查看。

cron 触发的工作流运行与人工启动的运行同一条 `automation.run` 通路——区别只在
触发源是 cron 还是人。删掉/禁用工作流或移除 triggers 即停止周期运行。

## What the Agent should do

- 想让某个流程周期性跑：用 automation 域的一级工具建/改工作流并配 triggers，
  或提示用户去网页端自动化页配置。**不要**发起 `capability_call` 调度器。
- 想看「下次什么时候跑」「上一次跑得怎样」：查 automation 域的运行历史方法，
  或让用户看网页端。
- 想立刻跑一次：用 automation 域的运行/手动触发方法，或 workflow.run。

## No human is present

无人值守运行与过去同样的约束：

- `ask_user` 没人接：把证据与建议写进结果，不要停下来等决策。
- 需要确认的写工具（code_run 等）会被拒：报告阻塞，不要改命令绕闸门。
- 运行结束后上下文不保留：要持久化的输出写到文件或工作流指定的落点。

## Limitations

- cron 精确到秒、无抖动偏移。
- 节点/副本归属的 workflow 要挂到项目时，调用方必须对该项目有写权限
  （`workflow.create/update` fail closed：确认不了归属就拒绝挂项目）。
