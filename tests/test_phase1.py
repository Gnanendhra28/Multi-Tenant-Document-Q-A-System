import asyncio
import os
import subprocess
import sys
from uuid import uuid4

import httpx
import pytest
from psycopg.errors import ForeignKeyViolation

from app.db import connect, create_tenant, digest


def test_document_workflow(pg_db):
    from app.main import create_app

    async def exercise():
        api = create_app(pg_db.url)
        async with api.router.lifespan_context(api):
            from time import time as _now
            import secrets as _secrets

            keys = []
            for name in ("Acme", "Beta"):
                create_tenant(pg_db.migrator_url, name)
                tok = _secrets.token_urlsafe(32)
                uid = str(uuid4())
                with connect(pg_db.migrator_url) as db:
                    tid = db.execute("SELECT id FROM tenants WHERE name=?", (name,)).fetchone()[0]
                    db.execute(
                        "INSERT INTO accounts(id, tenant_id, username, password_hash, role, status) VALUES (?, ?, 'owner', 'h', 'company_admin', 'active')",
                        (uid, tid),
                    )
                    db.execute(
                        "INSERT INTO sessions(digest, tenant_id, account_id, expires) VALUES (?, ?, ?, ?)",
                        (digest(tok), tid, uid, int(_now()) + 3600),
                    )
                keys.append(tok)
            a, b = [{"Authorization": f"Bearer {key}"} for key in keys]
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api), base_url="http://test") as client:
                assert (await client.get("/health")).json() == {"status": "ok"}
                assert (await client.get("/health?verify_embeddings=true")).json()["embedding_dimension"] == 768
                docs = "/v1/documents"
                text = "Leave policy 📄\n" * 200
                body = {"title": "Handbook", "text": text}
                for headers in ({}, {"Authorization": "Bearer invalid"}):
                    assert (await client.post(docs, json=body, headers=headers)).status_code == 401
                saved = await client.post(docs, json=body, headers=a)
                assert saved.status_code == 201
                url = f"{docs}/{saved.json()['id']}"
                assert (await client.get(url, headers=a)).json()["text"] == text.strip()
                assert (await client.get(docs, headers=a)).json() == [saved.json()]
                assert (await client.get(docs, headers=b)).json() == []
                foreign = await client.get(url, headers=b)
                missing = await client.get(f"{docs}/{uuid4()}", headers=b)
                assert foreign.status_code == missing.status_code == 404
                assert foreign.json() == missing.json()
                for invalid in ({"text": " "}, {"title": ""}, {"tenant_id": "other"}, {"text": "x" * 500_001}):
                    response = await client.post(docs, json=body | invalid, headers=a)
                    assert response.status_code == 422
        api = create_app(pg_db.url)
        async with api.router.lifespan_context(api):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api), base_url="http://test") as client:
                assert (await client.get(url, headers=a)).json()["text"] == text.strip()

    asyncio.run(exercise())


def test_database_enforces_ownership_and_rollback(pg_db):
    for name in ("Acme", "Beta"):
        create_tenant(pg_db.migrator_url, name)
    with connect(pg_db.migrator_url) as db:
        a, b = [row[0] for row in db.execute("SELECT id FROM tenants ORDER BY name")]
    with pytest.raises(ForeignKeyViolation):
        with connect(pg_db.migrator_url) as db:
            db.execute("INSERT INTO documents(id, tenant_id, title) VALUES ('d', ?, 'Policy')", (a,))
            db.execute("INSERT INTO chunks VALUES (?, 'd', 0, 'sample')", (b,))
    with connect(pg_db.migrator_url) as db:
        assert db.execute("SELECT count(*) FROM documents").fetchone()[0] == 0


def test_provisioning_cli(pg_db):
    env = os.environ | {"QA_DATABASE_URL": pg_db.migrator_url}
    command = [sys.executable, "-m", "app.cli", "create-tenant", "Acme"]
    key = subprocess.run(command, check=True, env=env, capture_output=True, text=True).stdout.strip()
    assert len(key) >= 40
    duplicate = subprocess.run(command, env=env, capture_output=True, text=True)
    assert duplicate.returncode != 0 and not duplicate.stdout
    with connect(pg_db.migrator_url) as db:
        assert db.execute("SELECT key_hash FROM tenants").fetchone()[0] == digest(key)
