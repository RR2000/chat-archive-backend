"""Postgres access: one small pool, rows as dicts, one transaction per `with tx() as cur`."""
from contextlib import contextmanager

from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

_pool = None


def init(cfg):
    global _pool
    if _pool is not None:
        _pool.close()
    _pool = ConnectionPool(
        kwargs={**cfg["DB"], "row_factory": dict_row, "application_name": "chat-archive", "connect_timeout": 5},
        min_size=1, max_size=cfg["DB_POOL_MAX"], open=False, name="chat-archive", timeout=5,
    )
    _pool.open(wait=False)


def close():
    global _pool
    if _pool is not None:
        _pool.close()
        _pool = None


@contextmanager
def tx():
    with _pool.connection() as conn:
        with conn.transaction():
            with conn.cursor() as cur:
                yield cur


def ping():
    try:
        with tx() as cur:
            cur.execute("SELECT 1 AS ok")
            return cur.fetchone()["ok"] == 1
    except Exception:
        return False
