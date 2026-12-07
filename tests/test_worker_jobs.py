"""Comprehensive backend tests for background ingestion worker lifecycle, locking, retries, lease recovery, and isolation."""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
import logging
import os
import signal
import subprocess
import sys
import threading
import time

import httpx
import psycopg
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from app.db import connect, create_tenant, migrate
from app.embeddings import OllamaEncoder
from app.extraction import PipelineError
from app.ingestion import Ingestion
from app.jobs import process_one, run_worker, submit
from app.main import create_app
from app.retrieval import PgVectorIndex
from app.settings import Settings


def _make_pdf(text: str) -> bytes:
    writer = PdfWriter()
    page = writer.add_blank_page(612, 792)
    font = DictionaryObject({
        NameObject("/Type"): NameObject("/Font"),
        NameObject("/Subtype"): NameObject("/Type1"),
        NameObject("/BaseFont"): NameObject("/Helvetica"),
    })
    page[NameObject("/Resources")] = DictionaryObject({NameObject("/Font"): DictionaryObject({NameObject("/F"): font})})
    stream = DecodedStreamObject()
    stream.set_data(f"BT /F 12 Tf 48 720 Td ({text}) Tj ET".encode("latin-1"))
    page[NameObject("/Contents")] = writer._add_object(stream)
    buf = BytesIO()
    writer.write(buf)
    return buf.getvalue()


def test_worker_processes_pdf_txt_transitions_attempts_and_isolation(pg_db, caplog):
    import secrets
    from uuid import uuid4
    from app.db import digest
    caplog.set_level(logging.INFO, logger="uvicorn.error.phase2")
    db_path = pg_db.url
    migrator = pg_db.migrator_url
    migrate(migrator)
    tokens = []
    for name in ("WorkerAlpha", "WorkerBeta"):
        create_tenant(migrator, name)
        tok = secrets.token_urlsafe(32)
        uid = str(uuid4())
        with connect(migrator) as db:
            tid = db.execute("SELECT id FROM tenants WHERE name=?", (name,)).fetchone()[0]
            db.execute("INSERT INTO accounts(id, tenant_id, username, password_hash, role, status) VALUES (?, ?, 'owner', 'h', 'company_admin', 'active')", (uid, tid))
            db.execute("INSERT INTO sessions(digest, tenant_id, account_id, expires) VALUES (?, ?, ?, ?)", (digest(tok), tid, uid, int(time.time()) + 3600))
        tokens.append(tok)
    key_a, key_b = tokens
    api = create_app(db_path)
    settings = Settings(chunk_size=500, overlap=50, contextual_retrieval=True)
    ing = Ingestion(db_path, OllamaEncoder(settings), settings, PgVectorIndex(settings.dimension))

    seen_processing_states: list[tuple[str, int]] = []
    orig_upload = ing.upload

    def spy_upload(tenant, filename, mime, data):
        with connect(db_path, tenant_id=tenant) as db:
            row = db.execute("SELECT status, attempts FROM jobs WHERE tenant_id=? AND filename=?", (tenant, filename)).fetchone()
            seen_processing_states.append((row["status"], int(row["attempts"])))
        return orig_upload(tenant, filename, mime, data)

    ing.upload = spy_upload  # type: ignore[method-assign]

    async def exercise():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api), base_url="http://test") as c:
            ha = {"Authorization": f"Bearer {key_a}"}
            hb = {"Authorization": f"Bearer {key_b}"}

            pdf_bytes = _make_pdf("WorkerAlpha annual budget reserve is 42000 dollars.")
            r_pdf = await c.post("/v1/jobs", headers=ha | {"X-Filename": "budget.pdf", "Content-Type": "application/pdf"}, content=pdf_bytes)
            assert r_pdf.status_code == 202 and r_pdf.json()["status"] == "pending"
            pdf_job_id = r_pdf.json()["id"]

            r_txt = await c.post(
                "/v1/jobs",
                headers=ha | {"X-Filename": "notes.txt", "Content-Type": "text/plain"},
                content=b"WorkerAlpha notice period is 14 calendar days.",
            )
            assert r_txt.status_code == 202 and r_txt.json()["status"] == "pending"
            txt_job_id = r_txt.json()["id"]

            # Drain both queued jobs sequentially using run_worker bounded by queue completion
            processed = 0
            while process_one(db_path, ing):
                processed += 1
            assert processed == 2
            assert seen_processing_states == [("processing", 1), ("processing", 1)]

            j_pdf = (await c.get(f"/v1/jobs/{pdf_job_id}", headers=ha)).json()
            j_txt = (await c.get(f"/v1/jobs/{txt_job_id}", headers=ha)).json()
            assert j_pdf["status"] == "completed" and j_pdf["attempts"] == 1 and j_pdf["document_id"]
            assert j_txt["status"] == "completed" and j_txt["attempts"] == 1 and j_txt["document_id"]

            # Search/Ask inside Tenant A finds indexed content; Tenant B remains isolated
            ask_a = (await c.post("/v1/ask", headers=ha, json={"question": "What is the WorkerAlpha notice period?"})).json()
            assert "14 calendar days" in ask_a["answer"]
            assert (await c.get(f"/v1/jobs/{pdf_job_id}", headers=hb)).status_code == 404
            assert (await c.get(f"/v1/documents/{j_pdf['document_id']}", headers=hb)).status_code == 404
            ask_b = (await c.post("/v1/ask", headers=hb, json={"question": "What is WorkerAlpha annual budget reserve?"})).json()
            assert ask_b["insufficient_evidence"] is True

    asyncio.run(exercise())
    assert "job_claimed" in caplog.text
    assert "job_processing_started" in caplog.text
    assert "job_completed" in caplog.text
    # Ensure secret document contents never leak into logs
    assert "42000 dollars" not in caplog.text


def test_worker_retry_policy_permanent_failure_lease_recovery_and_dedup_race(pg_db, caplog):
    caplog.set_level(logging.INFO, logger="uvicorn.error.phase2")
    db_path = pg_db.url
    migrate(pg_db.migrator_url)
    create_tenant(pg_db.migrator_url, "RetryTenant")
    with connect(pg_db.migrator_url) as db:
        tid = db.execute("SELECT id FROM tenants WHERE name='RetryTenant'").fetchone()[0]

    settings = Settings()
    ing = Ingestion(db_path, OllamaEncoder(settings), settings, PgVectorIndex(settings.dimension))

    # 1. Transient failure retries up to 3 attempts, then terminates as failed
    flaky = submit(db_path, tid, "flaky.txt", "text/plain", b"Transient payload content.")
    calls = {"n": 0}

    def fail_twice(tenant, filename, mime, data):
        calls["n"] += 1
        raise RuntimeError("transient encoder failure")

    ing_fail = Ingestion(db_path, OllamaEncoder(settings), settings, PgVectorIndex(settings.dimension))
    ing_fail.upload = fail_twice  # type: ignore[method-assign]

    assert process_one(db_path, ing_fail)
    with connect(db_path, tenant_id=tid) as db:
        s1 = dict(db.execute("SELECT status, attempts, failure, length(payload) AS plen FROM jobs WHERE id=?", (flaky["id"],)).fetchone())
    assert s1["status"] == "pending" and s1["attempts"] == 1 and s1["failure"] == "[PROCESSING_FAILED] Processing error" and s1["plen"] > 0

    assert process_one(db_path, ing_fail)
    with connect(db_path, tenant_id=tid) as db:
        s2 = dict(db.execute("SELECT status, attempts, failure, length(payload) AS plen FROM jobs WHERE id=?", (flaky["id"],)).fetchone())
    assert s2["status"] == "pending" and s2["attempts"] == 2 and s2["plen"] > 0

    assert process_one(db_path, ing_fail)
    with connect(db_path, tenant_id=tid) as db:
        s3 = dict(db.execute("SELECT status, attempts, failure, payload FROM jobs WHERE id=?", (flaky["id"],)).fetchone())
    assert s3["status"] == "failed" and s3["attempts"] == 3 and s3["failure"] == "[PROCESSING_FAILED] Processing error" and s3["payload"] is None
    assert not process_one(db_path, ing_fail)

    # 2. Permanent extraction failure fails on attempt 1 with structured error code and actionable message
    bad_ext = submit(db_path, tid, "corrupt.pdf", "application/pdf", b"%PDF-1.4\nbroken")
    assert process_one(db_path, ing)
    with connect(db_path, tenant_id=tid) as db:
        r_bad = dict(db.execute("SELECT status, attempts, failure, payload FROM jobs WHERE id=?", (bad_ext["id"],)).fetchone())
    assert (
        r_bad["status"] == "failed"
        and r_bad["attempts"] == 1
        and r_bad["failure"] == "[PARSER_EXECUTION_FAILED] Unable to extract PDF text"
        and r_bad["payload"] is None
    )

    # 3. Stale lease recovery
    stale = submit(db_path, tid, "stale.txt", "text/plain", b"Recovered stale document text.")
    with connect(db_path, tenant_id=tid) as db:
        db.execute("UPDATE jobs SET status='processing', attempts=1, lease=? WHERE id=?", (int(time.time()) - 25, stale["id"]))
    assert process_one(db_path, ing)
    with connect(db_path, tenant_id=tid) as db:
        r_stale = dict(db.execute("SELECT status, attempts, document_id FROM jobs WHERE id=?", (stale["id"],)).fetchone())
    assert r_stale["status"] == "completed" and r_stale["attempts"] == 2 and r_stale["document_id"] is not None

    # 4. Duplicate-index 409 race resolves to completed with existing document_id
    dup_data = b"Duplicate race content."
    existing_doc = ing.upload(tid, "race.txt", "text/plain", dup_data)["document_id"]
    race_job = submit(db_path, tid, "race.txt", "text/plain", dup_data)
    ing_409 = Ingestion(db_path, OllamaEncoder(settings), settings, PgVectorIndex(settings.dimension))
    ing_409.upload = lambda *args, **kwargs: (_ for _ in ()).throw(PipelineError(409, "Document already indexed"))  # type: ignore[method-assign]
    assert process_one(db_path, ing_409)
    with connect(db_path, tenant_id=tid) as db:
        r_race = dict(db.execute("SELECT status, document_id, payload FROM jobs WHERE id=?", (race_job["id"],)).fetchone())
    assert r_race["status"] == "completed" and r_race["document_id"] == existing_doc and r_race["payload"] is None
    assert "job_lease_recovered" in caplog.text
    assert "job_retry_scheduled" in caplog.text
    assert "job_failed" in caplog.text


def test_worker_atomic_claim_exclusivity_under_concurrency(pg_db):
    db_path = pg_db.url
    migrate(pg_db.migrator_url)
    create_tenant(pg_db.migrator_url, "RaceTenant")
    with connect(pg_db.migrator_url) as db:
        tid = db.execute("SELECT id FROM tenants WHERE name='RaceTenant'").fetchone()[0]
    submit(db_path, tid, "exclusive.txt", "text/plain", b"Single job claimed once across workers.")
    settings = Settings()

    def worker_tick(_i: int):
        ing = Ingestion(db_path, OllamaEncoder(settings), settings, PgVectorIndex(settings.dimension))
        return process_one(db_path, ing)

    with ThreadPoolExecutor(max_workers=4) as pool:
        outcomes = list(pool.map(worker_tick, range(4)))
    assert outcomes.count(True) == 1 and outcomes.count(False) == 3
    with connect(db_path, tenant_id=tid) as db:
        row = dict(db.execute("SELECT status, attempts FROM jobs").fetchone())
    assert row["status"] == "completed" and row["attempts"] == 1


def test_worker_transient_db_recovery_and_graceful_shutdown(pg_db, monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="uvicorn.error.phase2")
    db_path = pg_db.url
    migrate(pg_db.migrator_url)
    create_tenant(pg_db.migrator_url, "ResilientTenant")
    with connect(pg_db.migrator_url) as db:
        tid = db.execute("SELECT id FROM tenants WHERE name='ResilientTenant'").fetchone()[0]
    job = submit(db_path, tid, "recover.txt", "text/plain", b"Database outage recovery policy text.")

    settings = Settings()
    ing = Ingestion(db_path, OllamaEncoder(settings), settings, PgVectorIndex(settings.dimension))
    stop_event = threading.Event()
    calls = {"n": 0}
    orig_process_one = process_one

    def flaky_db_process(p, ingestion_inst):
        calls["n"] += 1
        if calls["n"] == 1:
            raise psycopg.OperationalError("simulated database connection reset")
        res = orig_process_one(p, ingestion_inst)
        if not res:
            stop_event.set()
        return res

    monkeypatch.setattr("app.jobs.process_one", flaky_db_process)
    run_worker(db_path, ing, poll_seconds=0.05, stop_event=stop_event, max_cycles=10, sleep_fn=lambda _s: None)

    with connect(db_path, tenant_id=tid) as db:
        row = dict(db.execute("SELECT status, attempts, document_id FROM jobs WHERE id=?", (job["id"],)).fetchone())
    assert row["status"] == "completed" and row["attempts"] == 1 and row["document_id"] is not None
    assert "worker_transient_error" in caplog.text


def test_worker_cli_subprocess_starts_processes_job_and_shuts_down_gracefully(mock_ollama_url):
    import pytest
    import secrets
    import shutil
    import tempfile
    from app.cli import ensure_pg_runtime_role

    pg_bins = {n: shutil.which(n) or f"/opt/homebrew/bin/{n}" for n in ("initdb", "pg_ctl", "createdb")}
    if not all(os.path.exists(p) for p in pg_bins.values()):
        pytest.skip("PostgreSQL binaries unavailable")
    with tempfile.TemporaryDirectory() as tmp:
        pgdata = os.path.join(tmp, "pgdata_worker")
        port = 55443
        env_pg = os.environ | {"LC_ALL": "C"}
        subprocess.run([pg_bins["initdb"], "-D", pgdata, "-U", "qa_migrator", "-A", "trust", "-E", "UTF8"], check=True, stdout=subprocess.DEVNULL, env=env_pg)
        subprocess.run([pg_bins["pg_ctl"], "-D", pgdata, "-o", f"-p {port} -k {tmp}", "-l", os.path.join(tmp, "pg.log"), "start"], check=True, env=env_pg)
        try:
            subprocess.run([pg_bins["createdb"], "-h", "127.0.0.1", "-p", str(port), "-U", "qa_migrator", "qa_worker"], check=True)
            migrator_url = f"postgresql+psycopg://qa_migrator@127.0.0.1:{port}/qa_worker"
            subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"], check=True, env=os.environ | {"QA_DATABASE_URL": migrator_url})
            runtime_pw = secrets.token_urlsafe(16)
            ensure_pg_runtime_role(migrator_url, "qa_app", runtime_pw)
            runtime_url = f"postgresql+psycopg://qa_app:{runtime_pw}@127.0.0.1:{port}/qa_worker"

            create_tenant(migrator_url, "CliTenant")
            with connect(migrator_url) as db:
                tid = db.execute("SELECT id FROM tenants WHERE name='CliTenant'").fetchone()[0]
            job = submit(runtime_url, tid, "cli.txt", "text/plain", b"Standalone python -m app.jobs verification text.")

            env = {k: v for k, v in os.environ.items() if k != "QA_REDIS_URL"} | {
                "QA_DATABASE_URL": runtime_url,
                "QA_PROVIDER": "ollama",
                "QA_MODEL": "nomic-embed-text",
                "QA_OLLAMA_URL": mock_ollama_url,
                "QA_DIMENSION": "768",
                "QA_VECTOR_BACKEND": "pgvector",
                "QA_WORKER_POLL_SECONDS": "0.05",
            }
            proc = subprocess.Popen(
                [sys.executable, "-m", "app.jobs"],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
            )
            try:
                deadline = time.monotonic() + 15.0
                completed = False
                while time.monotonic() < deadline:
                    with connect(runtime_url, tenant_id=tid) as db:
                        row = db.execute("SELECT status, attempts, document_id FROM jobs WHERE id=?", (job["id"],)).fetchone()
                        if row and row["status"] == "completed":
                            completed = True
                            break
                    time.sleep(0.1)
                assert completed, "Worker subprocess did not complete pending job in time"
                proc.send_signal(signal.SIGTERM)
                out, _ = proc.communicate(timeout=10)
                assert proc.returncode == 0
                assert "worker_started" in out
                assert "worker_db_connected" in out
                assert "job_claimed" in out
                assert "job_completed" in out
                assert "worker_shutdown" in out
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.communicate(timeout=5)
        finally:
            subprocess.run([pg_bins["pg_ctl"], "-D", pgdata, "stop", "-m", "immediate"], check=False, stdout=subprocess.DEVNULL)
