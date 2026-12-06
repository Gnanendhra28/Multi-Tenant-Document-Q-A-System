"""Comprehensive security tests for Account Auth, Invites, Tenant Key exchange/rotation, RBAC, and Rate Limiting."""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import time

import httpx

from app.auth import hasher
from app.db import connect, create_tenant, digest, migrate
from app.infrastructure import reset_auth_rate_limits
from app.main import create_app


import pytest


@pytest.fixture(autouse=True)
def _clean_auth_rate_limiter():
    reset_auth_rate_limits()
    yield
    reset_auth_rate_limits()


def _setup(tmp_path: Path):
    import secrets
    from uuid import uuid4
    reset_auth_rate_limits()
    db_path = tmp_path / "auth_sec.db"
    migrate(db_path)
    key_a = create_tenant(db_path, "AcmeSec")
    key_b = create_tenant(db_path, "BetaSec")
    tok_a = secrets.token_urlsafe(32)
    tok_b = secrets.token_urlsafe(32)
    with connect(db_path) as db:
        ta = db.execute("SELECT id FROM tenants WHERE name='AcmeSec'").fetchone()[0]
        tb = db.execute("SELECT id FROM tenants WHERE name='BetaSec'").fetchone()[0]
        uid_a, uid_b = str(uuid4()), str(uuid4())
        db.execute("INSERT INTO accounts(id, tenant_id, username, password_hash, role, status) VALUES (?, ?, 'owner_a', 'h', 'company_admin', 'active')", (uid_a, ta))
        db.execute("INSERT INTO accounts(id, tenant_id, username, password_hash, role, status) VALUES (?, ?, 'owner_b', 'h', 'company_admin', 'active')", (uid_b, tb))
        db.execute("INSERT INTO sessions(digest, tenant_id, account_id, expires) VALUES (?, ?, ?, ?)", (digest(tok_a), ta, uid_a, int(time.time()) + 3600))
        db.execute("INSERT INTO sessions(digest, tenant_id, account_id, expires) VALUES (?, ?, ?, ?)", (digest(tok_b), tb, uid_b, int(time.time()) + 3600))
    api = create_app(db_path)
    return db_path, tok_a, tok_b, key_a, key_b, api


def test_account_auth_non_enumeration_disabled_status_and_session_lifecycle(tmp_path, monkeypatch):
    monkeypatch.setenv("QA_AUTH_RATE_LIMIT", "50")
    db_path, tok_a, tok_b, _key_a, _key_b, api = _setup(tmp_path)

    async def exercise():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api), base_url="http://test") as c:
            ha = {"Authorization": f"Bearer {tok_a}"}
            hb = {"Authorization": f"Bearer {tok_b}"}

            created = await c.post(
                "/v1/users",
                headers=ha,
                json={"username": "alice.sec", "password": "strong-secret-password-1", "role": "member"},
            )
            assert created.status_code == 201
            uid = created.json()["id"]

            # Password stored strictly as Argon2id hash
            with connect(db_path) as db:
                stored_hash = db.execute("SELECT password_hash FROM accounts WHERE id=?", (uid,)).fetchone()[0]
            assert stored_hash.startswith("$argon2id$")
            assert hasher.verify(stored_hash, "strong-secret-password-1")

            # Correct login succeeds and stores only session SHA-256 digest
            ok = await c.post("/v1/login", json={"tenant": "AcmeSec", "username": "alice.sec", "password": "strong-secret-password-1"})
            assert ok.status_code == 200
            tok = ok.json()["access_token"]
            assert len(tok) >= 32
            with connect(db_path) as db:
                assert db.execute("SELECT digest FROM sessions WHERE digest=?", (digest(tok),)).fetchone() is not None
                assert db.execute("SELECT count(*) FROM sessions WHERE digest=?", (tok,)).fetchone()[0] == 0

            # Uniform non-enumerating errors across wrong password, unknown user, unknown tenant
            wrong_pw = await c.post("/v1/login", json={"tenant": "AcmeSec", "username": "alice.sec", "password": "wrong-password-123"})
            unknown_u = await c.post("/v1/login", json={"tenant": "AcmeSec", "username": "nobody.sec", "password": "wrong-password-123"})
            wrong_t = await c.post("/v1/login", json={"tenant": "BetaSec", "username": "alice.sec", "password": "strong-secret-password-1"})
            assert wrong_pw.status_code == unknown_u.status_code == wrong_t.status_code == 401
            assert wrong_pw.json() == unknown_u.json() == wrong_t.json() == {"detail": "Invalid credentials"}

            # Active session valid before disable
            assert (await c.get("/v1/me", headers={"Authorization": f"Bearer {tok}"})).status_code == 200

            # Disabling user revokes existing session immediately and blocks login with non-enumerating 401
            dis = await c.patch(f"/v1/users/{uid}", headers=ha, json={"status": "disabled"})
            assert dis.status_code == 200 and dis.json()["status"] == "disabled"
            assert (await c.get("/v1/me", headers={"Authorization": f"Bearer {tok}"})).status_code == 401
            disabled_login = await c.post("/v1/login", json={"tenant": "AcmeSec", "username": "alice.sec", "password": "strong-secret-password-1"})
            assert disabled_login.status_code == 401
            assert disabled_login.json() == unknown_u.json()

            # Cross-tenant user management rejected with 404
            assert (await c.patch(f"/v1/users/{uid}", headers=hb, json={"status": "active"})).status_code == 404

            # Re-enable allows fresh login and verifies logout revocation + expired session rejection
            assert (await c.patch(f"/v1/users/{uid}", headers=ha, json={"status": "active"})).status_code == 200
            fresh = await c.post("/v1/login", json={"tenant": "AcmeSec", "username": "alice.sec", "password": "strong-secret-password-1"})
            assert fresh.status_code == 200
            tok2 = fresh.json()["access_token"]
            assert (await c.post("/v1/logout", headers={"Authorization": f"Bearer {tok2}"})).status_code == 200
            assert (await c.get("/v1/me", headers={"Authorization": f"Bearer {tok2}"})).status_code == 401

            # Expired session rejected cleanly
            fresh2 = (await c.post("/v1/login", json={"tenant": "AcmeSec", "username": "alice.sec", "password": "strong-secret-password-1"})).json()["access_token"]
            with connect(db_path) as db:
                db.execute("UPDATE sessions SET expires=? WHERE digest=?", (int(time.time()) - 5, digest(fresh2)))
            assert (await c.get("/v1/me", headers={"Authorization": f"Bearer {fresh2}"})).status_code == 401

    asyncio.run(exercise())


def test_tenant_key_exchange_rotation_revocation_and_rbac(tmp_path, monkeypatch):
    monkeypatch.setenv("QA_AUTH_RATE_LIMIT", "50")
    db_path, tok_a, _tok_b, key_a, key_b, api = _setup(tmp_path)

    async def exercise():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api), base_url="http://test") as c:
            # By default (QA_ALLOW_TENANT_KEY_RECOVERY=0), both raw root key bearer & key exchange are rejected
            assert (await c.get("/v1/me", headers={"Authorization": f"Bearer {key_a}"})).status_code == 401
            assert (await c.post("/v1/auth/tenant-key", json={"tenant_key": key_a})).status_code == 403
            assert (await c.post("/v1/tenant-key/rotate", headers={"Authorization": f"Bearer {tok_a}"})).status_code == 403

            # Explicitly enable break-glass recovery mode
            monkeypatch.setenv("QA_ALLOW_TENANT_KEY_RECOVERY", "1")
            ha = {"Authorization": f"Bearer {key_a}"}

            # Only hash stored in tenants table
            with connect(db_path) as db:
                stored = db.execute("SELECT key_hash FROM tenants WHERE name='AcmeSec'").fetchone()[0]
            assert stored == digest(key_a) and stored != key_a

            # Invalid tenant key rejected cleanly
            bad_ex = await c.post("/v1/auth/tenant-key", json={"tenant_key": "invalid-tenant-key-material-123"})
            assert bad_ex.status_code == 401

            # Exchange yields revocable 1-hour session token (different from raw key_a)
            ex = await c.post("/v1/auth/tenant-key", json={"tenant_key": key_a})
            assert ex.status_code == 200
            ex_tok = ex.json()["access_token"]
            assert ex_tok != key_a
            assert ex.json()["tenant_name"] == "AcmeSec" and ex.json()["role"] == "company_admin"

            me = await c.get("/v1/me", headers={"Authorization": f"Bearer {ex_tok}"})
            assert me.status_code == 200 and me.json()["tenant_name"] == "AcmeSec" and me.json()["role"] == "company_admin"

            # Recovery usage recorded in audit logs
            with connect(db_path) as db:
                assert db.execute("SELECT count(*) FROM platform_audit_logs WHERE action='tenant_key_recovery_exchange'").fetchone()[0] >= 1

            # Exchanged key session cannot access BetaSec data
            assert (await c.post("/v1/documents", headers={"Authorization": f"Bearer {key_b}"}, json={"title": "B", "text": "Beta secret"})).status_code == 201
            docs_a = (await c.get("/v1/documents", headers={"Authorization": f"Bearer {ex_tok}"})).json()
            assert docs_a == []

            # Logout revokes exchanged tenant-key session WITHOUT invalidating key_a
            assert (await c.post("/v1/logout", headers={"Authorization": f"Bearer {ex_tok}"})).status_code == 200
            assert (await c.get("/v1/me", headers={"Authorization": f"Bearer {ex_tok}"})).status_code == 401
            assert (await c.get("/v1/me", headers=ha)).status_code == 200

            # Non-admin member cannot rotate tenant key
            assert (await c.post("/v1/users", headers=ha, json={"username": "m1", "password": "strong-member-pass-123", "role": "member"})).status_code == 201
            m_tok = (await c.post("/v1/login", json={"tenant": "AcmeSec", "username": "m1", "password": "strong-member-pass-123"})).json()["access_token"]
            assert (await c.post("/v1/tenant-key/rotate", headers={"Authorization": f"Bearer {m_tok}"})).status_code == 403

            # Admin key rotation invalidates BOTH old root key and active exchanged sessions
            ex2 = (await c.post("/v1/auth/tenant-key", json={"tenant_key": key_a})).json()["access_token"]
            rot = await c.post("/v1/tenant-key/rotate", headers=ha)
            assert rot.status_code == 200
            new_key = rot.json()["tenant_key"]
            assert new_key != key_a and len(new_key) >= 32
            assert (await c.get("/v1/me", headers=ha)).status_code == 401
            assert (await c.get("/v1/me", headers={"Authorization": f"Bearer {ex2}"})).status_code == 401
            assert (await c.post("/v1/auth/tenant-key", json={"tenant_key": key_a})).status_code == 401
            assert (await c.post("/v1/auth/tenant-key", json={"tenant_key": new_key})).status_code == 200

            # Turning recovery back off immediately invalidates even existing exchanged sessions
            monkeypatch.setenv("QA_ALLOW_TENANT_KEY_RECOVERY", "0")
            assert (await c.get("/v1/me", headers={"Authorization": f"Bearer {new_key}"})).status_code == 401

    asyncio.run(exercise())


def test_concurrent_invite_consumption_and_escalation_rejection(tmp_path, monkeypatch):
    monkeypatch.setenv("QA_AUTH_RATE_LIMIT", "50")
    db_path, tok_a, tok_b, _key_a, _key_b, api = _setup(tmp_path)

    async def setup_and_check_tampering():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api), base_url="http://test") as c:
            ha = {"Authorization": f"Bearer {tok_a}"}
            hb = {"Authorization": f"Bearer {tok_b}"}

            # Seed confidential BetaSec doc
            b_doc = (await c.post("/v1/documents", headers=hb, json={"title": "BetaOnly", "text": "Secret Beta"})).json()["id"]

            inv = (await c.post("/v1/invites", headers=ha, json={"role": "reader", "expires_in_hours": 24})).json()
            # Extra escalation fields rejected strictly (422)
            assert (
                await c.post(
                    "/v1/invites/accept",
                    json={"invite_token": inv["invite_token"], "username": "u1", "password": "strong-password-123", "role": "company_admin"},
                )
            ).status_code == 422
            assert (
                await c.post(
                    "/v1/invites/accept",
                    json={"invite_token": inv["invite_token"], "username": "u1", "password": "strong-password-123", "tenant_id": "other"},
                )
            ).status_code == 422
            # Weak password < 12 chars rejected (422)
            assert (
                await c.post(
                    "/v1/invites/accept",
                    json={"invite_token": inv["invite_token"], "username": "u1", "password": "short"},
                )
            ).status_code == 422
            return inv["invite_token"], b_doc

    token, beta_doc_id = asyncio.run(setup_and_check_tampering())

    # 5 concurrent threads racing to redeem the exact same invite token -> strictly 1 succeeds!
    def attempt_redeem(idx: int):
        async def call():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api), base_url="http://test") as c:
                return await c.post(
                    "/v1/invites/accept",
                    json={"invite_token": token, "username": f"racer.{idx}", "password": "race-strong-password-123"},
                )
        return asyncio.run(call())

    with ThreadPoolExecutor(max_workers=5) as pool:
        results = list(pool.map(attempt_redeem, range(5)))

    successes = [r for r in results if r.status_code == 201]
    failures = [r for r in results if r.status_code != 201]
    assert len(successes) == 1
    assert len(failures) == 4 and all(r.status_code == 400 for r in failures)

    winner = successes[0].json()
    assert winner["tenant_name"] == "AcmeSec" and winner["role"] == "reader"

    # Winner cannot escalate to BetaSec or admin routes
    async def verify_winner_scope():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api), base_url="http://test") as c:
            hw = {"Authorization": f"Bearer {winner['access_token']}"}
            assert (await c.get(f"/v1/documents/{beta_doc_id}", headers=hw)).status_code == 404
            assert (await c.get("/v1/users", headers=hw)).status_code == 403
            assert (await c.post("/v1/invites", headers=hw, json={"role": "member"})).status_code == 403

    asyncio.run(verify_winner_scope())


def test_auth_rate_limiting_blocks_brute_force(tmp_path, monkeypatch):
    monkeypatch.setenv("QA_AUTH_RATE_LIMIT", "3")
    monkeypatch.setenv("QA_ALLOW_TENANT_KEY_RECOVERY", "1")
    db_path, _tok_a, _tok_b, key_a, _key_b, api = _setup(tmp_path)

    async def exercise():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api), base_url="http://test") as c:
            for _ in range(3):
                r = await c.post("/v1/login", json={"tenant": "AcmeSec", "username": "nobody", "password": "bad-password-1"})
                assert r.status_code == 401
            blocked = await c.post("/v1/login", json={"tenant": "AcmeSec", "username": "nobody", "password": "bad-password-1"})
            assert blocked.status_code == 429
            assert "retry-after" in blocked.headers

            # Tenant-key brute force also triggers 429 cleanly
            for _ in range(3):
                r = await c.post("/v1/auth/tenant-key", json={"tenant_key": "wrong-key-material-00000"})
                assert r.status_code == 401
            blocked_key = await c.post("/v1/auth/tenant-key", json={"tenant_key": key_a})
            assert blocked_key.status_code == 429

    asyncio.run(exercise())
