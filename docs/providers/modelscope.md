# ModelScope 渠道

对应文件：`providers/modelscope.py`、`providers/quota.py`

## 定位

ModelScope 渠道继承 `CustomProvider`，在 OpenAI/兼容 API 转发基础上增加每日请求次数和模型级请求次数配额追踪。

## 配置

继承 Custom 渠道配置，同时关注：

- `tpm_limit`：当前代码作为 `daily_limit` 传入 `CountQuota`，实际语义更接近每日请求次数。
- `rate_limit`
- `model_aliases`
- `model_whitelist`

## 配额逻辑

`CountQuota` 维护：

- `daily_limit`
- `daily_remaining`
- `per_model_limit`
- `model_remaining`
- `quota_source`
- `quota_updated_at`
- `redis_available`

Redis key 按日期拆分：

- `quota:{provider}:{username}:daily:{date}`
- `quota:{provider}:{username}:model:{model_id}:{date}`
- `quota:{provider}:{username}:models:{date}`

来源：

- 本地记录：请求前后递减。
- 上游响应头：`x-ratelimit-*` 或 `modelscope-ratelimit-*`。
- Redis 不可用时使用内存兜底。

## 聊天链路

聊天请求仍由 `CustomProvider` 完成。CustomProvider 在流式和非流式响应头到达后，如果 `PROVIDER_NAME == 'modelscope'`，会调用 `ModelClientPool.update_account_quota_from_headers()` 同步配额。

