import hashlib
import json
import logging
import os
import secrets
import sqlite3
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

LATEST_PG_REVISION = "0010_corpus_version"
_LOG = logging.getLogger("uvicorn.error.phase2")


def load_project_dotenv() -> None:
    """Populate unset env vars from project .env when running outside pytest."""
    if "PYTEST_CURRENT_TEST" in os.environ or "pytest" in sys.modules:
        return
    env_path = Path(__file__).resolve().parent.parent / ".env"
    if not env_path.is_file():
        return
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip("'\"")
        if key:
            os.environ.setdefault(key, value)


def database_path():
    if url := os.getenv("QA_DATABASE_URL"):
        if not url.startswith("postgresql+psycopg://"):
            raise ValueError("QA_DATABASE_URL requires postgresql+psycopg")
        return url
    return Path(os.environ.get("QA_DATABASE", "data/qa.sqlite3"))


@contextmanager
def connect(
    path,
    *,
    tenant_id: str | None = None,
    platform_actor_id: str | None = None,
    isolation_level: str | None = None,
):
    if isinstance(path, str) and path.startswith("postgresql+psycopg://"):
        from app.postgres import transaction
        from app.events import timer
        with (
            timer("database_transaction"),
            transaction(
                path,
                tenant_id=tenant_id,
                platform_actor_id=platform_actor_id,
                isolation_level=isolation_level,
            ) as session,
        ):
            yield session
        return
    db = sqlite3.connect(path, timeout=10)
    db.row_factory = sqlite3.Row
    try:
        db.execute("PRAGMA foreign_keys = ON")
        db.execute("PRAGMA busy_timeout = 10000")
        if str(path) != ":memory:":
            db.execute("PRAGMA journal_mode = WAL")
            db.execute("PRAGMA synchronous = NORMAL")
        if isolation_level == "IMMEDIATE":
            db.execute("BEGIN IMMEDIATE")
        with db:
            yield db
    finally:
        db.close()


def _reconcile_legacy_admins_report(db) -> dict:
    rows = db.execute(
        """
        SELECT t.id AS tenant_id, t.name AS tenant_name, a.id AS admin_id, a.username, a.role, a.status
        FROM tenants t
        LEFT JOIN accounts a ON a.tenant_id = t.id AND a.role IN ('admin', 'company_admin')
        ORDER BY t.name, a.username
        """
    ).fetchall()
    grouped: dict[str, dict] = {}
    for r in rows:
        tid = r["tenant_id"]
        entry = grouped.setdefault(tid, {"tenant_id": tid, "tenant_name": r["tenant_name"], "admins": []})
        if r["admin_id"] is not None:
            entry["admins"].append({"id": r["admin_id"], "username": r["username"], "role": r["role"], "status": r["status"]})

    zero_admins = [{"tenant_id": e["tenant_id"], "tenant_name": e["tenant_name"]} for e in grouped.values() if len(e["admins"]) == 0]
    single_admins = [
        {"tenant_id": e["tenant_id"], "tenant_name": e["tenant_name"], "admin_username": e["admins"][0]["username"]}
        for e in grouped.values()
        if len(e["admins"]) == 1
    ]
    multi_admins = [
        {
            "tenant_id": e["tenant_id"],
            "tenant_name": e["tenant_name"],
            "admin_count": len(e["admins"]),
            "usernames": [a["username"] for a in e["admins"]],
        }
        for e in grouped.values()
        if len(e["admins"]) > 1
    ]
    return {
        "zero_admin_tenants": zero_admins,
        "single_admin_tenants": single_admins,
        "multi_admin_tenants": multi_admins,
    }


def migration_reconciliation_report(path) -> dict:
    """Inspect existing tenants for 0, 1, or >1 admin accounts without modifying data."""
    with connect(path) as db:
        return _reconcile_legacy_admins_report(db)


def migrate(path: str | Path):
    if isinstance(path, str) and path.startswith("postgresql+psycopg://"):
        with connect(path) as db:
            version = db.execute("SELECT version_num FROM alembic_version").fetchone()
            if not version or version[0] != LATEST_PG_REVISION:
                raise RuntimeError("Run alembic upgrade head before starting")
        return
    if str(path) != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    schemas = sorted(Path(__file__).with_name("migrations").glob("*.sql"))
    db = sqlite3.connect(path, timeout=10)
    db.row_factory = sqlite3.Row
    try:
        db.execute("PRAGMA foreign_keys = ON")
        db.execute("PRAGMA busy_timeout = 10000")
        if str(path) != ":memory:":
            db.execute("PRAGMA journal_mode = WAL")
            db.execute("PRAGMA synchronous = NORMAL")
        with db:
            db.execute("BEGIN IMMEDIATE")
            version = db.execute("PRAGMA user_version").fetchone()[0]
        if version > len(schemas):
            raise RuntimeError(f"Unsupported database version {version}")
        for number, schema in enumerate(schemas[version:], start=version + 1):
            if schema.name.startswith("008_"):
                with db:
                    report = _reconcile_legacy_admins_report(db)
                    _LOG.info(
                        "SQLite migration 008 reconciliation: zero_admin=%d single_admin=%d multi_admin=%d",
                        len(report["zero_admin_tenants"]),
                        len(report["single_admin_tenants"]),
                        len(report["multi_admin_tenants"]),
                    )
                    if report["multi_admin_tenants"]:
                        details = "; ".join(
                            f"{m['tenant_name']} ({m['tenant_id']}): {m['admin_count']} admins {m['usernames']}"
                            for m in report["multi_admin_tenants"]
                        )
                        raise RuntimeError(
                            "Migration 008 aborted: existing tenant(s) have multiple admin accounts. "
                            f"Resolve manually before upgrading: {details}"
                        )
                db.execute("PRAGMA foreign_keys = OFF")
            try:
                with db:
                    db.execute("BEGIN IMMEDIATE")
                    statement = ""
                    for line in schema.read_text().splitlines(keepends=True):
                        statement += line
                        if sqlite3.complete_statement(statement):
                            db.execute(statement)
                            statement = ""
                    if statement.strip():
                        raise RuntimeError(f"Incomplete migration {schema.name}")
                    db.execute(f"PRAGMA user_version = {number}")
            finally:
                if schema.name.startswith("008_"):
                    db.execute("PRAGMA foreign_keys = ON")
                    fk_violations = db.execute("PRAGMA foreign_key_check").fetchall()
                    if fk_violations:
                        raise RuntimeError("Foreign key integrity check failed after migration 008")
    finally:
        db.close()


def bump_corpus_version(db, tenant_id: str) -> int:
    """Atomically increment monotonic per-tenant corpus_version inside an active transaction."""
    if isinstance(db, sqlite3.Connection):
        db.execute(
            "UPDATE tenants SET corpus_version = corpus_version + 1 WHERE id = ?",
            (tenant_id,),
        )
        row = db.execute("SELECT corpus_version FROM tenants WHERE id = ?", (tenant_id,)).fetchone()
        return int(row[0]) if row else 0
    row = db.execute("SELECT qa_bump_corpus_version(?)", (tenant_id,)).fetchone()
    return int(row[0]) if row else 0


def get_corpus_version(db, tenant_id: str) -> int:
    """Read current monotonic per-tenant corpus_version safely."""
    try:
        row = db.execute("SELECT corpus_version FROM tenants WHERE id = ?", (tenant_id,)).fetchone()
        return int(row[0]) if row and row[0] is not None else 0
    except Exception:
        return 0


def digest(key):
    return hashlib.sha256(key.encode()).hexdigest()


def create_tenant(path, name):
    key = secrets.token_urlsafe(32)
    with connect(path) as db:
        db.execute(
            "INSERT INTO tenants(id, name, key_hash) VALUES (?, ?, ?)",
            (str(uuid4()), name.strip(), digest(key)),
        )
    return key


def bootstrap_platform_owner(path, username: str, password_hash: str) -> dict:
    """Idempotently create the single platform system_owner or raise if already bootstrapped."""
    clean_username = username.strip()
    if not clean_username:
        raise ValueError("Platform owner username is required")
    now = int(time.time())
    owner_id = str(uuid4())
    with connect(path, isolation_level="IMMEDIATE") as db:
        existing = db.execute("SELECT id, username, status, created_at FROM platform_accounts").fetchone()
        if existing:
            raise RuntimeError(f"Platform system_owner already exists (username={existing['username']})")
        db.execute(
            """
            INSERT INTO platform_accounts(id, username, password_hash, status, singleton_guard, created_at)
            VALUES (?, ?, ?, 'active', 1, ?)
            """,
            (owner_id, clean_username, password_hash, now),
        )
        db.execute(
            """
            INSERT INTO platform_audit_logs(id, actor_id, action, target_tenant_id, target_account_id, metadata, created_at)
            VALUES (?, ?, 'platform_owner_bootstrapped', NULL, ?, ?, ?)
            """,
            (str(uuid4()), owner_id, owner_id, json.dumps({"username": clean_username}), now),
        )
    return {"id": owner_id, "username": clean_username, "created_at": now}
