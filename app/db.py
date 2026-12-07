import hashlib
import json
import os
import secrets
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

LATEST_PG_REVISION = "0011_pgvector_hnsw"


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


def _require_postgres_url(url: object) -> str:
    if not isinstance(url, str) or not url.strip():
        raise RuntimeError(
            "QA_DATABASE_URL must be configured (postgresql+psycopg://...); PostgreSQL is required."
        )
    cleaned = url.strip()
    if not cleaned.startswith("postgresql+psycopg://"):
        raise ValueError("QA_DATABASE_URL requires postgresql+psycopg://")
    return cleaned


def database_path() -> str:
    return _require_postgres_url(os.getenv("QA_DATABASE_URL", ""))


@contextmanager
def connect(
    url: str,
    *,
    tenant_id: str | None = None,
    platform_actor_id: str | None = None,
    isolation_level: str | None = None,
):
    pg_url = _require_postgres_url(url)
    from app.events import timer
    from app.postgres import transaction

    with (
        timer("database_transaction"),
        transaction(
            pg_url,
            tenant_id=tenant_id,
            platform_actor_id=platform_actor_id,
            isolation_level=isolation_level,
        ) as session,
    ):
        yield session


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


def migration_reconciliation_report(url: str) -> dict:
    """Inspect existing tenants for 0, 1, or >1 admin accounts without modifying data."""
    with connect(url) as db:
        return _reconcile_legacy_admins_report(db)


def migrate(url: str):
    pg_url = _require_postgres_url(url)
    with connect(pg_url) as db:
        version = db.execute("SELECT version_num FROM alembic_version").fetchone()
        if not version or version[0] != LATEST_PG_REVISION:
            raise RuntimeError("Run alembic upgrade head before starting")


def bump_corpus_version(db, tenant_id: str) -> int:
    """Atomically increment monotonic per-tenant corpus_version inside an active transaction."""
    row = db.execute("SELECT qa_bump_corpus_version(?)", (tenant_id,)).fetchone()
    return int(row[0]) if row else 0


def get_corpus_version(db, tenant_id: str) -> int:
    """Read current monotonic per-tenant corpus_version safely."""
    try:
        row = db.execute("SELECT corpus_version FROM tenants WHERE id = ?", (tenant_id,)).fetchone()
        return int(row[0]) if row and row[0] is not None else 0
    except Exception:
        return 0


def digest(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def create_tenant(url: str, name: str) -> str:
    key = secrets.token_urlsafe(32)
    with connect(url) as db:
        db.execute(
            "INSERT INTO tenants(id, name, key_hash) VALUES (?, ?, ?)",
            (str(uuid4()), name.strip(), digest(key)),
        )
    return key


def bootstrap_platform_owner(url: str, username: str, password_hash: str) -> dict:
    """Idempotently create the single platform system_owner or raise if already bootstrapped."""
    clean_username = username.strip()
    if not clean_username:
        raise ValueError("Platform owner username is required")
    now = int(time.time())
    owner_id = str(uuid4())
    with connect(url) as db:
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
