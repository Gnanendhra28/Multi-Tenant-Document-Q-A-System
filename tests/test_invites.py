import asyncio
import time
from pathlib import Path
import tempfile

import httpx

from app.db import connect, create_tenant, digest, migrate
from app.main import create_app


def test_admin_invites_rbac_single_use_and_isolation():
    import secrets
    from uuid import uuid4
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "qa.sqlite3"
        migrate(db_path)
        tokens = []
        for name in ("Acme", "Beta"):
            create_tenant(db_path, name)
            tok = secrets.token_urlsafe(32)
            uid = str(uuid4())
            with connect(db_path) as db:
                tid = db.execute("SELECT id FROM tenants WHERE name=?", (name,)).fetchone()[0]
                db.execute("INSERT INTO accounts(id, tenant_id, username, password_hash, role, status) VALUES (?, ?, 'owner', 'h', 'company_admin', 'active')", (uid, tid))
                db.execute("INSERT INTO sessions(digest, tenant_id, account_id, expires) VALUES (?, ?, ?, ?)", (digest(tok), tid, uid, int(time.time()) + 3600))
            tokens.append(tok)
        api = create_app(db_path)

        async def run():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api), base_url="http://test") as c:
                ha = {"Authorization": "Bearer " + tokens[0]}
                hb = {"Authorization": "Bearer " + tokens[1]}

                # Create member and verify RBAC blocks non-admin invite management
                assert (await c.post("/v1/users", headers=ha, json={"username": "m1", "password": "strong-password-123", "role": "member"})).status_code == 201
                m_tok = (await c.post("/v1/login", json={"tenant": "Acme", "username": "m1", "password": "strong-password-123"})).json()["access_token"]
                hm = {"Authorization": "Bearer " + m_tok}
                assert (await c.post("/v1/invites", headers=hm, json={"role": "reader"})).status_code == 403
                assert (await c.get("/v1/invites", headers=hm)).status_code == 403

                # Company Admin cannot create an admin / company_admin invite via schema
                assert (await c.post("/v1/invites", headers=ha, json={"role": "admin"})).status_code == 422
                assert (await c.post("/v1/invites", headers=ha, json={"role": "company_admin"})).status_code == 422

                # Admin creates valid single-use reader invite
                created = await c.post("/v1/invites", headers=ha, json={"role": "reader", "expires_in_hours": 24})
                assert created.status_code == 201
                inv = created.json()
                assert len(inv["invite_token"]) >= 32
                assert inv["role"] == "reader"

                # Cross-tenant isolation on listing & revoking
                assert (await c.get("/v1/invites", headers=hb)).json() == []
                assert (await c.delete(f"/v1/invites/{inv['id']}", headers=hb)).status_code == 404
                assert len((await c.get("/v1/invites", headers=ha)).json()) == 1

                # Username collision does not consume invite token
                collided = await c.post(
                    "/v1/invites/accept",
                    json={"invite_token": inv["invite_token"], "username": "m1", "password": "new-strong-password-1"},
                )
                assert collided.status_code == 409

                # Accepting with unique username creates account, consumes invite, and issues session
                accepted = await c.post(
                    "/v1/invites/accept",
                    json={"invite_token": inv["invite_token"], "username": "invited.reader", "password": "new-strong-password-1"},
                )
                assert accepted.status_code == 201
                acc_body = accepted.json()
                assert acc_body["tenant_name"] == "Acme"
                assert acc_body["role"] == "reader"
                me = await c.get("/v1/me", headers={"Authorization": "Bearer " + acc_body["access_token"]})
                assert me.status_code == 200
                assert me.json()["username"] == "invited.reader"
                assert me.json()["role"] == "reader"

                # Reusing consumed invite is rejected
                reused = await c.post(
                    "/v1/invites/accept",
                    json={"invite_token": inv["invite_token"], "username": "another.user", "password": "new-strong-password-2"},
                )
                assert reused.status_code == 400

                # New user can also log in later with password
                relogin = await c.post(
                    "/v1/login",
                    json={"tenant": "Acme", "username": "invited.reader", "password": "new-strong-password-1"},
                )
                assert relogin.status_code == 200

                # Revoked or expired invite is rejected
                inv2 = (await c.post("/v1/invites", headers=ha, json={"role": "member"})).json()
                assert (await c.delete(f"/v1/invites/{inv2['id']}", headers=ha)).status_code == 200
                assert (
                    await c.post(
                        "/v1/invites/accept",
                        json={"invite_token": inv2["invite_token"], "username": "revoked.user", "password": "new-strong-password-3"},
                    )
                ).status_code == 400

                inv3 = (await c.post("/v1/invites", headers=ha, json={"role": "member"})).json()
                with connect(db_path) as db:
                    db.execute("UPDATE invites SET expires=? WHERE id=?", (int(time.time()) - 10, inv3["id"]))
                assert (
                    await c.post(
                        "/v1/invites/accept",
                        json={"invite_token": inv3["invite_token"], "username": "expired.user", "password": "new-strong-password-4"},
                    )
                ).status_code == 400

        asyncio.run(run())
