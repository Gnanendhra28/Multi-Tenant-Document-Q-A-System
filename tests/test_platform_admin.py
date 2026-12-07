"""Comprehensive Phase 1 & Phase 2 security tests for System Owner, Company Admin lifecycle, suspension, and password resets."""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import time
from uuid import uuid4

import httpx
import pytest

from app.auth import hasher
from app.db import bootstrap_platform_owner, connect, create_tenant, digest, migrate, migration_reconciliation_report
from app.embeddings import OllamaEncoder
from app.infrastructure import reset_auth_rate_limits
from app.ingestion import Ingestion
from app.jobs import process_one
from app.main import create_app
from app.retrieval import PgVectorIndex
from app.settings import Settings


@pytest.fixture(autouse=True)
def _reset_limits():
    reset_auth_rate_limits()
    yield
    reset_auth_rate_limits()


def test_cli_bootstrap_owner_idempotent_and_migration_reconciliation(pg_db):
    pg_url = pg_db.migrator_url
    migrate(pg_url)
    secret = "PlatformSecretPass2026!"
    env = dict(os.environ) | {"QA_DATABASE_URL": pg_url}

    res = subprocess.run(
        [sys.executable, "-m", "app.cli", "bootstrap-owner", "--username", "root.owner", "--password-stdin"],
        input=secret + "\n",
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    out = json.loads(res.stdout)
    assert out["status"] == "bootstrapped" and out["username"] == "root.owner"
    assert secret not in res.stdout and secret not in res.stderr

    # Duplicate bootstrap fails loudly without overwriting existing System Owner
    dup = subprocess.run(
        [sys.executable, "-m", "app.cli", "bootstrap-owner", "--username", "attacker.owner", "--password-stdin"],
        input="AnotherStrongPass2026!\n",
        env=env,
        capture_output=True,
        text=True,
    )
    assert dup.returncode != 0
    with connect(pg_url) as db:
        rows = db.execute("SELECT username FROM platform_accounts").fetchall()
    assert [r[0] for r in rows] == ["root.owner"]

    # Migration reconciliation detects zero-admin vs single-admin tenants in PostgreSQL without altering roles
    create_tenant(pg_url, "ZeroAdminCo")
    create_tenant(pg_url, "SingleAdminCo")
    with connect(pg_url) as db:
        tid_zero = db.execute("SELECT id FROM tenants WHERE name=?", ("ZeroAdminCo",)).fetchone()[0]
        tid_single = db.execute("SELECT id FROM tenants WHERE name=?", ("SingleAdminCo",)).fetchone()[0]
        db.execute(
            "INSERT INTO accounts(id, tenant_id, username, password_hash, role, status) VALUES (?, ?, 'adm1', 'h1', 'company_admin', 'active')",
            (str(uuid4()), tid_single),
        )
    report = migration_reconciliation_report(pg_url)
    assert [entry["tenant_name"] for entry in report["zero_admin_tenants"]] == ["ZeroAdminCo"]
    assert [entry["tenant_name"] for entry in report["single_admin_tenants"]] == ["SingleAdminCo"]
    assert report["multi_admin_tenants"] == []
    with connect(pg_url) as db:
        assert db.execute("SELECT count(*) FROM accounts WHERE tenant_id=?", (tid_zero,)).fetchone()[0] == 0
        roles = [r[0] for r in db.execute("SELECT role FROM accounts WHERE tenant_id=?", (tid_single,)).fetchall()]
    assert roles == ["company_admin"]


def test_platform_owner_boundary_provisioning_activation_and_isolation(pg_db):
    db_path = pg_db.url
    migrate(pg_db.migrator_url)
    bootstrap_platform_owner(pg_db.migrator_url, "sys.owner", hasher.hash("SystemOwnerPass2026!"))
    api = create_app(db_path)

    async def exercise():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api), base_url="http://test") as c:
            # Invalid login rejected cleanly
            assert (await c.post("/v1/platform/login", json={"username": "sys.owner", "password": "wrong"})).status_code == 401
            p_res = await c.post("/v1/platform/login", json={"username": "sys.owner", "password": "SystemOwnerPass2026!"})
            assert p_res.status_code == 200
            p_tok = p_res.json()["access_token"]
            hp = {"Authorization": f"Bearer {p_tok}"}

            me_p = await c.get("/v1/platform/me", headers=hp)
            assert me_p.status_code == 200 and me_p.json()["role"] == "system_owner"

            # System Owner token rejected across ALL tenant workspace APIs (401)
            for method, path_url, payload in (
                ("GET", "/v1/documents", None),
                ("POST", "/v1/search", {"query": "test"}),
                ("POST", "/v1/ask", {"question": "test"}),
                ("GET", "/v1/users", None),
                ("GET", "/v1/usage", None),
                ("GET", "/v1/system/health", None),
            ):
                assert (await c.request(method, path_url, headers=hp, json=payload)).status_code == 401

            # Create Company + Initial Pending Company Admin atomically
            prov = await c.post("/v1/platform/tenants", headers=hp, json={"name": "NovaCorp", "admin_username": "nova.owner"})
            assert prov.status_code == 201
            pdata = prov.json()
            tid = pdata["tenant"]["id"]
            act_token = pdata["activation_token"]
            assert len(act_token) >= 32
            assert pdata["company_admin"]["role"] == "company_admin" and pdata["company_admin"]["status"] == "pending"

            # Duplicate company name -> 409
            assert (await c.post("/v1/platform/tenants", headers=hp, json={"name": "NovaCorp", "admin_username": "other"})).status_code == 409

            # Verify raw activation token is NOT persisted in DB
            with connect(pg_db.migrator_url) as db:
                assert db.execute("SELECT count(*) FROM account_tokens WHERE digest=?", (act_token,)).fetchone()[0] == 0
                assert db.execute("SELECT digest FROM account_tokens WHERE tenant_id=?", (tid,)).fetchone()[0] == digest(act_token)

            # Pending Company Admin cannot authenticate via /v1/login yet
            assert (await c.post("/v1/login", json={"tenant": "NovaCorp", "username": "nova.owner", "password": "anything"})).status_code == 401

            # Complete activation -> user sets own password, account becomes active, replay fails
            act = await c.post("/v1/auth/activate-admin", json={"activation_token": act_token, "password": "NovaOwnerPass2026!"})
            assert act.status_code == 200
            ca_tok = act.json()["access_token"]
            ha = {"Authorization": f"Bearer {ca_tok}"}
            assert act.json()["role"] == "company_admin"
            assert (await c.post("/v1/auth/activate-admin", json={"activation_token": act_token, "password": "AnotherPass2026!"})).status_code == 400

            # Tenant credentials rejected on ALL /v1/platform/* endpoints
            for method, path_url, payload in (
                ("GET", "/v1/platform/me", None),
                ("GET", "/v1/platform/tenants", None),
                ("POST", "/v1/platform/tenants", {"name": "X", "admin_username": "x"}),
                ("GET", "/v1/platform/health", None),
                ("GET", "/v1/platform/llm/health", None),
                ("GET", "/v1/platform/audit", None),
            ):
                assert (await c.request(method, path_url, headers=ha, json=payload)).status_code == 401

            # Company Admin uploads a private doc -> System Owner health/listing NEVER exposes content/titles
            up = await c.post(
                "/v1/uploads",
                headers=ha | {"X-Filename": "secret-plan.txt", "Content-Type": "text/plain"},
                content=b"TopSecretMergerTerms-XYZ123",
            )
            assert up.status_code == 201
            p_tenants = (await c.get("/v1/platform/tenants", headers=hp)).json()
            assert len(p_tenants) == 1
            assert p_tenants[0]["document_count"] == 1 and p_tenants[0]["user_count"] == 1
            assert "TopSecretMergerTerms" not in json.dumps(p_tenants)
            assert "secret-plan.txt" not in json.dumps(p_tenants)

            p_health = (await c.get("/v1/platform/health", headers=hp)).json()
            assert "llm_providers" in p_health and p_health["metrics"]["total_documents"] == 1
            t_health = (await c.get("/v1/system/health", headers=ha)).json()
            assert t_health["tenant_id"] == tid and "llm_providers" not in t_health and "worker_heartbeat_age_s" not in t_health
            assert (await c.get("/v1/llm/health", headers=ha)).status_code == 404

            # Platform logout revokes platform session cleanly
            assert (await c.post("/v1/platform/logout", headers=hp)).status_code == 200
            assert (await c.get("/v1/platform/me", headers=hp)).status_code == 401

    asyncio.run(exercise())


def test_company_admin_restrictions_replacement_suspension_and_password_reset(pg_db):
    db_path = pg_db.url
    migrate(pg_db.migrator_url)
    bootstrap_platform_owner(pg_db.migrator_url, "sys.owner", hasher.hash("SystemOwnerPass2026!"))

    # Also test a zero-admin legacy tenant remains recoverable via System Owner replacement
    create_tenant(pg_db.migrator_url, "LegacyZeroAdmin")
    api = create_app(db_path)
    s = Settings()
    ing = Ingestion(db_path, OllamaEncoder(s), s, PgVectorIndex(s.dimension))

    async def exercise():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api), base_url="http://test") as c:
            p_tok = (await c.post("/v1/platform/login", json={"username": "sys.owner", "password": "SystemOwnerPass2026!"})).json()["access_token"]
            hp = {"Authorization": f"Bearer {p_tok}"}

            # Recover zero-admin legacy tenant by appointing Company Admin via platform replace endpoint
            tenants = (await c.get("/v1/platform/tenants", headers=hp)).json()
            legacy_id = [t["id"] for t in tenants if t["name"] == "LegacyZeroAdmin"][0]
            rec = await c.post(f"/v1/platform/tenants/{legacy_id}/company-admin/replace", headers=hp, json={"new_username": "legacy.owner"})
            assert rec.status_code == 200
            act_leg = await c.post("/v1/auth/activate-admin", json={"activation_token": rec.json()["activation_token"], "password": "LegacyOwnerPass2026!"})
            assert act_leg.status_code == 200 and act_leg.json()["role"] == "company_admin"

            # Provision fresh company BetaCo
            prov = (await c.post("/v1/platform/tenants", headers=hp, json={"name": "BetaCo", "admin_username": "beta.owner"})).json()
            tid = prov["tenant"]["id"]
            ca_id = prov["company_admin"]["id"]
            ca_tok = (await c.post("/v1/auth/activate-admin", json={"activation_token": prov["activation_token"], "password": "BetaOwnerPass2026!"})).json()["access_token"]
            ha = {"Authorization": f"Bearer {ca_tok}"}

            # Company Admin creates Member & Reader, blocked from creating/modifying Company Admin
            assert (await c.post("/v1/users", headers=ha, json={"username": "ca2", "password": "StrongPassword2026!", "role": "company_admin"})).status_code == 422
            m_res = await c.post("/v1/users", headers=ha, json={"username": "m.user", "password": "MemberPass2026!!", "role": "member"})
            assert m_res.status_code == 201
            mid = m_res.json()["id"]
            assert (await c.patch(f"/v1/users/{mid}", headers=ha, json={"role": "company_admin"})).status_code == 422
            assert (await c.patch(f"/v1/users/{ca_id}", headers=ha, json={"role": "member"})).status_code == 403
            assert (await c.patch(f"/v1/users/{ca_id}", headers=ha, json={"status": "disabled"})).status_code == 403
            assert (await c.delete(f"/v1/users/{ca_id}", headers=ha)).status_code == 403
            assert (await c.post(f"/v1/users/{ca_id}/reset-password", headers=ha)).status_code == 403

            # Password reset lifecycle for member: revokes session, forces change on old password OR completes via reset token
            m_tok = (await c.post("/v1/login", json={"tenant": "BetaCo", "username": "m.user", "password": "MemberPass2026!!"})).json()["access_token"]
            hm = {"Authorization": f"Bearer {m_tok}"}
            assert (await c.get("/v1/documents", headers=hm)).status_code == 200

            rst = await c.post(f"/v1/users/{mid}/reset-password", headers=ha, json={"expires_in_hours": 12})
            assert rst.status_code == 201
            reset_tok = rst.json()["reset_token"]
            assert (await c.get("/v1/documents", headers=hm)).status_code == 401  # revoked immediately!

            # If member logs in before redeeming token, must_change_password blocks workspace routes until /v1/me/password
            forced_login = await c.post("/v1/login", json={"tenant": "BetaCo", "username": "m.user", "password": "MemberPass2026!!"})
            assert forced_login.status_code == 200 and forced_login.json()["must_change_password"] is True
            hm_forced = {"Authorization": f"Bearer {forced_login.json()['access_token']}"}
            assert (await c.get("/v1/documents", headers=hm_forced)).status_code == 403

            # Complete reset via reset_token -> sets new password, clears must_change_password, revokes prior session, rejects replay
            comp_rst = await c.post("/v1/auth/reset-password", json={"reset_token": reset_tok, "new_password": "MemberNewPass2026!!"})
            assert comp_rst.status_code == 200
            hm2 = {"Authorization": f"Bearer {comp_rst.json()['access_token']}"}
            assert (await c.get("/v1/documents", headers=hm_forced)).status_code == 401
            assert (await c.get("/v1/documents", headers=hm2)).status_code == 200
            assert (await c.post("/v1/auth/reset-password", json={"reset_token": reset_tok, "new_password": "AnotherNewPass2026!!"})).status_code == 400

            # Enqueue job, suspend BetaCo -> verify sessions fail AND worker pauses queued job until reactivated
            inv = (await c.post("/v1/invites", headers=ha, json={"role": "reader"})).json()["invite_token"]
            job = (await c.post("/v1/jobs", headers=hm2 | {"X-Filename": "queued.txt", "Content-Type": "text/plain"}, content=b"Vacation policy is 25 days.")).json()

            assert (await c.patch(f"/v1/platform/tenants/{tid}/status", headers=hp, json={"status": "suspended"})).status_code == 200
            assert (await c.get("/v1/documents", headers=hm2)).status_code == 401
            assert (await c.post("/v1/login", json={"tenant": "BetaCo", "username": "m.user", "password": "MemberNewPass2026!!"})).status_code == 401
            assert (await c.post("/v1/invites/accept", json={"invite_token": inv, "username": "r.blocked", "password": "ReaderPass2026!!"})).status_code == 400
            assert process_one(db_path, ing) is False  # Worker skips suspended company's queued job!

            # Reactivate BetaCo -> queued job processes cleanly & login resumes
            assert (await c.patch(f"/v1/platform/tenants/{tid}/status", headers=hp, json={"status": "active"})).status_code == 200
            assert process_one(db_path, ing) is True
            relogin_m = (await c.post("/v1/login", json={"tenant": "BetaCo", "username": "m.user", "password": "MemberNewPass2026!!"})).json()["access_token"]
            assert (await c.get(f"/v1/jobs/{job['id']}", headers={"Authorization": f"Bearer {relogin_m}"})).json()["status"] == "completed"

            # Replace Company Admin: revokes sessions, demotes old admin to member, disables old admin, issues new activation
            rep = await c.post(f"/v1/platform/tenants/{tid}/company-admin/replace", headers=hp, json={"new_username": "beta.owner2"})
            assert rep.status_code == 200
            assert (await c.get("/v1/me", headers=ha)).status_code == 401
            assert (await c.post("/v1/login", json={"tenant": "BetaCo", "username": "beta.owner", "password": "BetaOwnerPass2026!"})).status_code == 401
            with connect(pg_db.migrator_url) as db:
                old_row = db.execute("SELECT role, status FROM accounts WHERE tenant_id=? AND id=?", (tid, ca_id)).fetchone()
            assert old_row["role"] == "member" and old_row["status"] == "disabled"

            act2 = await c.post("/v1/auth/activate-admin", json={"activation_token": rep.json()["activation_token"], "password": "BetaOwner2Pass2026!"})
            assert act2.status_code == 200

            # Delete company removes tenant, child accounts/jobs/docs, revokes sessions, preserves audit log
            assert (await c.delete(f"/v1/platform/tenants/{legacy_id}", headers=ha)).status_code == 401  # tenant token rejected
            assert (await c.delete(f"/v1/platform/tenants/{legacy_id}", headers=hp)).status_code == 200
            assert (await c.delete(f"/v1/platform/tenants/{legacy_id}", headers=hp)).status_code == 404
            remaining_names = [t["name"] for t in (await c.get("/v1/platform/tenants", headers=hp)).json()]
            assert "LegacyZeroAdmin" not in remaining_names

            audit_actions = [a["action"] for a in (await c.get("/v1/platform/audit", headers=hp)).json()]
            assert {"tenant_provisioned", "tenant_suspended", "tenant_activated", "company_admin_replaced", "company_admin_activated", "tenant_deleted"}.issubset(set(audit_actions))

    asyncio.run(exercise())
