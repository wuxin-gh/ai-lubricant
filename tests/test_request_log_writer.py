import re

from db import PostgresClient


def test_request_log_insert_sql_matches_parameter_count():
    sql = PostgresClient._REQUEST_LOG_INSERT_SQL
    columns_text = re.search(r"request_logs\s*\((.*?)\)\s*VALUES", sql, re.DOTALL).group(1)
    columns = [column.strip() for column in columns_text.split(",")]
    placeholders = [int(value) for value in re.findall(r"\$(\d+)", sql)]
    params = PostgresClient._request_log_insert_params(
        {"request_id": "req-1", "attempt_key": "attempt-1"}
    )

    assert len(columns) == len(params)
    assert placeholders == list(range(1, len(params) + 1))
