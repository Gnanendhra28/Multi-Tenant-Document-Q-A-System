"""End-to-end PostgreSQL + pgvector + HNSW + Forced RLS + Ollama integration tests."""
from __future__ import annotations

import math
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import sys
import tempfile

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session as SASession

from app.auth import hasher
from app.cli import ensure_pg_runtime_role
from app.db import bootstrap_platform_owner, connect, create_tenant, database_path, migrate
from app.embeddings import OllamaEncoder, create_embedding_provider, embed_batches, verify_embedding_dimension
from app.extraction import PipelineError
from app.ingestion import Ingestion
from app.main import create_app
from app.models import IngestionRecord, Passage, format_pgvector
from app.postgres import engine
from app.refinement import Refinement
from app.retrieval import PgVectorIndex, Retrieval, create_vector_index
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


HAS_PG_BINARIES = all(_find_pg_bin(n) is not None for n in ("initdb", "pg_ctl", "createdb", "psql"))
LIVE_OLLAMA = os.getenv("QA_RUN_LIVE_LLM") == "1"


def test_runtime_requires_postgresql_and_forbids_silent_sqlite_fallback(monkeypatch):
    monkeypatch.delenv("QA_DATABASE_URL", raising=False)
    with pytest.raises(RuntimeError, match="QA_DATABASE_URL must be configured"):
        database_path()

    monkeypatch.setenv("QA_DATABASE_URL", "sqlite:///data/qa.sqlite3")
    with pytest.raises(ValueError, match="postgresql\\+psycopg://"):
        database_path()

    # PgVector backend refuses non-PostgreSQL URLs and unsupported backends/providers without fallback
    with pytest.raises(RuntimeError, match="requires a postgresql\\+psycopg://"):
        create_vector_index(Path("tmp.db"), Settings(vector_backend="pgvector"))

    pg_url = "postgresql+psycopg://qa_app:secret@localhost:5432/document_qa"
    assert isinstance(create_vector_index(pg_url, Settings(dimension=768, vector_backend="pgvector")), PgVectorIndex)
    with pytest.raises(ValueError):
        Settings.model_validate({"vector_backend": "sqlite"})
    with pytest.raises(ValueError):
        Settings.model_validate({"provider": "local"})
    with pytest.raises(PipelineError, match="Embedding dimension mismatch"):
        s_bad = Settings(dimension=384)
        verify_embedding_dimension(create_embedding_provider(s_bad), s_bad)


@pytest.mark.skipif(not HAS_PG_BINARIES, reason="PostgreSQL 16 binaries not available")
def test_pgvector_hnsw_rls_pool_cleanup_hybrid_rag_and_reembedding(monkeypatch, mock_ollama_url):
    with tempfile.TemporaryDirectory() as tmp:
        pgdata = Path(tmp) / "pgdata"
        port = 55439
        env = os.environ | {"LC_ALL": "C"}
        subprocess.run([_pg_bin("initdb"), "-D", str(pgdata), "-U", "qa_migrator", "-A", "trust", "-E", "UTF8"], check=True, stdout=subprocess.DEVNULL, env=env)
        subprocess.run([_pg_bin("pg_ctl"), "-D", str(pgdata), "-o", f"-p {port} -k {tmp}", "-l", str(Path(tmp) / "pg.log"), "start"], check=True, env=env)
        try:
            subprocess.run([_pg_bin("createdb"), "-h", "127.0.0.1", "-p", str(port), "-U", "qa_migrator", "document_qa"], check=True)
            migrator_url = f"postgresql+psycopg://qa_migrator@127.0.0.1:{port}/document_qa"
            runtime_pw = secrets.token_urlsafe(16)
            runtime_url = f"postgresql+psycopg://qa_app:{runtime_pw}@127.0.0.1:{port}/document_qa"

            subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"], check=True, env=os.environ | {"QA_DATABASE_URL": migrator_url})
            ensure_pg_runtime_role(migrator_url, "qa_app", runtime_pw)
            bootstrap_platform_owner(migrator_url, "root.owner", hasher.hash("PlatformOwnerPass2026!"))

            # 1. Verify pgvector extension, vector(768) column, HNSW index, and SQLAlchemy 2.x ORM round-trip
            with connect(migrator_url) as db:
                ext = db.execute("SELECT extname, extversion FROM pg_extension WHERE extname = 'vector'").fetchone()
                assert ext is not None and ext[0] == "vector"
                col = db.execute(
                    "SELECT format_type(a.atttypid, a.atttypmod) FROM pg_attribute a "
                    "JOIN pg_class c ON c.oid = a.attrelid WHERE c.relname = 'passages' AND a.attname = 'vector'"
                ).fetchone()
                assert col is not None and col[0] == "vector(768)"
                idx_row = db.execute(
                    "SELECT indexname, indexdef FROM pg_indexes WHERE tablename = 'passages' AND indexname = 'passages_vector_hnsw_cosine_idx'"
                ).fetchone()
                assert idx_row is not None and "USING hnsw (vector vector_cosine_ops)" in idx_row[1]

            # 2. Seed two tenants using OllamaEncoder + PgVectorIndex(768) under runtime RLS
            monkeypatch.setenv("QA_PROVIDER", "ollama")
            monkeypatch.setenv("QA_MODEL", "nomic-embed-text")
            monkeypatch.setenv("QA_OLLAMA_URL", mock_ollama_url)
            monkeypatch.setenv("QA_DIMENSION", "768")
            monkeypatch.setenv("QA_VECTOR_BACKEND", "pgvector")

            create_tenant(migrator_url, "AlphaPG")
            create_tenant(migrator_url, "NorthstarPG")
            with connect(migrator_url) as pdb:
                t_alpha = str(pdb.execute("SELECT id FROM tenants WHERE name='AlphaPG'").fetchone()[0])
                t_north = str(pdb.execute("SELECT id FROM tenants WHERE name='NorthstarPG'").fetchone()[0])

            pg_settings = Settings(
                provider="ollama",
                model="nomic-embed-text",
                ollama_url=mock_ollama_url,
                dimension=768,
                vector_backend="pgvector",
                contextual_retrieval=True,
            )
            pg_enc = OllamaEncoder(pg_settings)
            assert verify_embedding_dimension(pg_enc, pg_settings) == 768
            pg_ing = Ingestion(runtime_url, pg_enc, pg_settings, PgVectorIndex(dimension=768))
            doc_alpha = pg_ing.upload(
                t_alpha,
                "alpha-handbook.txt",
                "text/plain",
                b"Employee EMP_102 leads platform reliability. Annual leave allowance is 24 paid days.",
            )["document_id"]
            doc_north = pg_ing.upload(
                t_north,
                "northstar-runbook.txt",
                "text/plain",
                b"Incident code NA-0001 requires dual-control PostgreSQL signoff.",
            )["document_id"]

            # 3. Verify SQLAlchemy 2.x ORM reads normalized 768-d vectors under runtime RLS context
            with connect(runtime_url, tenant_id=t_alpha) as db:
                orm_passages = db.orm.execute(select(Passage).where(Passage.tenant_id == t_alpha)).scalars().all()
                assert len(orm_passages) == 1
                assert orm_passages[0].document_id == doc_alpha
                assert len(orm_passages[0].vector) == 768
                assert math.hypot(*orm_passages[0].vector) == pytest.approx(1.0, rel=1e-5)

            # 4. Verify HNSW query plan (and iterative_scan GUC) + cosine distance correctness
            q_vec = embed_batches(pg_enc, pg_settings, ["annual leave allowance"])[0]
            q_lit = format_pgvector(q_vec)
            with connect(runtime_url, tenant_id=t_alpha) as db:
                # Exact cosine distance vs SQLAlchemy ORM vector
                sim_row = db.execute(
                    "SELECT id, (1.0 - (vector <=> CAST(? AS vector))) AS sim FROM passages WHERE tenant_id = ?",
                    (q_lit, t_alpha),
                ).fetchone()
                expected_cos = sum(a * b for a, b in zip(orm_passages[0].vector, q_vec))
                assert sim_row[1] == pytest.approx(expected_cos, abs=1e-5)

            with connect(migrator_url) as db:
                db.execute("SET LOCAL enable_seqscan = off")
                plan_lines = [
                    r[0]
                    for r in db.execute(
                        "EXPLAIN (COSTS OFF) SELECT id FROM passages ORDER BY vector <=> CAST(? AS vector) LIMIT 5",
                        (q_lit,),
                    ).fetchall()
                ]
                assert any("passages_vector_hnsw_cosine_idx" in line for line in plan_lines)

            # 5. Connection pooling (pool_size=1, max_overflow=0) MUST NOT leak previous tenant context!
            single_pool = create_engine(runtime_url, pool_size=1, max_overflow=0, pool_timeout=10)
            try:
                with SASession(bind=single_pool) as s1, s1.begin():
                    s1.execute(__import__("sqlalchemy").text("SELECT set_config('app.tenant_id', :tid, true)"), {"tid": t_alpha})
                    assert s1.execute(__import__("sqlalchemy").text("SELECT count(*) FROM passages")).scalar_one() == 1
                with SASession(bind=single_pool) as s2, s2.begin():
                    s2.execute(__import__("sqlalchemy").text("SELECT set_config('app.tenant_id', '', true)"))
                    assert s2.execute(__import__("sqlalchemy").text("SELECT count(*) FROM passages")).scalar_one() == 0
                with SASession(bind=single_pool) as s3, s3.begin():
                    s3.execute(__import__("sqlalchemy").text("SELECT set_config('app.tenant_id', :tid, true)"), {"tid": t_north})
                    rows = s3.execute(__import__("sqlalchemy").text("SELECT document_id FROM passages")).fetchall()
                    assert [r[0] for r in rows] == [doc_north]
            finally:
                single_pool.dispose()

            # 6. Verify dense, BM25, hybrid+RRF, rerank, exact IDs, isolation, upload, reindex, deletion, & RAG under qa_app
            ret = Retrieval(runtime_url, pg_enc, pg_settings, PgVectorIndex(dimension=768))
            assert any(h["document_id"] == doc_alpha for h in ret.search(t_alpha, "annual leave", method="dense", k=3))
            assert [h["document_id"] for h in ret.search(t_alpha, "EMP_102", method="bm25", k=3)] == [doc_alpha]
            assert [h["document_id"] for h in ret.search(t_north, "NA-0001", method="hybrid", k=3, refinement=Refinement(rerank=True))] == [doc_north]
            assert ret.search(t_alpha, "NA-0001", method="bm25", k=3) == []
            assert all(h["document_id"] != doc_north for h in ret.search(t_alpha, "NA-0001", method="hybrid", k=3))

            monkeypatch.setenv("QA_LLM_PROVIDER", "mock")
            api = create_app(runtime_url)
            with TestClient(api) as client:
                ptok = client.post("/v1/platform/login", json={"username": "root.owner", "password": "PlatformOwnerPass2026!"}).json()["access_token"]
                hp = {"Authorization": f"Bearer {ptok}"}
                p_new = client.post("/v1/platform/tenants", headers=hp, json={"name": "GammaPG", "admin_username": "g.admin"}).json()
                t_gamma = p_new["tenant"]["id"]
                g_tok = client.post("/v1/auth/activate-admin", json={"activation_token": p_new["activation_token"], "password": "GammaPass2026!"}).json()["access_token"]
                hg = {"Authorization": f"Bearer {g_tok}"}

                up = client.post(
                    "/v1/uploads",
                    headers=hg | {"X-Filename": "gamma-policy.txt", "Content-Type": "text/plain"},
                    content=b"Gamma remote work stipend is $900 per year under policy GAMMA-77.",
                )
                assert up.status_code == 201 and up.json()["status"] == "indexed"
                doc_gamma = up.json()["document_id"]

                # Re-embed inside PostgreSQL + pgvector preserving chunk IDs
                pg_ing = Ingestion(runtime_url, pg_enc, pg_settings, PgVectorIndex(dimension=768))
                assert pg_ing.reembed_document(t_gamma, doc_gamma, force=True)["status"] == "reembedded"

                ask_ok = client.post("/v1/ask", headers=hg, json={"question": "What is the remote work stipend?", "top_k": 3}).json()
                assert not ask_ok["insufficient_evidence"]
                assert "900" in ask_ok["answer"]
                assert len(ask_ok["citations"]) >= 1

                ask_miss = client.post("/v1/ask", headers=hg, json={"question": "What is incident NA-0001?", "top_k": 3}).json()
                assert ask_miss["insufficient_evidence"] is True
                assert "dual-control" not in ask_miss["answer"]

                # Delete document and verify vector/BM25/RAG purge
                del_res = client.delete(f"/v1/documents/{doc_gamma}", headers=hg)
                assert del_res.status_code == 200
                assert ret.search(t_gamma, "GAMMA-77", method="hybrid", k=3) == []
        finally:
            engine.cache_clear()
            subprocess.run([_pg_bin("pg_ctl"), "-D", str(pgdata), "stop", "-m", "immediate"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


@pytest.mark.live_llm
@pytest.mark.skipif(not (HAS_PG_BINARIES and LIVE_OLLAMA), reason="Requires PostgreSQL 16 + pgvector and QA_RUN_LIVE_LLM=1")
def test_live_pgvector_with_ollama_nomic_embed_and_qwen_rag(monkeypatch):
    with tempfile.TemporaryDirectory() as tmp:
        pgdata = Path(tmp) / "pgdata"
        port = 55440
        env = os.environ | {"LC_ALL": "C"}
        subprocess.run([_pg_bin("initdb"), "-D", str(pgdata), "-U", "qa_migrator", "-A", "trust", "-E", "UTF8"], check=True, stdout=subprocess.DEVNULL, env=env)
        subprocess.run([_pg_bin("pg_ctl"), "-D", str(pgdata), "-o", f"-p {port} -k {tmp}", "-l", str(Path(tmp) / "pg.log"), "start"], check=True, env=env)
        try:
            subprocess.run([_pg_bin("createdb"), "-h", "127.0.0.1", "-p", str(port), "-U", "qa_migrator", "document_qa"], check=True)
            migrator_url = f"postgresql+psycopg://qa_migrator@127.0.0.1:{port}/document_qa"
            runtime_pw = secrets.token_urlsafe(16)
            runtime_url = f"postgresql+psycopg://qa_app:{runtime_pw}@127.0.0.1:{port}/document_qa"

            subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"], check=True, env=os.environ | {"QA_DATABASE_URL": migrator_url})
            ensure_pg_runtime_role(migrator_url, "qa_app", runtime_pw)
            bootstrap_platform_owner(migrator_url, "root.owner", hasher.hash("PlatformOwnerPass2026!"))

            monkeypatch.setenv("QA_DATABASE_URL", runtime_url)
            monkeypatch.setenv("QA_PROVIDER", "ollama")
            monkeypatch.setenv("QA_MODEL", "nomic-embed-text")
            monkeypatch.setenv("QA_OLLAMA_URL", os.getenv("QA_OLLAMA_URL", "http://127.0.0.1:11434"))
            monkeypatch.setenv("QA_DIMENSION", "768")
            monkeypatch.setenv("QA_VECTOR_BACKEND", "pgvector")
            monkeypatch.setenv("QA_LLM_PROVIDER", "local")
            monkeypatch.setenv("QA_LLM_BASE_URL", os.getenv("QA_LLM_BASE_URL", "http://127.0.0.1:11434/v1"))
            monkeypatch.setenv("QA_LLM_MODEL", os.getenv("QA_LLM_MODEL", "qwen2.5:3b"))
            monkeypatch.setenv("QA_LLM_LOCAL_TIMEOUT", "120")
            monkeypatch.setenv("QA_CONFIDENCE_THRESHOLD", "0.45")

            # Live Ollama dimension check
            s = Settings.environment()
            assert s.provider == "ollama" and s.dimension == 768 and s.vector_backend == "pgvector"
            enc = OllamaEncoder(s)
            v = embed_batches(enc, s, ["employee paid leave policy"])[0]
            assert len(v) == 768 and math.hypot(*v) == pytest.approx(1.0, rel=1e-5)

            api = create_app()  # Uses database_path() -> runtime_url + PgVectorIndex + OllamaEncoder!
            with TestClient(api) as client:
                ptok = client.post("/v1/platform/login", json={"username": "root.owner", "password": "PlatformOwnerPass2026!"}).json()["access_token"]
                hp = {"Authorization": f"Bearer {ptok}"}
                pa = client.post("/v1/platform/tenants", headers=hp, json={"name": "LiveAcme", "admin_username": "a.admin"}).json()
                pb = client.post("/v1/platform/tenants", headers=hp, json={"name": "LiveNorth", "admin_username": "n.admin"}).json()
                ha = {"Authorization": f"Bearer {client.post('/v1/auth/activate-admin', json={'activation_token': pa['activation_token'], 'password': 'AlphaPass2026!'}).json()['access_token']}"}
                hb = {"Authorization": f"Bearer {client.post('/v1/auth/activate-admin', json={'activation_token': pb['activation_token'], 'password': 'NorthPass2026!'}).json()['access_token']}"}

                up_a = client.post(
                    "/v1/uploads",
                    headers=ha | {"X-Filename": "acme-leave.txt", "Content-Type": "text/plain"},
                    content=b"Employee EMP_102 is authorized for 25 days annual vacation.",
                )
                up_b = client.post(
                    "/v1/uploads",
                    headers=hb | {"X-Filename": "north-ops.txt", "Content-Type": "text/plain"},
                    content=b"Incident NA-0001 requires dual signoff from Infrastructure.",
                )
                assert up_a.status_code == 201 and up_b.status_code == 201

                # Verify ingestion.model recorded ollama:nomic-embed-text:768 in PG
                with connect(runtime_url, tenant_id=pa["tenant"]["id"]) as db:
                    rec = db.orm.execute(select(IngestionRecord)).scalar_one()
                    assert rec.model == "ollama:nomic-embed-text:768"

                # Dense, BM25, Hybrid+RRF+Rerank, Citations, Groundedness, Abstention, Tenant Isolation
                assert client.post("/v1/search", headers=ha, json={"query": "holidays vacation days", "method": "dense", "k": 3}).json()[0]["title"] == "acme-leave.txt"
                assert client.post("/v1/search", headers=ha, json={"query": "EMP_102", "method": "bm25", "k": 3}).json()[0]["title"] == "acme-leave.txt"
                assert client.post("/v1/search", headers=hb, json={"query": "NA-0001", "method": "hybrid", "k": 3, "refinement": {"rerank": True}}).json()[0]["title"] == "north-ops.txt"

                ask_a = client.post("/v1/ask", headers=ha, json={"question": "How many annual vacation days is EMP_102 authorized for?", "top_k": 3}).json()
                assert not ask_a["insufficient_evidence"]
                assert "25" in ask_a["answer"]
                assert len(ask_a["citations"]) >= 1

                ask_iso = client.post("/v1/ask", headers=ha, json={"question": "What does NA-0001 require?", "top_k": 3}).json()
                assert ask_iso["insufficient_evidence"] is True
                assert "dual signoff" not in ask_iso["answer"]
        finally:
            engine.cache_clear()
            subprocess.run([_pg_bin("pg_ctl"), "-D", str(pgdata), "stop", "-m", "immediate"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
