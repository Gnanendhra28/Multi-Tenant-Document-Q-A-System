"""Phase 2 hardening & security regression tests (DEF-01 through DEF-07)."""
from __future__ import annotations

import os
from pathlib import Path
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
from uuid import uuid4

from fastapi.testclient import TestClient
from psycopg.errors import InsufficientPrivilege
import pytest

from app.auth import hasher
from app.cli import ensure_pg_runtime_role
from app.db import bootstrap_platform_owner, connect, create_tenant, digest, migrate
from app.embeddings import OllamaEncoder
from app.ingestion import Ingestion
from app.jobs import process_one, submit
from app.main import create_app
from app.postgres import engine
from app.retrieval import PgVectorIndex
from app.settings import Settings
from evaluation.typo_eval import run_benchmark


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


HAS_PG_BINARIES = all(_find_pg_bin(n) is not None for n in ("initdb", "pg_ctl", "createdb", "psql"))
ROOT = Path(__file__).resolve().parents[1]


# ---------------- DEF-01: Git Hygiene ----------------


def test_gitignore_excludes_caches_artifacts_and_preserves_templates():
    text = (ROOT / ".gitignore").read_text(encoding="utf-8")
    lines = {ln.strip() for ln in text.splitlines() if ln.strip() and not ln.startswith("#")}
    for required in (
        ".venv/",
        "__pycache__/",
        ".pytest_cache/",
        ".mypy_cache/",
        ".ruff_cache/",
        ".coverage",
        "coverage.xml",
        "htmlcov/",
        "frontend/node_modules/",
        "frontend/.next/",
        "frontend/out/",
        "frontend/tsconfig.tsbuildinfo",
        ".DS_Store",
        "*.sqlite",
        "*.sqlite3",
        "*.db",
        ".env",
        ".env.*",
        "!.env.example",
        "!.env.production.example",
    ):
        assert required in lines, f"Missing .gitignore rule: {required}"


# ---------------- DEF-02: Compose & Postgres Restricted Role ----------------


def test_compose_uses_restricted_runtime_role_and_separates_superuser_password():
    compose_text = (ROOT / "compose.yaml").read_text(encoding="utf-8")
    assert "QA_DB_USER:-qa_app" in compose_text
    assert "QA_DB_PASSWORD:?set a URL-safe runtime database password" in compose_text
    assert "alembic upgrade head && python -m app.cli ensure-runtime-role" in compose_text
    assert "QA_CONTEXTUAL_RETRIEVAL: ${QA_CONTEXTUAL_RETRIEVAL:-1}" in compose_text

    # x-app block (api & worker) must NOT reference POSTGRES_PASSWORD
    x_app_section = compose_text.split("services:", 1)[0]
    assert "POSTGRES_PASSWORD" not in x_app_section
    assert "postgresql+psycopg://${QA_DB_USER:-qa_app}:${QA_DB_PASSWORD" in x_app_section


def test_ensure_pg_runtime_role_rejects_privileged_or_invalid_roles():
    fake_url = "postgresql+psycopg://qa_migrator@127.0.0.1:5432/qa"
    for bad_role in ("qa", "postgres", "root", "superuser", "qa_migrator", "qa_runtime_role", "bad-role", "qa_app; DROP TABLE"):
        with pytest.raises(ValueError):
            ensure_pg_runtime_role(fake_url, bad_role, "StrongRuntimePass123!")
    with pytest.raises(ValueError):
        ensure_pg_runtime_role(fake_url, "qa_app", "")


@pytest.mark.skipif(not HAS_PG_BINARIES, reason="PostgreSQL 16 binaries not available")
def test_postgres_compose_runtime_role_provisioning_and_rls_enforcement(monkeypatch, mock_ollama_url):
    with tempfile.TemporaryDirectory() as tmp:
        pgdata = Path(tmp) / "pgdata"
        port = 55435
        env = os.environ | {"LC_ALL": "C"}
        subprocess.run([_pg_bin("initdb"), "-D", str(pgdata), "-U", "qa", "-A", "trust", "-E", "UTF8"], check=True, stdout=subprocess.DEVNULL, env=env)
        subprocess.run([_pg_bin("pg_ctl"), "-D", str(pgdata), "-o", f"-p {port} -k {tmp}", "-l", str(Path(tmp) / "pg.log"), "start"], check=True, env=env)
        try:
            subprocess.run([_pg_bin("createdb"), "-h", "127.0.0.1", "-p", str(port), "-U", "qa", "qa"], check=True)
            migrator_url = f"postgresql+psycopg://qa@127.0.0.1:{port}/qa"
            subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"], check=True, env=os.environ | {"QA_DATABASE_URL": migrator_url})

            runtime_pw = secrets.token_urlsafe(16)
            # Provision fresh role and verify idempotent re-run succeeds
            res1 = ensure_pg_runtime_role(migrator_url, "qa_app", runtime_pw)
            res2 = ensure_pg_runtime_role(migrator_url, "qa_app", runtime_pw)
            assert res1["role"] == "qa_app" and res1["superuser"] is False and res1["bypassrls"] is False
            assert res2["member_of_runtime_role"] is True

            runtime_url = f"postgresql+psycopg://qa_app:{runtime_pw}@127.0.0.1:{port}/qa"
            bootstrap_platform_owner(migrator_url, "root.owner", hasher.hash("PlatformOwnerPass2026!"))

            # Verify PG catalog attributes & table ownership directly
            with connect(migrator_url) as db:
                rinfo = db.execute(
                    """
                    SELECT rolsuper, rolbypassrls, rolcreatedb, rolcreaterole,
                           pg_has_role(rolname, 'qa_runtime_role', 'MEMBER')
                    FROM pg_roles WHERE rolname = 'qa_app'
                    """
                ).fetchone()
                assert tuple(rinfo) == (False, False, False, False, True)
                owners = db.execute(
                    "SELECT tablename, tableowner FROM pg_tables WHERE schemaname = 'public'"
                ).fetchall()
                assert all(row[1] != "qa_app" for row in owners)

            # Empty context fails closed for runtime role
            with connect(runtime_url) as db:
                assert db.execute("SELECT count(*) FROM tenants").fetchone()[0] == 0
                assert db.execute("SELECT count(*) FROM documents").fetchone()[0] == 0
            with pytest.raises(InsufficientPrivilege):
                with connect(runtime_url) as db:
                    db.execute("INSERT INTO documents(id, tenant_id, title) VALUES ('x', 'missing', 'bad')")

            # Full API + Worker operations using qa_app runtime role with cross-tenant isolation
            monkeypatch.setenv("QA_LLM_PROVIDER", "mock")
            monkeypatch.setenv("QA_PROVIDER", "ollama")
            monkeypatch.setenv("QA_OLLAMA_URL", mock_ollama_url)
            monkeypatch.setenv("QA_DIMENSION", "768")
            monkeypatch.setenv("QA_VECTOR_BACKEND", "pgvector")
            api = create_app(runtime_url)
            s = Settings(provider="ollama", ollama_url=mock_ollama_url, dimension=768, vector_backend="pgvector")
            ing = Ingestion(runtime_url, OllamaEncoder(s), s, PgVectorIndex(dimension=768))

            with TestClient(api) as client:
                ptok = client.post(
                    "/v1/platform/login",
                    json={"username": "root.owner", "password": "PlatformOwnerPass2026!"},
                ).json()["access_token"]
                hp = {"Authorization": f"Bearer {ptok}"}

                pa = client.post("/v1/platform/tenants", headers=hp, json={"name": "RoleAlpha", "admin_username": "a.admin"}).json()
                pb = client.post("/v1/platform/tenants", headers=hp, json={"name": "RoleBeta", "admin_username": "b.admin"}).json()
                ta, tb = pa["tenant"]["id"], pb["tenant"]["id"]
                tok_a = client.post("/v1/auth/activate-admin", json={"activation_token": pa["activation_token"], "password": "AlphaPass2026!"}).json()["access_token"]
                tok_b = client.post("/v1/auth/activate-admin", json={"activation_token": pb["activation_token"], "password": "BetaPass2026!"}).json()["access_token"]
                ha = {"Authorization": f"Bearer {tok_a}"}
                hb = {"Authorization": f"Bearer {tok_b}"}

                # Worker processes job as restricted qa_app role
                job = submit(runtime_url, ta, "alpha.txt", "text/plain", b"Alpha role test policy allows 14 leave days.")
                assert process_one(runtime_url, ing) is True
                assert client.get(f"/v1/jobs/{job['id']}", headers=ha).json()["status"] == "completed"

                # Tenant A can ask; Tenant B sees zero documents & abstains
                ans_a = client.post("/v1/ask", headers=ha, json={"question": "How many leave days?"}).json()
                assert ans_a["evidence_status"] == "supported" and "14" in ans_a["answer"]
                assert client.get("/v1/documents", headers=hb).json() == []
                ans_b = client.post("/v1/ask", headers=hb, json={"question": "How many leave days?"}).json()
                assert ans_b["insufficient_evidence"] is True

                # Direct cross-tenant insert from Tenant A into Tenant B blocked by Forced RLS
                with pytest.raises(InsufficientPrivilege):
                    with connect(runtime_url, tenant_id=ta) as db:
                        db.execute("INSERT INTO documents(id, tenant_id, title) VALUES ('cross', ?, 'bad')", (tb,))

                # Transaction-local context resets cleanly
                with connect(runtime_url) as db:
                    assert db.execute("SELECT current_setting('app.tenant_id', true)").fetchone()[0] == ""
            engine(runtime_url).dispose()
            engine(migrator_url).dispose()
        finally:
            subprocess.run([_pg_bin("pg_ctl"), "-D", str(pgdata), "stop", "-m", "immediate"], check=False, stdout=subprocess.DEVNULL)


# ---------------- DEF-03: CORS Allowed Methods & Origin Isolation ----------------


def test_cors_supports_required_methods_and_blocks_untrusted_origins(pg_db, monkeypatch):
    monkeypatch.setenv("QA_CORS_ORIGINS", "https://app.example.com, https://console.example.com")
    monkeypatch.setenv("QA_LLM_PROVIDER", "mock")
    db_path = pg_db.url
    migrate(pg_db.migrator_url)
    create_tenant(pg_db.migrator_url, "CorsCo")
    with connect(pg_db.migrator_url) as db:
        tid = db.execute("SELECT id FROM tenants WHERE name='CorsCo'").fetchone()[0]
        uid = str(uuid4())
        tok = secrets.token_urlsafe(32)
        db.execute(
            "INSERT INTO accounts(id, tenant_id, username, password_hash, role, status) VALUES (?, ?, 'admin', 'h', 'company_admin', 'active')",
            (uid, tid),
        )
        db.execute(
            "INSERT INTO sessions(digest, tenant_id, account_id, expires) VALUES (?, ?, ?, ?)",
            (digest(tok), tid, uid, int(time.time()) + 3600),
        )

    app = create_app(db_path)
    hdr = {"Authorization": f"Bearer {tok}"}
    allowed_origin = "https://app.example.com"
    evil_origin = "https://evil.example"

    with TestClient(app) as client:
        for method in ("POST", "PATCH", "DELETE"):
            preflight = client.options(
                "/documents/00000000-0000-0000-0000-000000000000",
                headers={
                    "Origin": allowed_origin,
                    "Access-Control-Request-Method": method,
                    "Access-Control-Request-Headers": "Authorization, Content-Type",
                },
            )
            assert preflight.status_code == 200
            assert preflight.headers.get("access-control-allow-origin") == allowed_origin
            assert preflight.headers.get("access-control-allow-credentials") != "true"
            allow_methods = {m.strip() for m in preflight.headers.get("access-control-allow-methods", "").split(",")}
            assert {"GET", "POST", "PATCH", "DELETE", "OPTIONS"}.issubset(allow_methods)

            rejected = client.options(
                "/documents/00000000-0000-0000-0000-000000000000",
                headers={
                    "Origin": evil_origin,
                    "Access-Control-Request-Method": method,
                },
            )
            assert rejected.status_code == 400
            assert "access-control-allow-origin" not in rejected.headers

        # Actual DELETE & GET with allowed vs untrusted origin
        up = client.post(
            "/v1/uploads",
            headers=hdr | {"X-Filename": "cors.txt", "Content-Type": "text/plain", "Origin": allowed_origin},
            content=b"CORS policy document body.",
        )
        assert up.status_code == 201
        assert up.headers.get("access-control-allow-origin") == allowed_origin
        doc_id = up.json()["document_id"]

        bad_get = client.get("/documents", headers=hdr | {"Origin": evil_origin})
        assert bad_get.status_code == 200
        assert "access-control-allow-origin" not in bad_get.headers

        del_res = client.delete(f"/documents/{doc_id}", headers=hdr | {"Origin": allowed_origin})
        assert del_res.status_code == 200
        assert del_res.headers.get("access-control-allow-origin") == allowed_origin


# ---------------- DEF-05: Deterministic Typo Evaluation ----------------


def test_typo_eval_produces_identical_metrics_across_runs():
    r1 = run_benchmark()
    r2 = run_benchmark()
    strip_ms = lambda d: {k: v for k, v in d.items() if not k.endswith("_ms")}
    assert strip_ms(r1["before"]) == strip_ms(r2["before"])
    assert strip_ms(r1["after"]) == strip_ms(r2["after"])
    assert r1["after"]["recall_at_5"] == 1.0
    assert r1["after"]["recall_at_5"] > r1["before"]["recall_at_5"]


# ---------------- DEF-06: POST /v1/documents Canonical Ingestion ----------------


def test_post_v1_documents_indexes_passages_prevents_duplicates_and_rolls_back(pg_db, monkeypatch):
    monkeypatch.setenv("QA_LLM_PROVIDER", "mock")
    db_path = pg_db.url
    migrate(pg_db.migrator_url)
    create_tenant(pg_db.migrator_url, "CanonicalCo")
    with connect(pg_db.migrator_url) as db:
        tid = db.execute("SELECT id FROM tenants WHERE name='CanonicalCo'").fetchone()[0]
        uid = str(uuid4())
        tok = secrets.token_urlsafe(32)
        db.execute(
            "INSERT INTO accounts(id, tenant_id, username, password_hash, role, status) VALUES (?, ?, 'member', 'h', 'member', 'active')",
            (uid, tid),
        )
        db.execute(
            "INSERT INTO sessions(digest, tenant_id, account_id, expires) VALUES (?, ?, ?, ?)",
            (digest(tok), tid, uid, int(time.time()) + 3600),
        )

    app = create_app(db_path)
    hdr = {"Authorization": f"Bearer {tok}"}

    with TestClient(app) as client:
        res = client.post(
            "/v1/documents",
            headers=hdr,
            json={"title": "Travel Guidelines", "text": "Corporate hotel nightly cap is 240 dollars."},
        )
        assert res.status_code == 201, res.text
        doc_id = res.json()["id"]
        assert res.json()["title"] == "Travel Guidelines"

        meta = client.get(f"/v1/documents/{doc_id}/metadata", headers=hdr)
        assert meta.status_code == 200
        assert meta.json()["status"] == "indexed"
        assert meta.json()["chunks"] >= 1

        # Immediately searchable & answerable without manual /index call
        hits = client.post("/v1/search", headers=hdr, json={"query": "hotel nightly cap", "method": "bm25"}).json()
        assert len(hits) >= 1 and hits[0]["document_id"] == doc_id

        ans = client.post("/query", headers=hdr, json={"question": "What is the corporate hotel nightly cap?"}).json()
        assert ans["status"] == "answered" and "240 dollars" in ans["answer"]

        # Duplicate payload returns 409 rather than duplicating unindexed entries
        dup = client.post(
            "/v1/documents",
            headers=hdr,
            json={"title": "Travel Guidelines Copy", "text": "Corporate hotel nightly cap is 240 dollars."},
        )
        assert dup.status_code == 409

    # Failed embedding on POST /v1/documents leaves ZERO orphaned document/chunk rows
    class _BrokenEnc:
        identity = "broken:1"

        def embed(self, texts):
            raise RuntimeError("embedding down")

    bad_app = create_app(db_path, provider=_BrokenEnc())
    with TestClient(bad_app) as bad_client:
        before_docs = len(bad_client.get("/documents", headers=hdr).json())
        fail = bad_client.post(
            "/v1/documents",
            headers=hdr,
            json={"title": "Should Rollback", "text": "Unique rollback failure payload 98765."},
        )
        assert fail.status_code == 503
        after_docs = len(bad_client.get("/documents", headers=hdr).json())
        assert after_docs == before_docs
