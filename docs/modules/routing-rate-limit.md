# 路由、限流和账号池

对应文件：`rate_limiter.py`

## 职责

该模块包含：

- API Key 速率限制。
- Redis RPM/TPM 追踪。
- 单账号运行态 `AccountClient`。
- 单渠道账号池 `ProviderPool`。
- 全局模型池 `ModelClientPool`。
- 定时刷新、会话清理、账号检查和日志清理。

## API Key 限流

`RateLimiter` 支持：

- 每分钟请求数。
- 每日请求数。
- Redis 可用时跨实例共享。
- Redis 不可用时进程内降级。

## AccountClient

每个账号维护：

- rpm/tpm/concurrency。
- in-flight 计数。
- priority 和 weight。
- cooldown。
- auth 状态。
- balance 状态。
- provider quota 状态。

## ProviderPool

每个渠道一个 ProviderPool：

- 持有多个 AccountClient。
- 初始化所有账号。
- 检查账号状态和余额。
- 执行会话清理。
- 标记账号 429 冷却。

## ModelClientPool

全局负责：

- 注册 Provider。
- 刷新模型列表。
- 维护 model -> providers 映射。
- 处理 model_routes 和 model_groups。
- 按权重、优先级、配额、余量、channel score 选账号。
- 记录 token 和 channel score。

## 防粘性与错误降权的恢复

智能策略（intelligent / fast_intelligent）用乘性因子做防粘性和错误抑制，两者都带回落路径，避免健康渠道被永久压死：

- 连续成功让权：账号连续成功超过 CONSECUTIVE_SUCCESS_GRACE（6）后，每多 1 次成功评分 ×CONSECUTIVE_SUCCESS_DECAY（0.9），最低到 CONSECUTIVE_SUCCESS_FLOOR（0.6）。失败清零。FailureWindow 记录 _last_success_ts，每空闲 SUCCESS_IDLE_DECAY_SECONDS（60s）streak 减 1（读写时惰性结算）——被让权后不再被选中，时间自然流逝即可恢复。
- 连续失败降权：error_score 乘以 CONSECUTIVE_DECAY_INTELLIGENT / CONSECUTIVE_DECAY_FAST（0.9 / 0.85），一次成功即清零。
- 渠道级错误率：_channel_error_rate 按 CHANNEL_ERROR_DECAY_HALF_LIFE_SECONDS（300s）做空闲指数衰减，渠道不再被选中时错误率不会永久背锅。
- 日级可靠性：Redis 当日成功/失败计数，RELIABILITY_FLOOR（0.4）封底，样本不足给中性 1.0。
- 全平台避险 / 流量错误抑制：GLOBAL_STRESS_FLOOR（0.2）、VOLUME_ERROR_FLOOR（0.4）封底，保证低成功率渠道仍有最低评分，配合选择阶段的 5% 权重下限与 fast 策略 20% 均匀探索，不会完全饿死。

以上数值集中在 rate_limiter.py 的 ModelClientPool 类常量区，调整时改常量即可。


