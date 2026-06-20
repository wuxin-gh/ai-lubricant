# Changelog

## [system-optimization] - 2026-05-15

### Architecture Redesign
- **config_store.py**: Add RedisConfigCache layer for config caching (TTL 300s)
- **config.json**: Reduce from 69 to 21 lines, only keep postgres/redis/server system configs
- **rate_limiter.py**: Add RedisRateTracker class for Redis-backed RPM/TPM sliding window counters
- **admin.py**: Migrate admin sessions to Redis (with memory fallback)

### Rate Limiting & Scheduling
- **rate_limiter.py**: Implement priority-based sorting + weight-based random selection algorithm
- **rate_limiter.py**: Add clean_response_loop for scheduled response_body cleanup (daily 2AM)
- **db.py**: Add clean_response_bodies() and delete_old_logs() methods
- **config.py**: Add data_retention config accessors

### Request ID & Database
- **main.py**: Change request_id format from req_{timestamp} to req_{uuid}_{timestamp}
- **db.py**: Add parent_request_id column to request_logs table
- **sql/init.sql**: Add parent_request_id migration SQL

### Provider Fixes
- **jiekou.py**: Fix init_auth to call check_auth() when is_check=True (was showing "待检查")
- **qwen.py**: Add response_format: {"type": "json_object"} for tool/function calling
- **base.py**: Fix hardcoded redis_prefix (was 'eaichat', now uses PROVIDER_NAME)
- **eaichat.py/puter.py/zenmux.py**: Unify init_auth to call check_auth() when is_check=True
- **xiaomi.py**: Verify init_auth already correct

### Messaging & Tools
- **tool_utils.py**: Update JSON prompt to require pure JSON output without Markdown wrapping
- **message_utils.py**: Add JSON constraint system message in combine_messages
- **providers/__init__.py**: Import ModelScopeProvider

### Frontend
- **static/admin.html**: Unify model management component across all channel detail pages
  - All channels now show "获取模型列表" button
  - Add "单独保存" button for model configs
  - Model table scroll improvements

### Code Cleanup
- Move 1.py, 2.py, convert_excel.py, convert_excel_run.py, modify_admin.py to script/ directory
- Update .dockerignore to exclude script/

### Statistics
- 23 files changed, +566/-258 lines
