# MoBook 模型接口原始返回（三接口对照）

- 抓取时间：2026-12-01T12:20:08.812Z
- 账号 uid：96377
- 本文只记录模型条目，不含任何凭据/令牌。

| 接口 | 方式 | 条数 | 带倍率 | 带窗口/模态 |
|---|---|---|---|---|
| ① /v1/models（model-gateway） | GET | 62 | 否 | 否 |
| ② /modelgw/v1/model-show | GET | 23 | **是** | 否 |
| ③ /organization/getApiKeyConfigDetail | POST | 62 | 否 | **是** |

## 接口①  model-gateway.shuwenda.com/v1/models  → 62 个 id

每个条目只有 id / object / owned_by，没有倍率和窗口。

| # | id |
|---|---|
| 1 | MiniMax-M2.5 |
| 2 | MiniMax-M2.5-unsafe |
| 3 | MiniMax-M2.7 |
| 4 | booksgpt |
| 5 | deepseek-flash |
| 6 | deepseek-flash-l3 |
| 7 | deepseek-flash-l3-layout-analyze |
| 8 | deepseek-v4-flash |
| 9 | deepseek-v4-flash-l3 |
| 10 | deepseek-v4-flash-l3-layout-analyze |
| 11 | deepseek-v4-pro |
| 12 | deepseek-v4-pro-l3 |
| 13 | doubao-1-5-pro-32k-250115 |
| 14 | doubao-seed-2-0-lite-260215 |
| 15 | doubao-seed-2-0-lite-260428 |
| 16 | doubao-seed-2-0-mini-260215 |
| 17 | doubao-seed-2-0-pro-260215 |
| 18 | doubao-seed-2-1-pro-260628 |
| 19 | doubao-seed-2-1-pro-260915 |
| 20 | doubao-seed-2-1-turbo-260628 |
| 21 | eco |
| 22 | glm-4.7 |
| 23 | glm-5 |
| 24 | glm-5-unsafe |
| 25 | glm-5.2 |
| 26 | glm-5.3 |
| 27 | glm-5.3-flash |
| 28 | hy3 |
| 29 | hy4 |
| 30 | hy4-flash |
| 31 | hy4-preview |
| 32 | kimi-k2.6 |
| 33 | kimi-k2.6-unsafe |
| 34 | kimi-k2.7-code |
| 35 | kimi-k2.8-preview |
| 36 | kimi-k3 |
| 37 | kimi-k3.1-pro |
| 38 | kimi-k3.1-pro-highspeed |
| 39 | minimax-m3 |
| 40 | qw4-tp01 |
| 41 | qwen3-coder-next |
| 42 | qwen3-max |
| 43 | qwen3-max-unsafe |
| 44 | qwen3-vl-flash |
| 45 | qwen3-vl-plus |
| 46 | qwen3.5-397b-a17b |
| 47 | qwen3.5-flash |
| 48 | qwen3.6-flash |
| 49 | qwen3.6-plus |
| 50 | qwen3.6-plus-unsafe |
| 51 | qwen3.7-max |
| 52 | qwen3.7-max-unsafe |
| 53 | qwen3.7-plus |
| 54 | qwen3.7-plus-unsafe |
| 55 | qwen3.7-plus2 |
| 56 | qwen3.8-flash |
| 57 | qwen3.8-max |
| 58 | qwen3.8-max-unsafe |
| 59 | qwen4-max |
| 60 | qwen4-max-unsafe |
| 61 | test-YfRELA6at6tUKCoo0U0qBtWQZt |
| 62 | ultra |

## 接口②  api-gateway.shuwenda.com/modelgw/v1/model-show  → 23 条

这是「平台在售」清单，带显示名与倍率。

| # | modelCode | 显示名 name | 倍率 multiplier | sortNo | isDefault |
|---|---|---|---|---|---|
| 1 | eco | 快速 | 0.11 | 1 |  |
| 2 | booksgpt | 均衡 | 0.32 | 2 | 是 |
| 3 | ultra | 极致 | 0.56 | 3 |  |
| 4 | deepseek-v4-flash | DeepSeek-Flash | 0.03 | 4 |  |
| 5 | doubao-seed-2-1-pro-260628 | Doubao-Seed-2.1-Pro | 0.36 | 5 |  |
| 6 | doubao-seed-2-1-turbo-260628 | Doubao-Seed-2.1-Turbo | 0.18 | 6 |  |
| 7 | doubao-seed-2-0-pro-260215 | Doubao-Seed-2.0-Pro | 0.29 | 7 |  |
| 8 | qwen4-max | Qwen4-Max | 0.46 | 8 |  |
| 9 | qwen3.8-max | Qwen3.8-Max | 0.56 | 10 |  |
| 10 | qwen3.8-flash | Qwen3.8-Flash | 0.04 | 14 |  |
| 11 | qwen3.7-plus | Qwen3.7-Plus | 0.06 | 15 |  |
| 12 | kimi-k3.1-pro-highspeed | Kimi-K3.1-Pro-HighSpeed | 1.56 | 16 |  |
| 13 | kimi-k3.1-pro | Kimi-K3.1-Pro | 0.78 | 17 |  |
| 14 | kimi-k3 | Kimi-K3 | 1.18 | 19 |  |
| 15 | kimi-k2.8-preview | Kimi-K2.8-Preview | 0.36 | 20 |  |
| 16 | kimi-k2.7-code | Kimi-K2.7-Code | 0.36 | 21 |  |
| 17 | hy4 | Tencent-Hy4 | 0.28 | 23 |  |
| 18 | hy4-flash | Tencent-Hy4-Flash | 0.03 | 24 |  |
| 19 | glm-5.3 | GLM-5.3 | 0.41 | 29 |  |
| 20 | glm-5.3-flash | GLM-5.3-Flash | 0.04 | 30 |  |
| 21 | glm-5.2 | GLM-5.2 | 0.41 | 31 |  |
| 22 | deepseek-v4-pro | DeepSeek-V4-Pro | 0.42 | 32 |  |
| 23 | minimax-m3 | MiniMax-M3 | 0.11 | 33 |  |

## 接口③  api-gateway.shuwenda.com/organization/getApiKeyConfigDetail  → 62 条

账号级模型能力表：没有倍率（cost 字段恒为 0），但有窗口/输出/模态/推理。

| # | id | contextWindow | maxTokens | input | reasoning |
|---|---|---|---|---|---|
| 1 | booksgpt | 262144 | 131072 | text+image | 是 |
| 2 | deepseek-flash | 262144 | 131072 | text+image | 是 |
| 3 | deepseek-flash-l3 | 1048576 | 262144 | text+image | 是 |
| 4 | deepseek-flash-l3-layout-analyze | 1048576 | 262144 | text+image | 是 |
| 5 | deepseek-v4-flash | 262144 | 131072 | text+image | 是 |
| 6 | deepseek-v4-flash-l3 | 262144 | 131072 | text | 是 |
| 7 | deepseek-v4-flash-l3-layout-analyze | 262144 | 131072 | text | 是 |
| 8 | deepseek-v4-pro | 262144 | 131072 | text | 是 |
| 9 | deepseek-v4-pro-l3 | 262144 | 131072 | text | 是 |
| 10 | doubao-1-5-pro-32k-250115 | 262144 | 131072 | text | 是 |
| 11 | doubao-seed-2-0-lite-260215 | 262144 | 131072 | text+image | 是 |
| 12 | doubao-seed-2-0-lite-260428 | 262144 | 131072 | text+image | 是 |
| 13 | doubao-seed-2-0-mini-260215 | 262144 | 131072 | text+image | 是 |
| 14 | doubao-seed-2-0-pro-260215 | 262144 | 131072 | text+image | 是 |
| 15 | doubao-seed-2-1-pro-260628 | 262144 | 131072 | text+image | 是 |
| 16 | doubao-seed-2-1-pro-260915 | 1048576 | 262144 | text+image | 是 |
| 17 | doubao-seed-2-1-turbo-260628 | 262144 | 262144 | text+image | 是 |
| 18 | eco | 262144 | 131072 | text+image | 是 |
| 19 | glm-4.7 | 262144 | 131072 | text | 是 |
| 20 | glm-5 | 262144 | 131072 | text | 是 |
| 21 | glm-5-unsafe | 262144 | 131072 | text | 是 |
| 22 | glm-5.2 | 262144 | 131072 | text | 是 |
| 23 | glm-5.3 | 262144 | 131072 | text | 是 |
| 24 | glm-5.3-flash | 262144 | 131072 | text+image | 是 |
| 25 | hy3 | 262144 | 131072 | text | 是 |
| 26 | hy4 | 262144 | 65536 | text+image | 是 |
| 27 | hy4-flash | 262144 | 65536 | text+image | 是 |
| 28 | hy4-preview | 262144 | 65536 | text | 是 |
| 29 | kimi-k2.6 | 262144 | 131072 | text+image | 是 |
| 30 | kimi-k2.6-unsafe | 262144 | 131072 | text+image | 是 |
| 31 | kimi-k2.7-code | 262144 | 131072 | text+image | 是 |
| 32 | kimi-k2.8-preview | 262144 | 131072 | text+image | 是 |
| 33 | kimi-k3 | 262144 | 131072 | text+image | 是 |
| 34 | kimi-k3.1-pro | 262144 | 131072 | text+image | 是 |
| 35 | kimi-k3.1-pro-highspeed | 262144 | 131072 | text+image | 是 |
| 36 | MiniMax-M2.5 | 262144 | 131072 | text | 是 |
| 37 | MiniMax-M2.5-unsafe | 262144 | 131072 | text | 是 |
| 38 | MiniMax-M2.7 | 262144 | 131072 | text | 是 |
| 39 | minimax-m3 | 262144 | 131072 | text+image | 是 |
| 40 | qw4-tp01 | 262144 | 131072 | text+image | 是 |
| 41 | qwen3-coder-next | 262144 | 131072 | text | 是 |
| 42 | qwen3-max | 262144 | 131072 | text | 是 |
| 43 | qwen3-max-unsafe | 262144 | 131072 | text | 是 |
| 44 | qwen3-vl-flash | 262144 | 131072 | text+image | 是 |
| 45 | qwen3-vl-plus | 262144 | 131072 | text+image | 是 |
| 46 | qwen3.5-397b-a17b | 262144 | 131072 | text | 是 |
| 47 | qwen3.5-flash | 262144 | 131072 | text | 是 |
| 48 | qwen3.6-flash | 262144 | 131072 | text+image | 是 |
| 49 | qwen3.6-plus | 262144 | 131072 | text+image | 是 |
| 50 | qwen3.6-plus-unsafe | 262144 | 131072 | text+image | 是 |
| 51 | qwen3.7-max | 262144 | 131072 | text | 是 |
| 52 | qwen3.7-max-unsafe | 262144 | 131072 | text+image | 是 |
| 53 | qwen3.7-plus | 262144 | 131072 | text+image | 是 |
| 54 | qwen3.7-plus-unsafe | 262144 | 131072 | text+image | 是 |
| 55 | qwen3.7-plus2 | 262144 | 131072 | text+image | 是 |
| 56 | qwen3.8-flash | 262144 | 131072 | text+image | 是 |
| 57 | qwen3.8-max | 262144 | 131072 | text+image | 是 |
| 58 | qwen3.8-max-unsafe | 262144 | 131072 | text | 是 |
| 59 | qwen4-max | 262144 | 131072 | text+image | 是 |
| 60 | qwen4-max-unsafe | 262144 | 131072 | text+image | 是 |
| 61 | test-YfRELA6at6tUKCoo0U0qBtWQZt | 262144 | 131072 | text+image | 是 |
| 62 | ultra | 262144 | 131072 | text+image | 是 |

## 交集 / 差集（判断列表该用哪个）

- ①∩②（既在网关又在售）：**23 个**
- ①−②（网关有、在售表没有）：**39 个**
- ②−①（在售表有、网关没有）：0 个
- ③−①（能力表有、网关没有）：0 个

### ①−② 的 39 个（网关可调用、但不在售、无倍率）

MiniMax-M2.5, MiniMax-M2.5-unsafe, MiniMax-M2.7, deepseek-flash, deepseek-flash-l3, deepseek-flash-l3-layout-analyze, deepseek-v4-flash-l3, deepseek-v4-flash-l3-layout-analyze, deepseek-v4-pro-l3, doubao-1-5-pro-32k-250115, doubao-seed-2-0-lite-260215, doubao-seed-2-0-lite-260428, doubao-seed-2-0-mini-260215, doubao-seed-2-1-pro-260915, glm-4.7, glm-5, glm-5-unsafe, hy3, hy4-preview, kimi-k2.6, kimi-k2.6-unsafe, qw4-tp01, qwen3-coder-next, qwen3-max, qwen3-max-unsafe, qwen3-vl-flash, qwen3-vl-plus, qwen3.5-397b-a17b, qwen3.5-flash, qwen3.6-flash, qwen3.6-plus, qwen3.6-plus-unsafe, qwen3.7-max, qwen3.7-max-unsafe, qwen3.7-plus-unsafe, qwen3.7-plus2, qwen3.8-max-unsafe, qwen4-max-unsafe, test-YfRELA6at6tUKCoo0U0qBtWQZt

### deepseek 家族在三个接口里的分布

| id | ①网关 | ②在售 | ③能力表 | ③窗口 | ③输出 |
|---|---|---|---|---|---|
| deepseek-flash | ✓ |  | ✓ | 262144 | 131072 |
| deepseek-flash-l3 | ✓ |  | ✓ | 1048576 | 262144 |
| deepseek-flash-l3-layout-analyze | ✓ |  | ✓ | 1048576 | 262144 |
| deepseek-v4-flash | ✓ | ✓ | ✓ | 262144 | 131072 |
| deepseek-v4-flash-l3 | ✓ |  | ✓ | 262144 | 131072 |
| deepseek-v4-flash-l3-layout-analyze | ✓ |  | ✓ | 262144 | 131072 |
| deepseek-v4-pro | ✓ | ✓ | ✓ | 262144 | 131072 |
| deepseek-v4-pro-l3 | ✓ |  | ✓ | 262144 | 131072 |

