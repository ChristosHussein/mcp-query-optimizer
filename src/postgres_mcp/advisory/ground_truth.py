"""Shared checks for cached rewrite reference results."""

import hashlib
import json

import pglast
from pglast.ast import SelectStmt


def has_ordered_limit(sql: str) -> bool:
    statements = pglast.parse_sql(sql)
    if len(statements) != 1 or not isinstance(statements[0].stmt, SelectStmt):
        raise ValueError("Expected one SELECT statement for the reference query")
    stmt = statements[0].stmt
    return bool(stmt.sortClause and stmt.limitCount)


def sql_digest(sql: str) -> str:
    return hashlib.sha256(sql.replace("\r\n", "\n").encode()).hexdigest()


def rows_digest(rows: list) -> str:
    return hashlib.sha256(json.dumps(rows, sort_keys=True).encode()).hexdigest()[:16]


def valid_ground_truth(entry: object, sql: str) -> bool:
    if not isinstance(entry, dict) or entry.get("timed_out"):
        return False
    rows = entry.get("rows")
    # Original caches contain a result digest only. New entries also bind the SQL.
    return (
        isinstance(rows, list)
        and len(rows) == entry.get("row_count")
        and entry.get("sha256_16") == rows_digest(rows)
        and entry.get("check_order") is has_ordered_limit(sql)
        and ("sql_sha256" not in entry or entry["sql_sha256"] == sql_digest(sql))
    )
