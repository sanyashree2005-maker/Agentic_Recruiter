"""
snowflake_client.py — The ONLY module with database credentials.

Every query passes through validate() before execution. Fail-closed:
a query that doesn't pass never reaches the warehouse.

COST GUARD (you have $400 on a 30-day trial; POSITIONS is 272GB):
    ALTER WAREHOUSE COMPUTE_WH SET
      WAREHOUSE_SIZE = 'XSMALL'
      AUTO_SUSPEND = 60
      STATEMENT_TIMEOUT_IN_SECONDS = 600;

Run that once in the Snowflake UI before using this module.
"""
from __future__ import annotations
import os
import time

from dotenv import load_dotenv

from .query_planner import CompiledQuery, validate
from core.logger import logger

load_dotenv(override=True)

_CONN = None


def connect():
    """Lazy singleton. Snowflake connections are expensive to open."""
    global _CONN
    if _CONN is not None:
        return _CONN

    import snowflake.connector

    missing = [k for k in ("SNOWFLAKE_ACCOUNT", "SNOWFLAKE_USER", "SNOWFLAKE_PASSWORD")
               if not os.getenv(k)]
    if missing:
        raise RuntimeError(
            f"Missing env vars: {missing}. Copy .env.example -> .env and fill it in."
        )

    _CONN = snowflake.connector.connect(
        account=os.environ["SNOWFLAKE_ACCOUNT"],
        user=os.environ["SNOWFLAKE_USER"],
        password=os.environ["SNOWFLAKE_PASSWORD"],
        warehouse=os.getenv("SNOWFLAKE_WAREHOUSE", "COMPUTE_WH"),
        role=os.getenv("SNOWFLAKE_ROLE", "ACCOUNTADMIN"),
        client_session_keep_alive=True,
    )
    return _CONN


def run(q: CompiledQuery, *, limit: int | None = None, verbose: bool = True) -> list[dict]:
    """
    Execute a CompiledQuery.

    `limit` is a DEV GUARD, not a filter. It caps rows returned while you are
    iterating so you don't burn credits on a 272GB table. It has nothing to do
    with the retrieval gate — do NOT use it to "make the result set manageable".
    That is the exact failure this system exists to prevent.
    """
    import snowflake.connector

    validate(q)  # ← fail closed. never skip.

    sql = q.sql
    if limit is not None:
        sql = f"SELECT * FROM (\n{sql}\n) LIMIT {int(limit)}"
        if verbose:
            logger.info(f"[dev guard] LIMIT {limit} — cost control only, not a filter")

    conn = connect()
    cur = conn.cursor(snowflake.connector.DictCursor)

    t0 = time.time()
    try:
        cur.execute(sql, q.binds)
        rows = cur.fetchall()
    finally:
        cur.close()

    if verbose:
        logger.info(f"[snowflake] {len(rows):,} rows in {time.time() - t0:.1f}s (template {q.template_version})")
    return rows


def run_one(q: CompiledQuery, **kw) -> dict:
    rows = run(q, **kw)
    if not rows:
        raise RuntimeError("expected 1 row, got 0")
    return rows[0]


def close() -> None:
    global _CONN
    if _CONN is not None:
        _CONN.close()
        _CONN = None
