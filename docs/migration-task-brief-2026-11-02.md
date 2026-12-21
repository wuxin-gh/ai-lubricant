# 迁移任务书（2026-11-02 定版，所有 agent 必读）

## 背景与目标

「token 自动失效」事故根因 = refresh_token 单次有效但刷新入口多路并发无去重。
用户已定版整套重构，分四步。本任务书约束**每一步的实现细节**，agent 不得自行发挥语义。

## 已完成（不要重做）

- `providers/singleflight.py` — run_singleflight(group, ident, work)：同 key 并发只跑一次，
  其余等 Future 共享同一份结果/异常。有单测 `tests/test_singleflight.py`（6 个）。
- `providers/code_loader.py` — `_build_namespace` 注入 `run_singleflight`。
- `specs/channels/officeace_code_channel.py` + `specs/channels/codearts_code_channel.py`
  — 已重写为单飞模式（模板见下），测试全绿（154）。
- `tests/test_codearts_spec.py`、`specs/channels/tests/test_officeace_code_channel_spec.py`
  — 夹具改用 singleflight._INFLIGHT.clear()。

## 单飞模板（spec 侧标准形态，迁移 agent 照抄）

```python
from providers.singleflight import run_singleflight  # spec 文件顶部显式 import

def _refresh_once(p, <凭据参数>):
    """构造一次真实刷新的协程工厂（给 run_singleflight 当 work）。"""
    async def work() -> dict:
        # 取值一律**实例优先**（getattr(p, ...) / _cred(None, p, ...)），
        # 调用方传入的账号快照只兜底——admin 路径快照是动作前旧值。
        fields = await <真刷新调用>(...)
        # 上游轮换的新 refresh_token 没回传就沿用刚用掉的
        fields.setdefault("refresh_token", live_rt)
        return fields
    return work

async def _refresh_and_persist(p, *, persist: bool, <凭据参数>) -> dict:
    group = str(getattr(p, "PROVIDER_NAME", "") or "<fallback>")
    ident = str(getattr(p, "username", "") or "")
    fields = await run_singleflight(group, f"{ident}:refresh",
                                    _refresh_once(p, <凭据参数>))
    if fields:
        <apply_fields(p, fields)>          # 共享结果写回本实例
        if persist and not await p.persist_account_fields(fields):
            logger.error("...落库失败（单次有效，丢弃即失联）...")
    return fields
```

要点（不许偏离）：
1. 「要不要刷新」的判断留在**入口预检**（_ensure_token 的临期检查 / 动作路径显式续期），
   不塞进 work；work 只做真刷新。
2. persist 由**每个 persist=True 的调用方各自落库**（窄写幂等）——leader 可能是
   persist=False 的动作路径，等待方不落就丢轮换结果。
3. force 参数从刷新实现里**删除**（入口预检已决定要不要发起）；对外钩子签名
   （_ensure_token(p, force=...)）保留 force，只当「强制发起」用。
4. 竞态测试必须有真挂起点（await asyncio.sleep(0) × 2 或 Event），变异验证
   （临时拆 run_singleflight 去重 → 测试必须红）。
5. 测试夹具清 `providers.singleflight._INFLIGHT`（不再有 spec 内 _LAST_REFRESH）。

## 账号过滤矩阵（定版，spec/调度侧共用）

- **已停用（switch off）** → 什么都不跑。
- **凭证失效 / 未认证** → 只跑「刷新 token」。
- 其余（正常 / 时间冻结 / 额度耗尽）→ 所有任务照跑（额度耗尽只挡聊天选号，不挡后台任务；
  签到是额度耗尽号唯一的解冻通道，必须跑）。

## 任务注册表（tab 数据源）

每渠道任务 = 内置（refresh_token / 签到 / 同步额度）+ spec 声明（SCHEDULED_TASKS 自定义任务、
clear_conversations 清理会话）+ 框架（健康检查 / 定时检测 scheduled_test）。
**全局循环（模型目录刷新 / 响应日志清理）不进 tab。**
每行字段：任务 id、说明（spec 声明双语 {"zh","en"}）、方法名、默认频率、上次执行时间（内存态）。
用户**只能改时间**（frequency_unit/frequency_value/daily_time），覆盖值存渠道配置 JSONB 的
`task_schedules` 键；spec 声明的 default 兜底。无 accounts 白名单（按账号状态自动过滤）。
动作 id 不统一（credit_checkin/sync_balance/streak/refresh_headers/claim_trial...），
注册表必须容忍任意 id。

## refresh_auth 拆分（26 个复合 spec）

拆成三个独立方法/任务：刷新 token（唯一有权碰 refresh_token）、签到、同步额度。
各自的调度独立；admin「刷新账号信息」按钮改调纯 token 刷新（不再复合签到）。
纯 token 的 6 个（atomcode/deveco/device_auth/ima2api/joycode/kuku2api）不用拆，
只接单飞。no-op 空壳 4 个（coze/kimiwork/opencode/zenmux）保持 no-op。

## 清理会话

框架旧循环（rate_limiter clean_message / ModelClientPool.clean_message / 渠道配置
clear_conversation 键 / 前端「会话清理」区块）整体退役。5 个有实现的 spec
（eaichat 真删上游 / catpaw 清内存表 / duanyan/duckai/inkstone 显式 no-op）
把清理逻辑搬进 spec 的任务注册表条目（SCHEDULED_TASKS 声明），其余 40 个不动。

## 配置变量

spec 在 account_schema() 加 `channel_config` 键声明渠道级变量
（{key,label,type:bool|select|string|int,options?,default?,help?}）；
运行时读 `p._channel_get(key)`（管道已存在，无需后端改动）。
本批只改 2 个写死常量的 spec：codebuddy（DEPLOY_REGION→变量）、deveco（AUTH_SITE→变量）。
accio/autoclaw/minimax/monkeycode 已是账号字段驱动，**不动**。

## spec 文件纪律

- specs/ 不在 git；改 spec 只用 Edit 不用 Write（自持文件，覆盖即丢协议笔记）。
- spec 一个文件一个公开类；钩子签名不变；中文注释风格与现有文件一致。
- 契约测试（19 个锁 SUPPORTS_TOKEN_AUTO_REFRESH/SCHEDULED_REFRESH 的）同步更新。
- 每改完一个 spec：py_compile + 跑对应测试套件（specs/channels/tests/ 或 tests/）。
