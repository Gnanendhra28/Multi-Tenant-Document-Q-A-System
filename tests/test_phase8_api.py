import asyncio

import httpx

from app.confidence import detect_conflict
from app.db import connect, create_tenant, migrate
from app.main import create_app


def test_phase8_frontend_support_endpoints_and_rbac(pg_db):
    import secrets
    import time
    from uuid import uuid4
    from app.db import digest
    migrate(pg_db.migrator_url)
    tokens = []
    for name in ("Acme", "Beta"):
        create_tenant(pg_db.migrator_url, name)
        tok = secrets.token_urlsafe(32)
        uid = str(uuid4())
        with connect(pg_db.migrator_url) as db:
            tid = db.execute("SELECT id FROM tenants WHERE name=?", (name,)).fetchone()[0]
            db.execute("INSERT INTO accounts(id, tenant_id, username, password_hash, role, status) VALUES (?, ?, 'owner', 'h', 'company_admin', 'active')", (uid, tid))
            db.execute("INSERT INTO sessions(digest, tenant_id, account_id, expires) VALUES (?, ?, ?, ?)", (digest(tok), tid, uid, int(time.time()) + 3600))
        tokens.append(tok)
    api = create_app(pg_db.url)

    async def exercise():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api), base_url="http://test") as c:
            ha = {"Authorization": f"Bearer {tokens[0]}"}
            hb = {"Authorization": f"Bearer {tokens[1]}"}

            # Company Admin -> /v1/me returns company_admin
            me_admin = await c.get("/v1/me", headers=ha)
            assert me_admin.status_code == 200
            assert me_admin.json()["tenant_name"] == "Acme"
            assert me_admin.json()["role"] == "company_admin"

            # Create member user & verify RBAC on endpoints
            u = await c.post("/v1/users", headers=ha, json={"username": "member1", "password": "strong-member-pass-123", "role": "member"})
            assert u.status_code == 201
            uid = u.json()["id"]
            tok = (await c.post("/v1/login", json={"tenant": "Acme", "username": "member1", "password": "strong-member-pass-123"})).json()["access_token"]
            hm = {"Authorization": f"Bearer {tok}"}

            me_member = (await c.get("/v1/me", headers=hm)).json()
            assert me_member["username"] == "member1" and me_member["role"] == "member"

            # Member cannot list/update/revoke users or view tenant system health
            assert (await c.get("/v1/users", headers=hm)).status_code == 403
            assert (await c.patch(f"/v1/users/{uid}", headers=hm, json={"role": "reader"})).status_code == 403
            assert (await c.delete(f"/v1/users/{uid}", headers=hm)).status_code == 403
            assert (await c.get("/v1/system/health", headers=hm)).status_code == 403

            # Company Admin cannot promote member to company_admin or admin
            assert (await c.patch(f"/v1/users/{uid}", headers=ha, json={"role": "company_admin"})).status_code == 422
            assert (await c.patch(f"/v1/users/{uid}", headers=ha, json={"role": "admin"})).status_code == 422

            # Company Admin lists users, updates member->reader, inspects tenant-scoped system health
            users_a = (await c.get("/v1/users", headers=ha)).json()
            assert len(users_a) == 2
            assert (await c.get("/v1/users", headers=hb)).json()[0]["username"] == "owner"

            assert (await c.patch(f"/v1/users/{uid}", headers=ha, json={"role": "reader"})).json()["role"] == "reader"
            assert (await c.patch(f"/v1/users/{uid}", headers=hb, json={"role": "reader"})).status_code == 404

            job = (await c.post("/v1/jobs", headers=ha | {"X-Filename": "note.txt", "Content-Type": "text/plain"}, content=b"Hello world")).json()
            jobs_a = (await c.get("/v1/jobs", headers=ha)).json()
            assert len(jobs_a) == 1 and jobs_a[0]["id"] == job["id"]
            assert (await c.get("/v1/jobs", headers=hb)).json() == []

            sys_h = (await c.get("/v1/system/health", headers=ha)).json()
            assert sys_h["status"] == "healthy" and sys_h["jobs"]["pending"] == 1
            assert "llm_providers" not in sys_h and "worker_heartbeat_age_s" not in sys_h

            assert (await c.delete(f"/v1/users/{uid}", headers=ha)).status_code == 200
            assert len((await c.get("/v1/users", headers=ha)).json()) == 1

    asyncio.run(exercise())


def test_multipage_header_does_not_trigger_false_conflict():
    hits = [
        {"chunk_id": "p1", "content": "Page 1: Enterprise annual leave policy grants 20 days vacation."},
        {"chunk_id": "p2", "content": "Page 2: Enterprise annual leave policy grants 20 days vacation."},
    ]
    assert detect_conflict(hits, "How many annual leave days?") is False
