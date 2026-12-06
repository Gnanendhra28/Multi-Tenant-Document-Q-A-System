"""Adapt parameterized repository queries to pooled PostgreSQL sessions with transaction-local RLS context."""
from contextlib import contextmanager
from functools import lru_cache

from sqlalchemy import create_engine

from app.events import timer


class Record(tuple):
    columns: tuple[str, ...] = ()

    def keys(self):
        return self.columns

    def __getitem__(self, key):
        index = self.columns.index(key) if isinstance(key, str) else key
        return super().__getitem__(index)


def records(cursor):
    columns = tuple(column.name for column in cursor.description or ())

    def make(values):
        record = Record(values)
        record.columns = columns
        return record

    return make


@lru_cache(maxsize=4)
def engine(url):
    return create_engine(
        url,
        pool_size=5,
        max_overflow=5,
        pool_timeout=10,
        pool_pre_ping=True,
        hide_parameters=True,
    )


class Session:
    def __init__(self, connection):
        self.connection = connection

    def cursor(self):
        return self.connection.cursor(row_factory=records)

    def execute(self, sql, args=()):
        cursor = self.cursor()
        with timer("database_execute"):
            cursor.execute(sql.replace("?", "%s"), args)
        return cursor

    def executemany(self, sql, rows):
        self.cursor().executemany(sql.replace("?", "%s"), rows)


@contextmanager
def transaction(
    url,
    *,
    tenant_id: str | None = None,
    platform_actor_id: str | None = None,
    isolation_level: str | None = None,
):
    pooled = engine(url).raw_connection()
    try:
        driver_conn = pooled.driver_connection
        if driver_conn is None:
            raise RuntimeError("PostgreSQL pool connection has no active driver connection")
        with driver_conn.transaction():
            if isolation_level == "REPEATABLE READ":
                driver_conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            # Always set or explicitly clear transaction-local tenant & platform contexts to prevent pool leakage.
            driver_conn.execute(
                "SELECT set_config('app.tenant_id', %s, true), set_config('app.platform_actor_id', %s, true)",
                (
                    str(tenant_id) if tenant_id is not None else "",
                    str(platform_actor_id) if platform_actor_id is not None else "",
                ),
            )
            yield Session(driver_conn)
    finally:
        pooled.close()
