from datetime import UTC, datetime
import hashlib
import logging
import os
from pathlib import Path
import signal
import sqlite3
import threading
import time
import traceback
from uuid import uuid4

from app.db import connect, database_path, load_project_dotenv, migrate
from app.events import correlation, event, timer
from app.extraction import PipelineError, SUPPORTED_EXTENSIONS, validate_upload_request

LEASE_SECONDS = 300
MAX_ATTEMPTS = 3


def _is_storage_error(exc: BaseException) -> bool:
    if isinstance(exc, sqlite3.Error):
        return True
    mod = getattr(type(exc), "__module__", "")
    return mod.startswith("psycopg")


def _safe_trace_frames(exc: BaseException) -> str:
    frames = traceback.extract_tb(exc.__traceback__)[-8:] if exc.__traceback__ else []
    return " -> ".join(f"{Path(f.filename).name}:{f.lineno}:{f.name}" for f in frames)


def submit(path, tenant, filename, mime, payload, *, max_bytes: int | None = None, skip_if_indexed: bool = False):
    from app.settings import Settings

    eff_max_bytes = max_bytes if max_bytes is not None else Settings.environment().max_bytes
    spec, clean_mime = validate_upload_request(filename, mime, len(payload), eff_max_bytes)
    event(
        "upload_validated",
        format_id=spec.format_id,
        extension=spec.extension,
        mime=clean_mime,
        byte_count=len(payload),
    )
    fingerprint = hashlib.sha256(payload).hexdigest()
    with connect(path, tenant_id=tenant) as db:
        if skip_if_indexed:
            indexed = db.execute(
                """
                SELECT i.document_id,
                       (SELECT count(*) FROM passages p WHERE p.tenant_id = i.tenant_id AND p.document_id = i.document_id) AS chunks
                FROM ingestion i
                WHERE i.tenant_id = ? AND i.fingerprint = ?
                """,
                (tenant, fingerprint),
            ).fetchone()
            if indexed:
                existing_doc = str(indexed["document_id"])
                chunks = int(indexed["chunks"] or 0)
                existing_job = db.execute(
                    "SELECT id, status FROM jobs WHERE tenant_id=? AND fingerprint=?",
                    (tenant, fingerprint),
                ).fetchone()
                event("duplicate_detected", tenant_id=tenant, document_id=existing_doc, chunks=chunks, mode="async")
                return {
                    "id": str(existing_job["id"]) if existing_job and existing_job["status"] == "completed" else existing_doc,
                    "status": "completed",
                    "document_id": existing_doc,
                    "chunks": chunks,
                    "duplicate": True,
                }
        db.execute(
            """INSERT INTO jobs(id,tenant_id,filename,mime,payload,fingerprint,status,correlation)
               VALUES (?,?,?,?,?,?,'pending',?)
               ON CONFLICT(tenant_id,fingerprint) DO UPDATE SET
                   filename=excluded.filename,
                   mime=excluded.mime,
                   payload=excluded.payload,
                   status='pending',
                   attempts=0,
                   document_id=NULL,
                   failure=NULL,
                   lease=0,
                   correlation=excluded.correlation
               WHERE jobs.status='failed'""",
            (str(uuid4()), tenant, filename, clean_mime, payload, fingerprint, correlation.get() or str(uuid4())),
        )
        row = dict(
            db.execute(
                "SELECT id,status,document_id FROM jobs WHERE tenant_id=? AND fingerprint=?",
                (tenant, fingerprint),
            ).fetchone()
        )
        if row["status"] == "completed":
            row["duplicate"] = True
        return row


def _finalize_job(path, *, status: str, doc: str | None, failure: str | None, job_id: str, tenant: str, expected_attempts: int) -> None:
    safe_doc = None if status == "failed" else doc
    for attempt in range(3):
        try:
            with connect(path, tenant_id=tenant) as db:
                db.execute(
                    """UPDATE jobs SET status=?,document_id=?,failure=?,payload=CASE WHEN ?='pending'
                       THEN payload ELSE NULL END WHERE id=? AND tenant_id=? AND attempts=?""",
                    (status, safe_doc, failure, status, job_id, tenant, expected_attempts),
                )
            return
        except Exception as exc:
            if attempt == 2:
                raise
            event("worker_transient_error", phase="finalize", job_id=job_id, error_type=type(exc).__name__, retry_in_s=0.1 * (attempt + 1))
            time.sleep(0.1 * (attempt + 1))


def process_one(path, ingestion):
    now = int(time.time())
    is_pg = isinstance(path, str) and path.startswith("postgresql+psycopg://")
    with connect(path) as db:
        if is_pg:
            row = db.execute("SELECT * FROM qa_claim_job(?)", (now,)).fetchone()
            if not row:
                return False
            job = dict(row)
            was_stale = False
        else:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                """SELECT j.* FROM jobs j
                   JOIN tenants t ON t.id = j.tenant_id
                   WHERE t.status = 'active'
                     AND (j.status='pending' OR (j.status='processing' AND j.lease<?))
                   ORDER BY j.attempts, j.id LIMIT 1""",
                (now,),
            ).fetchone()
            if not row:
                return False
            was_stale = row["status"] == "processing"
            job = dict(row)
            db.execute(
                "UPDATE jobs SET status='processing',lease=?,attempts=attempts+1 WHERE id=? AND tenant_id=?",
                (now + LEASE_SECONDS, job["id"], job["tenant_id"]),
            )
    tenant = job["tenant_id"]
    attempt_num = int(job["attempts"]) + 1
    token = correlation.set(job["correlation"])
    status, doc, failure = "completed", None, None
    error_code, error_stage, cause_type = None, None, None
    deduplicated = False
    try:
        if was_stale:
            event("job_lease_recovered", job_id=job["id"], tenant_id=tenant, attempt=attempt_num)
        event(
            "job_claimed",
            job_id=job["id"],
            tenant_id=tenant,
            filename=job["filename"],
            mime=job["mime"],
            attempt=attempt_num,
            lease_recovered=was_stale,
        )
        with timer("ingestion_job", job_id=job["id"], attempt=attempt_num):
            with connect(path, tenant_id=tenant) as db:
                existing = db.execute(
                    "SELECT document_id FROM ingestion WHERE tenant_id=? AND fingerprint=?",
                    (tenant, job["fingerprint"]),
                ).fetchone()
            if existing:
                doc = existing[0]
                deduplicated = True
            elif job["attempts"] >= MAX_ATTEMPTS:
                status = "failed"
                error_code, error_stage, cause_type = "ATTEMPTS_EXHAUSTED", "worker", "MaxAttemptsExceeded"
                failure = f"[{error_code}] Processing attempts exhausted"
            elif job.get("payload") is None:
                raise PipelineError(
                    500,
                    "Job payload missing from storage",
                    code="STORAGE_READ_FAILED",
                    stage="storage",
                )
            else:
                event("job_processing_started", job_id=job["id"], tenant_id=tenant, filename=job["filename"], attempt=attempt_num)
                doc = ingestion.upload(tenant, job["filename"], job["mime"], bytes(job["payload"]))["document_id"]
    except PipelineError as exc:
        if exc.status == 409:
            with connect(path, tenant_id=tenant) as db:
                existing = db.execute(
                    "SELECT document_id FROM ingestion WHERE tenant_id=? AND fingerprint=?",
                    (tenant, job["fingerprint"]),
                ).fetchone()
            if existing:
                doc = existing[0]
                status, failure = "completed", None
                deduplicated = True
            else:
                status = "failed" if job["attempts"] >= 2 else "pending"
                error_code, error_stage, cause_type = exc.code, "indexing", type(exc).__name__
                failure = f"[{error_code}] Processing error"
        else:
            permanent = exc.status in (413, 415, 422) or exc.code in ("PARSER_NOT_REGISTERED", "STORAGE_READ_FAILED")
            status = "failed" if permanent or job["attempts"] >= 2 else "pending"
            error_code = exc.code
            error_stage = exc.stage
            cause_type = type(exc.__cause__).__name__ if exc.__cause__ else type(exc).__name__
            safe_detail = str(exc).strip()[:180] or "Document validation failed"
            failure = f"[{error_code}] {safe_detail}"[:240]
    except Exception as exc:
        status = "failed" if job["attempts"] >= 2 else "pending"
        cause_type = type(exc).__name__
        notes = getattr(exc, "__notes__", ()) or ()
        tagged_stage = next((n.split(":", 1)[1] for n in notes if isinstance(n, str) and n.startswith("qa_stage:")), None)
        if tagged_stage == "chunking":
            error_code, error_stage = "CHUNK_GENERATION_FAILED", "chunking"
            failure = "[CHUNK_GENERATION_FAILED] Chunk generation failed"
        elif tagged_stage == "embedding":
            error_code, error_stage = "EMBEDDING_FAILED", "embedding"
            failure = "[EMBEDDING_FAILED] Embedding generation failed"
        elif tagged_stage == "indexing":
            error_code, error_stage = "INDEXING_FAILED", "indexing"
            failure = "[INDEXING_FAILED] Indexing failed"
        elif _is_storage_error(exc):
            error_code, error_stage = "STORAGE_READ_FAILED", "storage"
            failure = "[STORAGE_READ_FAILED] Temporary storage error"
        else:
            error_code, error_stage = "PROCESSING_FAILED", "worker"
            failure = "[PROCESSING_FAILED] Processing error"
        event_name = "worker_storage_error" if error_stage == "storage" else "worker_job_exception"
        event(
            event_name,
            job_id=job["id"],
            tenant_id=tenant,
            attempt=attempt_num,
            error_code=error_code,
            failure_stage=error_stage,
            error_type=cause_type,
            trace=_safe_trace_frames(exc),
            timestamp=datetime.now(UTC).isoformat(),
        )
    finally:
        try:
            _finalize_job(
                path,
                status=status,
                doc=doc,
                failure=failure,
                job_id=job["id"],
                tenant=tenant,
                expected_attempts=attempt_num,
            )
            now_iso = datetime.now(UTC).isoformat()
            if status == "completed":
                event(
                    "job_completed",
                    job_id=job["id"],
                    tenant_id=tenant,
                    document_id=doc,
                    attempt=attempt_num,
                    deduplicated=deduplicated,
                    timestamp=now_iso,
                )
            elif status == "pending":
                event(
                    "job_retry_scheduled",
                    job_id=job["id"],
                    tenant_id=tenant,
                    document_id=doc,
                    attempt=attempt_num,
                    error_code=error_code,
                    failure_stage=error_stage,
                    cause_type=cause_type,
                    reason=failure,
                    timestamp=now_iso,
                )
            else:
                event(
                    "job_failed",
                    job_id=job["id"],
                    tenant_id=tenant,
                    document_id=doc,
                    attempt=attempt_num,
                    error_code=error_code,
                    failure_stage=error_stage,
                    cause_type=cause_type,
                    reason=failure,
                    timestamp=now_iso,
                )
            event("job_result", status=status)
        finally:
            correlation.reset(token)
    return True


def _write_redis_heartbeat(ttl_seconds: int) -> str:
    from redis import RedisError
    from app.infrastructure import client as redis_client

    store = redis_client()
    if store is None:
        return "not_configured"
    try:
        store.setex("qa:worker:heartbeat", max(5, ttl_seconds), str(int(time.time())))
        return "healthy"
    except RedisError:
        return "unavailable"


def run_worker(
    path,
    ingestion,
    *,
    poll_seconds: float = 0.2,
    stop_event: threading.Event | None = None,
    max_cycles: int | None = None,
    sleep_fn=time.sleep,
) -> None:
    """Continuously poll for durable ingestion jobs with backoff recovery and graceful shutdown."""
    stop = stop_event or threading.Event()
    backoff = max(0.5, poll_seconds)
    idle_log_interval = 30.0
    last_idle_log = time.monotonic()
    redis_state = _write_redis_heartbeat(int(poll_seconds * 10 + 15))
    event("worker_redis_status", status=redis_state)

    cycles = 0
    while not stop.is_set():
        if max_cycles is not None and cycles >= max_cycles:
            break
        cycles += 1
        try:
            claimed = process_one(path, ingestion)
            backoff = max(0.5, poll_seconds)
            if claimed:
                _write_redis_heartbeat(int(poll_seconds * 10 + 15))
                last_idle_log = time.monotonic()
                continue
            _write_redis_heartbeat(int(poll_seconds * 10 + 15))
            now_mono = time.monotonic()
            if now_mono - last_idle_log >= idle_log_interval:
                event("worker_poll_idle", poll_seconds=poll_seconds)
                last_idle_log = now_mono
            if not stop.is_set() and (max_cycles is None or cycles < max_cycles):
                sleep_fn(poll_seconds)
        except Exception as exc:
            wait_s = min(15.0, round(backoff, 2))
            event("worker_transient_error", phase="poll_loop", error_type=type(exc).__name__, retry_in_s=wait_s)
            if not stop.is_set() and (max_cycles is None or cycles < max_cycles):
                sleep_fn(wait_s)
            backoff = min(15.0, backoff * 2.0)


def main():
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    load_project_dotenv()

    from app.settings import validate_runtime_environment
    from app.embeddings import LocalEncoder, OllamaEncoder
    from app.ingestion import Ingestion
    from app.retrieval import SQLiteIndex

    settings = validate_runtime_environment()
    path = database_path()
    poll_seconds = max(0.05, float(os.environ.get("QA_WORKER_POLL_SECONDS", "0.2")))
    db_backend = "postgresql" if isinstance(path, str) and path.startswith("postgresql+psycopg://") else "sqlite"

    stop_event = threading.Event()
    shutdown_reason = "requested"

    def _handle_signal(signum, _frame):
        nonlocal shutdown_reason
        shutdown_reason = signal.Signals(signum).name
        stop_event.set()

    signal.signal(signal.SIGINT, _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)

    event(
        "worker_started",
        pid=os.getpid(),
        db_backend=db_backend,
        poll_seconds=poll_seconds,
        embedding_provider=settings.provider,
        contextual_retrieval=settings.contextual_retrieval,
        lease_seconds=LEASE_SECONDS,
        supported_formats=list(SUPPORTED_EXTENSIONS),
    )

    startup_backoff = 1.0
    while not stop_event.is_set():
        try:
            migrate(path)
            with connect(path) as db:
                db.execute("SELECT 1").fetchone()
            event("worker_db_connected", db_backend=db_backend)
            break
        except Exception as exc:
            event("worker_transient_error", phase="startup_db", error_type=type(exc).__name__, retry_in_s=startup_backoff)
            time.sleep(startup_backoff)
            startup_backoff = min(15.0, startup_backoff * 2.0)

    if stop_event.is_set():
        event("worker_shutdown", reason=shutdown_reason)
        return

    encoder = LocalEncoder(settings) if settings.provider == "local" else OllamaEncoder(settings)
    ingestion = Ingestion(path, encoder, settings, SQLiteIndex())
    try:
        run_worker(path, ingestion, poll_seconds=poll_seconds, stop_event=stop_event)
    finally:
        event("worker_shutdown", reason=shutdown_reason)


if __name__ == "__main__":
    main()
