-- Operator-run cleanup only. Do not execute until the migration verification passes.
-- This script deliberately does not drop columns: run the DROP only after every
-- application instance has deployed metadata-only request-log writes.

-- 1. Preflight sizes and payload state.
SELECT pg_size_pretty(pg_total_relation_size('request_logs')) AS request_logs_total,
       pg_size_pretty(pg_table_size('request_logs')) AS heap_toast,
       pg_size_pretty(pg_indexes_size('request_logs')) AS indexes,
       count(*) AS rows,
       count(*) FILTER (WHERE request_body IS NOT NULL OR response_body IS NOT NULL
                             OR router_request_body IS NOT NULL OR router_response_body IS NOT NULL
                             OR request_headers IS NOT NULL OR router_request_headers IS NOT NULL
                             OR response_headers IS NOT NULL) AS payload_rows
FROM request_logs;

-- 2. After ClickHouse migration and application rollout, choose a maintenance window.
-- SET lock_timeout = '5s';
-- ALTER TABLE request_logs
--   DROP COLUMN request_body,
--   DROP COLUMN request_headers,
--   DROP COLUMN router_request_body,
--   DROP COLUMN router_request_headers,
--   DROP COLUMN router_response_body,
--   DROP COLUMN response_body,
--   DROP COLUMN response_headers;

-- 3. Reclaim space internally without blocking normal traffic.
-- VACUUM (ANALYZE) request_logs;

-- 4. Optional: return relation/TOAST files to the OS. This blocks request_logs
-- reads and writes, needs temporary disk and produces substantial WAL.
-- VACUUM (FULL, ANALYZE) request_logs;

-- 5. Postflight.
-- SELECT pg_size_pretty(pg_total_relation_size('request_logs')) AS request_logs_total,
--        pg_size_pretty(pg_table_size('request_logs')) AS heap_toast,
--        pg_size_pretty(pg_indexes_size('request_logs')) AS indexes
-- FROM pg_class WHERE oid = 'request_logs'::regclass;
