"""Adapt SQLAlchemy 2.x pooled PostgreSQL sessions with transaction-local RLS context."""
from contextlib import contextmanager
from functools import lru_cache

from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session as SASession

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
    """Database session adapter backed by SQLAlchemy 2.x transaction & connection pooling."""

    def __init__(self, orm_session: SASession, driver_connection):
        self.orm = orm_session
        self.connection = driver_connection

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
    with SASession(bind=engine(url), expire_on_commit=False) as orm_session:
        with orm_session.begin():
            if isolation_level == "REPEATABLE READ":
                orm_session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ"))
            # Always set or explicitly clear transaction-local tenant & platform contexts to prevent pool leakage.
            orm_session.execute(
                text(
                    "SELECT set_config('app.tenant_id', :tid, true), "
                    "set_config('app.platform_actor_id', :pid, true)"
                ),
                {
                    "tid": str(tenant_id) if tenant_id is not None else "",
                    "pid": str(platform_actor_id) if platform_actor_id is not None else "",
                },
            )
            sa_conn = orm_session.connection()
            driver_conn = getattr(sa_conn.connection, "driver_connection", None)
            if driver_conn is None:
                raise RuntimeError("PostgreSQL pool connection has no active driver connection")
            yield Session(orm_session, driver_conn)
