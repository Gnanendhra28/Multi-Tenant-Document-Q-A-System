import asyncio
import os
from time import time
from uuid import uuid4

import httpx
import pytest
from fastapi import HTTPException
from redis import ConnectionError

from app.db import connect, create_tenant, digest, migrate
from app.embeddings import OllamaEncoder
from app.ingestion import Ingestion
from app.infrastructure import limit, usage
from app.jobs import process_one
from app.main import create_app
from app.retrieval import PgVectorIndex
from app.settings import Settings


def test_accounts_worker_and_isolation(pg_db):
    import secrets
    from app.auth import hasher
    migrator = pg_db.migrator_url
    path = pg_db.url
    migrate(migrator)
    names = [str(uuid4()), str(uuid4())]
    tokens = []
    for idx, n in enumerate(names):
        create_tenant(migrator, n)
        uid = str(uuid4())
        tok = secrets.token_urlsafe(32)
        with connect(migrator) as db:
            tid = db.execute("SELECT id FROM tenants WHERE name=?", (n,)).fetchone()[0]
            db.execute("INSERT INTO accounts(id, tenant_id, username, password_hash, role, status) VALUES (?, ?, 'company_admin', ?, 'company_admin', 'active')", (uid, tid, hasher.hash("example-passphrase-12345")))
            if idx == 1:
                db.execute("INSERT INTO sessions(digest, tenant_id, account_id, expires) VALUES (?, ?, ?, ?)", (digest(tok), tid, uid, int(time()) + 3600))
        tokens.append(tok)
    other = {"Authorization": "Bearer " + tokens[1]}
    app = create_app(path)
    settings = Settings()
    ingestion = Ingestion(path, OllamaEncoder(settings), settings, PgVectorIndex(settings.dimension))

    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url="http://test") as c:
            admin_login = {"tenant": names[0], "username": "company_admin", "password": "example-passphrase-12345"}
            admin_tok = (await c.post("/v1/login", json=admin_login)).json()["access_token"]
            admin = {"Authorization": "Bearer " + admin_tok}
            # Creating another company_admin or admin via /v1/users is rejected
            assert (await c.post("/v1/users", headers=admin, json={"role": "company_admin", "username": "ca2", "password": "example-passphrase-12345"})).status_code == 422
            assert (await c.post("/v1/users", headers=admin, json={"role": "admin", "username": "ca2", "password": "example-passphrase-12345"})).status_code == 422

            for role in ("company_admin","member","reader"):
                body = {"role":role,"username":role,"password":"example-passphrase-12345"}
                if role != "company_admin":
                    assert (await c.post("/v1/users",headers=admin,json=body | {"password":"abc"})).status_code == 422
                    assert (await c.post("/v1/users",headers=admin,json=body)).status_code == 201
                login = {"tenant":names[0],"username":role,"password":body["password"]}
                assert (await c.post("/v1/login",json=login | {"password":"wrong"})).status_code == 401
                token = (await c.post("/v1/login",json=login)).json()["access_token"]
                headers = {"Authorization":"Bearer "+token}
                assert (await c.get("/v1/usage",headers=headers)).status_code == (200 if role=="company_admin" else 403)
                assert (await c.post("/v1/users",headers=headers,json={"role":"member","username":"company_admin","password":body["password"]})).status_code == (409 if role=="company_admin" else 403)
                assert (await c.get("/v1/documents",headers=headers)).status_code == 200
                submit = await c.post("/v1/jobs",headers=headers | {"Content-Type":"text/plain","X-Filename":"leave.txt"},content=b"Annual leave is 20 days.")
                if role=="reader":
                    assert submit.status_code == 403
                    assert (await c.post("/v1/documents",headers=headers,json={"title":"x","text":"test"})).status_code == 403
                else:
                    assert submit.status_code == 202
                    job = "/v1/jobs/"+submit.json()["id"]
                    if role=="company_admin":
                        assert process_one(path,ingestion)
                    result = (await c.get(job,headers=headers)).json()
                    assert result["status"]=="completed"
                    assert (await c.get(job,headers=other)).status_code == 404
                ans = await c.post("/v1/ask",headers=headers,json={"question":"Annual leave days?"})
                assert ans.json()["answer"] == "Annual leave is 20 days. [1]"
                if role=="member":
                    with connect(migrator) as db:
                        db.execute("UPDATE sessions SET expires=? WHERE digest=?",(int(time())-1,digest(token)))
                else:
                    assert (await c.post("/v1/logout",headers=headers)).status_code == 200
                assert (await c.get("/v1/documents",headers=headers)).status_code == 401
            assert (await c.get("/v1/documents",headers={"Authorization":"Bearer tampered"})).status_code == 401
    asyncio.run(run())


def test_cache_and_rate_failure(pg_db, monkeypatch):
    class Cache(dict):
        def setex(self,key,ttl,value):
            self[key]=value
        def eval(self,*args):
            raise ConnectionError()
    cache = Cache(initial="1")
    monkeypatch.setattr("app.infrastructure.client",lambda:cache)
    migrate(pg_db.migrator_url)
    for tenant in ("alpha","beta"):
        usage(pg_db.url, tenant)
        assert any(key.startswith("qa:usage:"+tenant+":") for key in cache)
    with pytest.raises(HTTPException) as error:
        limit("alpha","member")
    assert error.value.status_code == 503


def test_job_crash_recovery_and_failure(pg_db):
    from app.jobs import submit
    migrate(pg_db.migrator_url)
    create_tenant(pg_db.migrator_url, "O'Brien")
    with connect(pg_db.migrator_url) as db:
        tenant = db.execute("SELECT id FROM tenants WHERE name=?", ("O'Brien",)).fetchone()[0]
    settings = Settings()
    ingest = Ingestion(pg_db.url, OllamaEncoder(settings), settings, PgVectorIndex(settings.dimension))
    data = b"Policy 123."
    job = submit(pg_db.url, tenant, "p.txt", "text/plain", data)
    doc = ingest.upload(tenant, "p.txt", "text/plain", data)
    with connect(pg_db.url, tenant_id=tenant) as db:
        db.execute("UPDATE jobs SET status='processing',attempts=1,lease=0 WHERE tenant_id=? AND id=?", (tenant, job["id"]))
    assert process_one(pg_db.url, ingest)
    bad = submit(pg_db.url, tenant, "bad.txt", "text/plain", b" ")
    assert process_one(pg_db.url, ingest)
    with connect(pg_db.url, tenant_id=tenant) as db:
        assert tuple(db.execute("SELECT status,payload,document_id FROM jobs WHERE tenant_id=? AND id=?", (tenant, job["id"])).fetchone()) == ("completed", None, doc["document_id"])
        assert tuple(db.execute("SELECT status,payload FROM jobs WHERE tenant_id=? AND id=?", (tenant, bad["id"])).fetchone()) == ("failed", None)
    assert not process_one(pg_db.url, ingest)
