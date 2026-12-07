import asyncio
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import sys
import tempfile

import httpx
import pytest
from psycopg.errors import InsufficientPrivilege, UniqueViolation

from app.auth import hasher
from app.db import bootstrap_platform_owner, connect, create_tenant, migrate
from app.embeddings import OllamaEncoder
from app.ingestion import Ingestion
from app.jobs import process_one
from app.main import create_app
from app.postgres import engine
from app.retrieval import PgVectorIndex
from app.settings import Settings


def _find_pg_bin(name: str) -> str | None:
    found = shutil.which(name)
    if found:
        return found
    hb = Path("/opt/homebrew/bin") / name
    return str(hb) if hb.exists() else None


def _pg_bin(name: str) -> str:
    resolved = _find_pg_bin(name)
    if resolved is None:
        raise FileNotFoundError(f"Missing PostgreSQL binary: {name}")
    return resolved


HAS_PG_BINARIES = all(_find_pg_bin(n) is not None for n in ("initdb", "pg_ctl", "createdb", "psql", "pg_dump", "pg_restore"))


@pytest.mark.skipif(not HAS_PG_BINARIES, reason="PostgreSQL 16 binaries not available")
def test_postgresql_rls_restricted_role_pooling_and_backup_restore(monkeypatch, mock_ollama_url):
    with tempfile.TemporaryDirectory() as tmp:
        pgdata = Path(tmp) / "pgdata"
        port = 55433
        env = os.environ | {"LC_ALL": "C"}
        subprocess.run([_pg_bin("initdb"), "-D", str(pgdata), "-U", "qa_migrator", "-A", "trust", "-E", "UTF8"], check=True, stdout=subprocess.DEVNULL, env=env)
        subprocess.run([_pg_bin("pg_ctl"), "-D", str(pgdata), "-o", f"-p {port} -k {tmp}", "-l", str(Path(tmp) / "pg.log"), "start"], check=True, env=env)
        try:
            subprocess.run([_pg_bin("createdb"), "-h", "127.0.0.1", "-p", str(port), "-U", "qa_migrator", "qa"], check=True)
            migrator_url = f"postgresql+psycopg://qa_migrator@127.0.0.1:{port}/qa"
            subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"], check=True, env=os.environ | {"QA_DATABASE_URL": migrator_url})

            runtime_pw = secrets.token_urlsafe(16)
            subprocess.run(
                [
                    _pg_bin("psql"), "-h", "127.0.0.1", "-p", str(port), "-U", "qa_migrator", "-d", "qa", "-v", "ON_ERROR_STOP=1", "-c",
                    f"CREATE ROLE qa_app LOGIN PASSWORD '{runtime_pw}' NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS INHERIT IN ROLE qa_runtime_role;",
                ],
                check=True,
                stdout=subprocess.DEVNULL,
            )
            runtime_url = f"postgresql+psycopg://qa_app:{runtime_pw}@127.0.0.1:{port}/qa"

            migrate(runtime_url)
            bootstrap_platform_owner(migrator_url, "root.owner", hasher.hash("PlatformOwnerPass2026!"))

            # Singleton invariant on platform_accounts blocks second system_owner even for schema owner
            with pytest.raises((RuntimeError, UniqueViolation)):
                bootstrap_platform_owner(migrator_url, "root.owner2", hasher.hash("PlatformOwnerPass2026!"))

            # Restricted runtime role cannot insert directly into tenants, tamper with alembic_version, or read platform tables
            with pytest.raises(InsufficientPrivilege):
                create_tenant(runtime_url, "DirectBypassTenant")
            for bad_sql in ("DELETE FROM alembic_version", "DROP TABLE tenants", "INSERT INTO platform_audit_logs(id, action, created_at) VALUES ('x', 'y', 1)"):
                with pytest.raises(InsufficientPrivilege):
                    with connect(runtime_url) as db:
                        db.execute(bad_sql)

            # Empty app.tenant_id and app.platform_actor_id fail closed across tenants & platform tables
            with connect(runtime_url) as db:
                assert db.execute("SELECT count(*) FROM tenants").fetchone()[0] == 0
                assert db.execute("SELECT count(*) FROM documents").fetchone()[0] == 0
                assert db.execute("SELECT count(*) FROM platform_accounts").fetchone()[0] == 0
                assert db.execute("SELECT count(*) FROM platform_sessions").fetchone()[0] == 0
                assert db.execute("SELECT count(*) FROM platform_audit_logs").fetchone()[0] == 0

            # Create recovery key test tenant via migrator for key recovery check later, and main tenants via System Owner API
            monkeypatch.setenv("QA_PROVIDER", "ollama")
            monkeypatch.setenv("QA_OLLAMA_URL", mock_ollama_url)
            monkeypatch.setenv("QA_DIMENSION", "768")
            monkeypatch.setenv("QA_VECTOR_BACKEND", "pgvector")
            api = create_app(runtime_url)
            s = Settings(provider="ollama", ollama_url=mock_ollama_url, dimension=768, vector_backend="pgvector")
            ing = Ingestion(runtime_url, OllamaEncoder(s), s, PgVectorIndex(dimension=768))

            async def e2e():
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api), base_url="http://test") as c:
                    # 1. System Owner login
                    p_tok = (await c.post("/v1/platform/login", json={"username": "root.owner", "password": "PlatformOwnerPass2026!"})).json()["access_token"]
                    hp = {"Authorization": f"Bearer {p_tok}"}

                    # Platform identity cannot access tenant endpoints
                    assert (await c.get("/v1/documents", headers=hp)).status_code == 401
                    assert (await c.post("/v1/ask", headers=hp, json={"question": "test"})).status_code == 401

                    # 2. Atomic Company Provisioning (PgAlpha & PgBeta) + Company Admin activation
                    prov_a = await c.post("/v1/platform/tenants", headers=hp, json={"name": "PgAlpha", "admin_username": "alpha.admin"})
                    assert prov_a.status_code == 201
                    ta = prov_a.json()["tenant"]["id"]
                    act_a = await c.post("/v1/auth/activate-admin", json={"activation_token": prov_a.json()["activation_token"], "password": "AlphaAdminPass2026!"})
                    assert act_a.status_code == 200
                    ha = {"Authorization": f"Bearer {act_a.json()['access_token']}"}

                    prov_b = await c.post("/v1/platform/tenants", headers=hp, json={"name": "PgBeta", "admin_username": "beta.admin"})
                    assert prov_b.status_code == 201
                    tb = prov_b.json()["tenant"]["id"]
                    act_b = await c.post("/v1/auth/activate-admin", json={"activation_token": prov_b.json()["activation_token"], "password": "BetaAdminPass2026!"})
                    assert act_b.status_code == 200
                    hb = {"Authorization": f"Bearer {act_b.json()['access_token']}"}

                    # Tenant admin cannot call platform endpoints
                    assert (await c.get("/v1/platform/tenants", headers=ha)).status_code == 401

                    # Company Admin cannot create another company_admin
                    assert (await c.post("/v1/users", headers=ha, json={"username": "ca2", "password": "strong-password-123", "role": "company_admin"})).status_code == 422

                    # Normal member flow + worker + RAG + usage accounting
                    assert (await c.post("/v1/users", headers=ha, json={"username": "u1", "password": "strong-password-123", "role": "member"})).status_code == 201
                    tok = (await c.post("/v1/login", json={"tenant": "PgAlpha", "username": "u1", "password": "strong-password-123"})).json()["access_token"]
                    hu = {"Authorization": f"Bearer {tok}"}
                    job = (await c.post("/v1/jobs", headers=hu | {"X-Filename": "p.txt", "Content-Type": "text/plain"}, content=b"Annual leave is 20 days.")).json()
                    assert process_one(runtime_url, ing)
                    assert (await c.get("/v1/jobs/" + job["id"], headers=hu)).json()["status"] == "completed"
                    assert (await c.get("/v1/jobs/" + job["id"], headers=hb)).status_code == 404
                    res = (await c.post("/v1/ask", headers=hu, json={"question": "How many annual leave days?"})).json()
                    assert res["evidence_status"] == "supported" and "20 days" in res["answer"]
                    assert (await c.get("/v1/usage/llm", headers=ha)).json()["total_requests"] == 1
                    assert (await c.get("/v1/usage/llm", headers=hb)).json()["total_requests"] == 0

                    # Single-use invite creation and atomic acceptance under PostgreSQL Forced RLS
                    inv = (await c.post("/v1/invites", headers=ha, json={"role": "reader", "expires_in_hours": 24})).json()
                    assert len((await c.get("/v1/invites", headers=hb)).json()) == 0
                    acc = await c.post(
                        "/v1/invites/accept",
                        json={"invite_token": inv["invite_token"], "username": "pg.invited", "password": "pg-strong-password-123"},
                    )
                    assert acc.status_code == 201 and acc.json()["tenant_name"] == "PgAlpha" and acc.json()["role"] == "reader"
                    assert (
                        await c.post(
                            "/v1/invites/accept",
                            json={"invite_token": inv["invite_token"], "username": "pg.invited2", "password": "pg-strong-password-456"},
                        )
                    ).status_code == 400

                    # Recovery tenant-key exchange disabled by default; enabled when flagged
                    assert (await c.post("/v1/tenant-key/rotate", headers=ha)).status_code == 403
                    monkeypatch.setenv("QA_ALLOW_TENANT_KEY_RECOVERY", "1")
                    new_key_a = (await c.post("/v1/tenant-key/rotate", headers=ha)).json()["tenant_key"]
                    ex_tok = (await c.post("/v1/auth/tenant-key", json={"tenant_key": new_key_a})).json()["access_token"]
                    assert (await c.get("/v1/me", headers={"Authorization": f"Bearer {ex_tok}"})).json()["role"] == "company_admin"
                    assert (await c.post("/v1/logout", headers={"Authorization": f"Bearer {ex_tok}"})).status_code == 200
                    assert (await c.get("/v1/me", headers={"Authorization": f"Bearer {ex_tok}"})).status_code == 401
                    monkeypatch.setenv("QA_ALLOW_TENANT_KEY_RECOVERY", "0")

                    # Disable user & verify revocation under PostgreSQL RLS
                    u1_id = [u["id"] for u in (await c.get("/v1/users", headers=ha)).json() if u["username"] == "u1"][0]
                    assert (await c.patch(f"/v1/users/{u1_id}", headers=ha, json={"status": "disabled"})).status_code == 200
                    assert (await c.get("/v1/me", headers=hu)).status_code == 401
                    assert (await c.post("/v1/login", json={"tenant": "PgAlpha", "username": "u1", "password": "strong-password-123"})).status_code == 401

                    # Company Admin replacement revokes old company_admin session, demotes/disables, and issues new activation
                    rep = await c.post(f"/v1/platform/tenants/{ta}/company-admin/replace", headers=hp, json={"new_username": "alpha.admin2"})
                    assert rep.status_code == 200
                    assert (await c.get("/v1/me", headers=ha)).status_code == 401

                    # Company suspension blocks login & invalidates active sessions
                    assert (await c.patch(f"/v1/platform/tenants/{tb}/status", headers=hp, json={"status": "suspended"})).status_code == 200
                    assert (await c.get("/v1/me", headers=hb)).status_code == 401
                    assert (await c.post("/v1/login", json={"tenant": "PgBeta", "username": "beta.admin", "password": "BetaAdminPass2026!"})).status_code == 401
                    assert (await c.patch(f"/v1/platform/tenants/{tb}/status", headers=hp, json={"status": "active"})).status_code == 200

                    # Platform delete cleanly purges disposable tenant via SECURITY DEFINER while preserving audit history
                    prov_del = (await c.post("/v1/platform/tenants", headers=hp, json={"name": "PgDisposable", "admin_username": "disp.admin"})).json()
                    tdel = prov_del["tenant"]["id"]
                    assert (await c.delete(f"/v1/platform/tenants/{tdel}", headers=hp)).status_code == 200
                    assert (await c.delete(f"/v1/platform/tenants/{tdel}", headers=hp)).status_code == 404
                    assert any(a["action"] == "tenant_deleted" and a["target_tenant_id"] == tdel for a in (await c.get("/v1/platform/audit", headers=hp)).json())

                    return ta, tb

            ta, tb = asyncio.run(e2e())

            # Direct cross-tenant SQL inserts fail under Forced RLS and unique company_admin invariant holds
            with pytest.raises(InsufficientPrivilege):
                with connect(runtime_url) as db:
                    db.execute("INSERT INTO documents(id, tenant_id, title) VALUES ('d1', ?, 'bad')", (ta,))
            with pytest.raises(InsufficientPrivilege):
                with connect(runtime_url, tenant_id=ta) as db:
                    db.execute("INSERT INTO documents(id, tenant_id, title) VALUES ('d2', ?, 'cross')", (tb,))
            with pytest.raises(UniqueViolation):
                with connect(migrator_url) as db:
                    db.execute("INSERT INTO accounts(id, tenant_id, username, password_hash, role, status) VALUES ('dup-ca', ?, 'dup.ca', 'h', 'company_admin', 'active')", (tb,))

            # Rollback & pooled connection reuse leaks zero tenant OR platform context
            with pytest.raises(RuntimeError):
                with connect(runtime_url, tenant_id=ta, platform_actor_id="fake-pid") as db:
                    db.execute("INSERT INTO documents(id, tenant_id, title) VALUES ('d3', ?, 'tmp')", (ta,))
                    raise RuntimeError("abort")
            with connect(runtime_url) as db:
                assert db.execute("SELECT current_setting('app.tenant_id', true)").fetchone()[0] == ""
                assert db.execute("SELECT current_setting('app.platform_actor_id', true)").fetchone()[0] == ""
                assert db.execute("SELECT count(*) FROM documents").fetchone()[0] == 0

            # Concurrent worker claim exclusivity under PostgreSQL FOR UPDATE SKIP LOCKED + Forced RLS
            from concurrent.futures import ThreadPoolExecutor
            from app.jobs import submit as pg_submit
            pg_submit(runtime_url, ta, "pg-race.txt", "text/plain", b"Postgres concurrent job content.")
            with ThreadPoolExecutor(max_workers=3) as pool:
                pg_claims = list(pool.map(lambda _i: process_one(runtime_url, ing), range(3)))
            assert pg_claims.count(True) == 1 and pg_claims.count(False) == 2

            # Missing tenant context fails closed on account_tokens & tenant_key_sessions under Forced RLS
            with connect(runtime_url) as db:
                assert db.execute("SELECT count(*) FROM tenant_key_sessions").fetchone()[0] == 0
                assert db.execute("SELECT count(*) FROM account_tokens").fetchone()[0] == 0
            with pytest.raises(InsufficientPrivilege):
                with connect(runtime_url) as db:
                    db.execute("INSERT INTO tenant_key_sessions(digest, tenant_id, expires) VALUES ('x', ?, 9999999999)", (ta,))

            # Backup & restore verification into separate empty database
            dump_file = Path(tmp) / "qa.dump"
            subprocess.run([_pg_bin("pg_dump"), "-h", "127.0.0.1", "-p", str(port), "-U", "qa_migrator", "-Fc", "qa", "-f", str(dump_file)], check=True)
            subprocess.run([_pg_bin("createdb"), "-h", "127.0.0.1", "-p", str(port), "-U", "qa_migrator", "qa_restore"], check=True)
            subprocess.run([_pg_bin("pg_restore"), "-h", "127.0.0.1", "-p", str(port), "-U", "qa_migrator", "-d", "qa_restore", "--exit-on-error", str(dump_file)], check=True)
            restore_url = f"postgresql+psycopg://qa_app:{runtime_pw}@127.0.0.1:{port}/qa_restore"
            with connect(restore_url, tenant_id=ta) as db:
                assert db.execute("SELECT count(*) FROM documents").fetchone()[0] == 2
                assert db.execute("SELECT count(*) FROM passages").fetchone()[0] == 2
                assert db.execute("SELECT count(*) FROM llm_usage").fetchone()[0] == 1
            engine(runtime_url).dispose()
            engine(restore_url).dispose()
        finally:
            subprocess.run([_pg_bin("pg_ctl"), "-D", str(pgdata), "stop", "-m", "immediate"], check=False, stdout=subprocess.DEVNULL)
