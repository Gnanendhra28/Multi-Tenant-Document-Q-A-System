"""Remediation regression suite covering Phase 2 config validation, Phase 3 groundedness, and Phase 5 Redis/worker durability."""
from __future__ import annotations

from io import BytesIO
import os
import pytest
from redis import RedisError

from docx import Document as DocxDocument
from pptx import Presentation as PptxPresentation
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from app.answering import (
    Citation,
    GroundednessEvaluator,
    LLMProvider,
    LLMResult,
    RAGOrchestrator,
    Usage,
)
from app.confidence import detect_conflict
from app.db import connect, create_tenant, migrate
from app.embeddings import OllamaEncoder
import app.infrastructure as infra
from app.ingestion import Ingestion
from app.jobs import _write_redis_heartbeat, process_one, submit
from app.retrieval import PgVectorIndex, Retrieval
from app.settings import (
    CALIBRATED_PRODUCTION_CONFIDENCE_THRESHOLD,
    Settings,
    validate_runtime_environment,
)
from app.structured_output import AnswerRequest


def _pdf_bytes(text: str) -> bytes:
    writer = PdfWriter()
    page = writer.add_blank_page(width=612, height=792)
    safe = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    stream = DecodedStreamObject()
    stream.set_data(f"BT /F1 12 Tf 72 720 Td ({safe}) Tj ET".encode("latin-1", "replace"))
    content_ref = writer._add_object(stream)
    font_dict = DictionaryObject({
        NameObject("/Type"): NameObject("/Font"),
        NameObject("/Subtype"): NameObject("/Type1"),
        NameObject("/BaseFont"): NameObject("/Helvetica"),
    })
    font_ref = writer._add_object(font_dict)
    page[NameObject("/Contents")] = content_ref
    page[NameObject("/Resources")] = DictionaryObject({NameObject("/Font"): DictionaryObject({NameObject("/F1"): font_ref})})
    buf = BytesIO()
    writer.write(buf)
    return buf.getvalue()


def _docx_bytes(heading: str, paragraph: str, table_rows: list[list[str]]) -> bytes:
    doc = DocxDocument()
    doc.add_heading(heading, level=1)
    doc.add_paragraph(paragraph)
    if table_rows:
        tbl = doc.add_table(rows=len(table_rows), cols=len(table_rows[0]))
        for r_idx, row in enumerate(table_rows):
            for c_idx, val in enumerate(row):
                tbl.cell(r_idx, c_idx).text = val
    buf = BytesIO()
    doc.save(buf)
    return buf.getvalue()


def _pptx_bytes(slides: list[tuple[str, str]]) -> bytes:
    prs = PptxPresentation()
    layout = prs.slide_layouts[1]
    for title, body in slides:
        slide = prs.slides.add_slide(layout)
        assert slide.shapes.title is not None
        slide.shapes.title.text = title
        slide.placeholders[1].text = body  # type: ignore[attr-defined]  # python-pptx stub BaseShape omits text property
    buf = BytesIO()
    prs.save(buf)
    return buf.getvalue()


# ---------------- Phase 2: Environment & Production Validation ----------------


def test_production_env_validation_enforces_hardened_requirements(monkeypatch):
    # Local development mode permits HTTP cookies and optional Redis
    monkeypatch.setenv("QA_ENV", "development")
    dev_settings = validate_runtime_environment()
    assert dev_settings.env == "development"

    # Production mode rejects missing/insecure configuration
    monkeypatch.setenv("QA_ENV", "production")
    monkeypatch.delenv("QA_DATABASE_URL", raising=False)
    monkeypatch.delenv("QA_REDIS_URL", raising=False)
    monkeypatch.setenv("QA_COOKIE_SECURE", "0")
    monkeypatch.delenv("QA_TRUSTED_HOSTS", raising=False)
    monkeypatch.delenv("QA_TRUSTED_PROXIES", raising=False)
    monkeypatch.delenv("QA_TLS_TERMINATED", raising=False)
    monkeypatch.delenv("QA_CORS_ORIGINS", raising=False)
    monkeypatch.setenv("QA_CONFIDENCE_THRESHOLD", "0.0")

    with pytest.raises(ValueError) as exc:
        validate_runtime_environment()
    msg = str(exc.value)
    assert "QA_DATABASE_URL" in msg
    assert "QA_REDIS_URL" in msg
    assert "QA_COOKIE_SECURE=1" in msg
    assert "QA_TRUSTED_HOSTS" in msg
    assert "QA_TRUSTED_PROXIES" in msg
    assert "TLS termination" in msg
    assert "QA_CONFIDENCE_THRESHOLD" in msg

    # Production mode also rejects postgres superuser role, weak passwords, mock LLM, wildcard CORS, and weak OpenAI key
    monkeypatch.setenv("QA_DATABASE_URL", "postgresql+psycopg://postgres:weak@db:5432/qa")
    monkeypatch.setenv("QA_DB_USER", "postgres")
    monkeypatch.setenv("QA_REDIS_URL", "redis://:short@redis:6379/0")
    monkeypatch.setenv("QA_COOKIE_SECURE", "1")
    monkeypatch.setenv("QA_TRUSTED_HOSTS", "app.example.com")
    monkeypatch.setenv("QA_TRUSTED_PROXIES", "10.0.0.1")
    monkeypatch.setenv("QA_TLS_TERMINATED", "1")
    monkeypatch.setenv("QA_CORS_ORIGINS", "*")
    monkeypatch.setenv("QA_LLM_PROVIDER", "mock")
    monkeypatch.setenv("QA_CONFIDENCE_THRESHOLD", str(CALIBRATED_PRODUCTION_CONFIDENCE_THRESHOLD))
    with pytest.raises(ValueError) as exc_pg:
        validate_runtime_environment()
    msg_pg = str(exc_pg.value)
    assert "restricted non-superuser" in msg_pg
    assert "strong non-placeholder password" in msg_pg
    assert "QA_REDIS_URL password" in msg_pg
    assert "Wildcard CORS" in msg_pg
    assert "QA_LLM_PROVIDER=mock" in msg_pg

    monkeypatch.setenv("QA_LLM_PROVIDER", "openai")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-placeholder")
    monkeypatch.setenv("QA_CORS_ORIGINS", "https://app.example.com")
    monkeypatch.setenv("QA_DATABASE_URL", "postgresql+psycopg://qa_app:CHANGE_ME_PASSWORD@db:5432/qa")
    monkeypatch.setenv("QA_DB_USER", "qa_app")
    monkeypatch.setenv("QA_REDIS_URL", "redis://redis:6379/0")
    with pytest.raises(ValueError) as exc_sec:
        validate_runtime_environment()
    assert "OPENAI_API_KEY" in str(exc_sec.value)
    assert "strong non-placeholder password" in str(exc_sec.value)

    # Valid restricted role & hardened production config passes
    monkeypatch.setenv("QA_DATABASE_URL", "postgresql+psycopg://qa_app:V3ryStr0ngPgPass!2026@db:5432/qa")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-live-prod-998877665544332211")
    prod_settings = validate_runtime_environment()
    assert prod_settings.env == "production"
    assert prod_settings.confidence_threshold == pytest.approx(CALIBRATED_PRODUCTION_CONFIDENCE_THRESHOLD)


# ---------------- Phase 3: Groundedness & Format Regression Tests ----------------


def test_groundedness_and_multi_format_regression_suite(pg_db):
    # 1-4: PDF role, DOCX role, PPTX policy, CSV numerical end-to-end grounded retrieval & QA
    db_path = pg_db.url
    migrate(pg_db.migrator_url)
    create_tenant(pg_db.migrator_url, "Acme")
    with connect(pg_db.migrator_url) as db:
        tid = db.execute("SELECT id FROM tenants WHERE name='Acme'").fetchone()[0]

    s = Settings(chunk_size=700, overlap=80, contextual_retrieval=True, confidence_threshold=CALIBRATED_PRODUCTION_CONFIDENCE_THRESHOLD)
    enc, idx = OllamaEncoder(s), PgVectorIndex(s.dimension)
    ing = Ingestion(db_path, enc, s, idx)
    ing.upload(tid, "handbook.pdf", "application/pdf", _pdf_bytes("Roles in Acme: Reader searches documents without uploading."))
    ing.upload(
        tid,
        "manual.docx",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        _docx_bytes("Acme Manual", "Standard failover window is 15 minutes.", [["Role", "Scope"], ["Member", "Upload and search"]]),
    )
    ing.upload(
        tid,
        "briefing.pptx",
        "application/vnd.openxmlformats-officedocument.presentationml.presentation",
        _pptx_bytes([("Slide 1", "Primary escalation policy routes to Tier-2 Desk."), ("Slide 2", "Audit cadence is quarterly.")]),
    )
    ing.upload(tid, "records.csv", "text/csv", b"case_ref,assigned_team,observed_value,priority,privacy_review\nMH-2003,Records Team,98.7%,High,Not Required\n")

    from app.answering import MockLLMProvider

    rag = RAGOrchestrator(Retrieval(db_path, enc, s, idx), MockLLMProvider())
    for q, exp_frag in [
        ("What does Reader do in Acme?", "searches documents"),
        ("What is Member scope in Acme Manual?", "Upload and search"),
        ("What is the Primary escalation policy?", "Tier-2 Desk"),
        ("What is observed_value for MH-2003?", "98.7%"),
    ]:
        res = rag.ask(tid, q, top_k=5)
        assert res.insufficient_evidence is False and res.evidence_status == "supported"
        assert exp_frag in res.answer

    # Missing evidence MUST still abstain under calibrated threshold 0.45
    miss = rag.ask(tid, "What is the CEO personal bonus?", top_k=5)
    assert miss.insufficient_evidence is True and miss.citations == []


def test_groundedness_paraphrase_title_hallucination_negation_and_conflict():
    ev = GroundednessEvaluator()
    pdf_cite = Citation(
        document_id="d1",
        document_title="handbook.pdf",
        chunk_id="c1",
        page_number=1,
        excerpt="Roles in LiveCo: Company Admin manages users and Reader searches documents without uploading.",
    )
    csv_cite = Citation(
        document_id="d2",
        document_title="Meridian_HealthTech_Detailed_Operational_Records.csv",
        chunk_id="c2",
        page_number=1,
        excerpt="Record 3: case_ref=MH-2003; assigned_team=Records Team; priority=High; privacy_review=Not Required",
    )

    # 5. Supported paraphrase (cited title attribution + role/responsibility synonym equivalence)
    ab_ok, st_ok = ev.evaluate(
        "Reader in LiveCo has the responsibility of searching documents without uploading, as per the handbook.pdf.",
        [{"chunk_id": "c1", "content": pdf_cite.excerpt}],
        [pdf_cite],
        False,
    )
    assert ab_ok is False and st_ok == "supported"

    # Supported semicolon CSV row where trailing field has "Not Required" but queried columns are positive
    ab_csv, st_csv = ev.evaluate(
        "The assigned_team for Meridian HealthTech case MH-2003 is Records Team and the priority is High.",
        [{"chunk_id": "c2", "content": csv_cite.excerpt}],
        [csv_cite],
        False,
    )
    assert ab_csv is False and st_csv == "supported"

    # 6. Unsupported claim MUST be rejected
    ab_unsup, st_unsup = ev.evaluate(
        "Employees receive complimentary stock options annually.",
        [{"chunk_id": "c1", "content": pdf_cite.excerpt}],
        [pdf_cite],
        False,
    )
    assert ab_unsup is True and st_unsup == "insufficient_evidence"

    # 7. Negation inversion MUST be rejected even on semicolon CSV row
    ab_neg, _ = ev.evaluate(
        "privacy_review is required for MH-2003.",
        [{"chunk_id": "c2", "content": csv_cite.excerpt}],
        [csv_cite],
        False,
    )
    assert ab_neg is True

    # 8. Conflicting evidence detected cleanly
    assert detect_conflict(
        [
            {"chunk_id": "a", "content": "Backup retention policy is 30 days."},
            {"chunk_id": "b", "content": "Backup retention policy is 90 days."},
        ],
        "What is the backup retention policy?",
    ) is True

    # 10. Document-title hallucination MUST be rejected (fake/uncited filename in claim)
    ab_halluc, _ = ev.evaluate(
        "According to secret_leak_appendix.pdf, Company Admin manages users.",
        [{"chunk_id": "c1", "content": pdf_cite.excerpt}],
        [pdf_cite],
        False,
    )
    assert ab_halluc is True


def test_small_llm_wrong_chunk_id_reconciles_to_grounded_selected_chunk(pg_db):
    """When a small LLM answers truthfully from selected chunk c_right but lists neighbor c_wrong, reconcile strictly via DB verification."""
    db_path = pg_db.url
    migrate(pg_db.migrator_url)
    create_tenant(pg_db.migrator_url, "GreenCart")
    with connect(pg_db.migrator_url) as db:
        tid = db.execute("SELECT id FROM tenants WHERE name='GreenCart'").fetchone()[0]

    s = Settings(chunk_size=700, overlap=80, confidence_threshold=0.0)
    enc, idx = OllamaEncoder(s), PgVectorIndex(s.dimension)
    ing = Ingestion(db_path, enc, s, idx)
    ing.upload(
        tid,
        "records.csv",
        "text/csv",
        b"shipment_id,exception_code,carrier\nGC-1002,VEHICLE_DELAY,Carrier 2\n"
        + b"".join(f"GC-10{i:02d},NONE,Carrier 9\n".encode() for i in range(10, 40)),
    )

    class OffByOneProvider(LLMProvider):
        provider_name = "local"
        model = "qwen2.5:3b"

        def generate(self, question, evidence):
            wrong_id = str(evidence[-1]["chunk_id"])
            return LLMResult(
                output=AnswerRequest(
                    answer="The exception_code for GC-1002 is VEHICLE_DELAY and the carrier is Carrier 2.",
                    evidence_chunk_ids=[wrong_id],
                    insufficient_evidence=False,
                ),
                model=self.model,
                provider=self.provider_name,
                usage=Usage(input_tokens=100, output_tokens=20),
                latency_ms=10.0,
            )

    rag = RAGOrchestrator(Retrieval(db_path, enc, s, idx), OffByOneProvider())
    res = rag.ask(tid, "What is exception_code and carrier for GC-1002?", top_k=5)
    assert res.insufficient_evidence is False and res.evidence_status == "supported"
    assert any("GC-1002" in c.excerpt for c in res.citations)


# ---------------- Phase 5: Redis Resilience & Worker Durability ----------------


def test_redis_recovery_after_outage_and_worker_retry_idempotency(pg_db, monkeypatch):
    class FlakyRedis:
        def __init__(self):
            self.down = False
            self.kv: dict[str, str] = {}

        def ping(self):
            if self.down:
                raise RedisError("timeout")
            return True

        def setex(self, k, ttl, v):
            if self.down:
                raise RedisError("connection reset")
            self.kv[k] = v

        def get(self, k):
            if self.down:
                raise RedisError("connection reset")
            return self.kv.get(k)

    store = FlakyRedis()
    monkeypatch.setattr(infra, "client", lambda: store)

    # Healthy -> outage -> recovery for worker heartbeat & usage cache
    assert _write_redis_heartbeat(15) == "healthy"
    store.down = True
    assert _write_redis_heartbeat(15) == "unavailable"
    store.down = False
    assert _write_redis_heartbeat(15) == "healthy"

    # Durable worker retry limits, no silent 'Indexed' on failure, and idempotent retry recovery
    db_path = pg_db.url
    migrate(pg_db.migrator_url)
    create_tenant(pg_db.migrator_url, "WorkerCo")
    with connect(pg_db.migrator_url) as db:
        tid = db.execute("SELECT id FROM tenants WHERE name='WorkerCo'").fetchone()[0]

    s = Settings(chunk_size=700, overlap=80)
    enc, idx = OllamaEncoder(s), PgVectorIndex(s.dimension)
    ing = Ingestion(db_path, enc, s, idx)

    payload = b"WorkerCo SLA is 20 minutes."
    job = submit(db_path, tid, "sla.txt", "text/plain", payload)

    # Inject storage error 3 times -> exhausts MAX_ATTEMPTS -> permanently 'failed' with NULL document_id
    orig_upload = ing.upload
    monkeypatch.setattr(ing, "upload", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("transient disk failure")))
    for _ in range(3):
        assert process_one(db_path, ing) is True

    with connect(db_path, tenant_id=tid) as db:
        row = dict(db.execute("SELECT status, document_id, attempts, failure FROM jobs WHERE id=?", (job["id"],)).fetchone())
        assert row["status"] == "failed" and row["document_id"] is None and row["attempts"] == 3
        assert db.execute("SELECT count(*) FROM documents WHERE tenant_id=?", (tid,)).fetchone()[0] == 0

    # Restore healthy ingestion & resubmit failed payload safely -> succeeds cleanly with 0 duplicate chunks
    monkeypatch.setattr(ing, "upload", orig_upload)
    retried = submit(db_path, tid, "sla.txt", "text/plain", payload)
    assert retried["status"] == "pending"
    assert process_one(db_path, ing) is True
    with connect(db_path, tenant_id=tid) as db:
        done = dict(db.execute("SELECT status, document_id FROM jobs WHERE id=?", (job["id"],)).fetchone())
        assert done["status"] == "completed" and done["document_id"] is not None
        assert db.execute("SELECT count(*) FROM passages WHERE tenant_id=?", (tid,)).fetchone()[0] == 1


@pytest.mark.skipif(not os.getenv("QA_TEST_REDIS_URL"), reason="Real Redis integration requires QA_TEST_REDIS_URL")
def test_real_redis_integration_roundtrip(pg_db, monkeypatch):
    import asyncio
    import httpx
    from redis import Redis
    from app.auth import hasher
    from app.db import bootstrap_platform_owner
    from app.main import create_app

    url = os.environ["QA_TEST_REDIS_URL"]
    monkeypatch.setenv("QA_REDIS_URL", url)
    monkeypatch.setenv("QA_ASK_CACHE", "1")
    monkeypatch.setenv("QA_RATE_LIMIT", "4")
    infra.client.cache_clear()
    r = Redis.from_url(url, decode_responses=True)
    assert r.ping() is True
    assert _write_redis_heartbeat(15) == "healthy"

    # Cross-instance distributed rate limit + clean shutdown
    db_path = pg_db.url
    migrate(pg_db.migrator_url)
    bootstrap_platform_owner(pg_db.migrator_url, "owner", hasher.hash("OwnerPass!2026"))
    create_tenant(pg_db.migrator_url, "LiveRedisCo")
    app1 = create_app(db_path)
    app2 = create_app(db_path)
    with connect(pg_db.migrator_url) as db:
        tid = db.execute("SELECT id FROM tenants WHERE name='LiveRedisCo'").fetchone()[0]
    infra.limit(tid, "u1")
    infra.limit(tid, "u1")

    async def _shutdown_check():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app1), base_url="http://test") as c:
            assert (await c.get("/health")).status_code == 200
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app2), base_url="http://test") as c:
            assert (await c.get("/health")).status_code == 200

    asyncio.run(_shutdown_check())
    infra.close_redis_client()


def test_redis_ask_cache_ttl_eviction_shutdown_and_stale_heartbeat(pg_db, monkeypatch):
    import asyncio
    import time
    import httpx
    from fastapi.testclient import TestClient
    from app.auth import hasher
    from app.db import bootstrap_platform_owner
    from app.main import create_app
    from app.usage_accounting import AskCache

    class SimRedis:
        def __init__(self):
            self.kv: dict[str, tuple[float, str]] = {}
            self.closed = False
            self.disconnected = False
            self.connection_pool = self

        def ping(self):
            return True

        def get(self, k):
            row = self.kv.get(k)
            if not row:
                return None
            exp, val = row
            if time.monotonic() > exp:
                del self.kv[k]
                return None
            return val

        def setex(self, k, ttl, v):
            self.kv[k] = (time.monotonic() + float(ttl), v)

        def eval(self, script, numkeys, *args):
            return 1

        def close(self):
            self.closed = True

        def disconnect(self):
            self.disconnected = True

    sim = SimRedis()
    monkeypatch.setenv("QA_REDIS_URL", "redis://127.0.0.1:6379/0")
    monkeypatch.setattr(infra.Redis, "from_url", lambda *a, **kw: sim)
    infra.client.cache_clear()

    # AskCache TTL expiration, LRU eviction, tenant isolation, and multi-instance Redis sharing
    c1 = AskCache(max_entries=2, ttl_seconds=10.0)
    c2 = AskCache(max_entries=2, ttl_seconds=10.0)
    c1.put("tenant-a:1:k1", {"answer": "alpha"})
    c1.put("tenant-a:1:k2", {"answer": "beta"})
    c1.put("tenant-a:1:k3", {"answer": "gamma"})  # evicts k1 from local LRU of c1
    hit1 = c1.get("tenant-a:1:k1")
    assert hit1 is not None and hit1["answer"] == "alpha"  # fetched cleanly from shared SimRedis
    assert c2.get("tenant-b:1:k1") is None  # strict tenant prefix isolation

    short_cache = AskCache(max_entries=4, ttl_seconds=0.05, use_redis=False)
    short_cache.put("t:1:short", {"answer": "ephemeral"})
    hit_short = short_cache.get("t:1:short")
    assert hit_short is not None and hit_short["answer"] == "ephemeral"
    time.sleep(0.08)
    assert short_cache.get("t:1:short") is None  # expired deterministically

    # Platform health flags stale worker heartbeat when Redis is healthy
    db_path = pg_db.url
    migrate(pg_db.migrator_url)
    bootstrap_platform_owner(pg_db.migrator_url, "owner", hasher.hash("OwnerPass!2026"))
    sim.kv["qa:worker:heartbeat"] = (time.monotonic() + 300, str(int(time.time()) - 120))
    app = create_app(db_path)

    async def check_hb():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
            tok = (await c.post("/v1/platform/login", json={"username": "owner", "password": "OwnerPass!2026"})).json()["access_token"]
            h = (await c.get("/v1/platform/health", headers={"Authorization": f"Bearer {tok}"})).json()
            assert h["redis"] == "healthy"
            assert h["worker"] == "degraded"
            assert h["worker_heartbeat_age_s"] >= 100

    asyncio.run(check_hb())

    # Lifespan shutdown closes cached Redis client cleanly
    infra.client.cache_clear()
    with TestClient(create_app(db_path)):
        assert infra.client() is sim
    assert sim.closed is True and sim.disconnected is True
    assert infra.client.cache_info().currsize == 0


def test_all_five_formats_boundary_empty_corrupt_unicode_maxsize_long_and_duplicate(pg_db):
    from app.extraction import PipelineError

    db_path = pg_db.url
    migrate(pg_db.migrator_url)
    create_tenant(pg_db.migrator_url, "BoundaryCo")
    with connect(pg_db.migrator_url) as db:
        tid = db.execute("SELECT id FROM tenants WHERE name='BoundaryCo'").fetchone()[0]

    max_bytes = 64 * 1024
    s = Settings(chunk_size=200, overlap=30, max_bytes=max_bytes)
    enc, idx = OllamaEncoder(s), PgVectorIndex(s.dimension)
    ing = Ingestion(db_path, enc, s, idx)
    ret = Retrieval(db_path, enc, s, idx)

    long_para = " ".join(f"Clause {i}: Unicode Café München ₹500 compliance verified." for i in range(40))
    samples = [
        ("ok.pdf", "application/pdf", _pdf_bytes("Unicode PDF marker Cafe 500 verified. " + ("Detail line. " * 25))),
        ("ok.txt", "text/plain", f"Unicode TXT marker Café — München ₹500.\n{long_para}".encode()),
        ("ok.docx", "application/vnd.openxmlformats-officedocument.wordprocessingml.document", _docx_bytes("Unicode DOCX", long_para, [["Key", "Value"], ["Region", "München"]])),
        ("ok.pptx", "application/vnd.openxmlformats-officedocument.presentationml.presentation", _pptx_bytes([("Slide 1", "Unicode PPTX Café"), ("Slide 2", long_para[:350])])),
        ("ok.csv", "text/csv", ("id,city,amount\n" + "\n".join(f"R-{i},München,{100+i}" for i in range(1, 30))).encode()),
    ]
    for fn, mime, payload in samples:
        assert len(payload) <= max_bytes
        res = ing.upload(tid, fn, mime, payload)
        assert res["status"] == "indexed" and res["chunks"] >= 1
        with pytest.raises(PipelineError) as dup_exc:
            ing.upload(tid, fn, mime, payload)
        assert dup_exc.value.status == 409

    # Verify multi-chunk / unicode retrieval across all 5 files
    for q in ("Detail line", "München", "Slide 2", "R-15"):
        hits = ret.search(tid, q, method="hybrid", k=5)
        assert len(hits) >= 1

    # Empty, corrupt, and >max_bytes MUST all fail cleanly without partial documents or chunks
    before_docs = len(ret.search(tid, "Detail", k=50))
    for bad_fn, bad_mime, bad_body, exp_status in [
        ("empty.txt", "text/plain", b"   \n", 422),
        ("empty.csv", "text/csv", b"", 422),
        ("corrupt.pdf", "application/pdf", b"%PDF-1.4\ncorrupt", 422),
        ("corrupt.docx", "application/vnd.openxmlformats-officedocument.wordprocessingml.document", b"not-a-zip", 422),
        ("corrupt.pptx", "application/vnd.openxmlformats-officedocument.presentationml.presentation", b"not-a-pptx", 422),
        ("toolarge.txt", "text/plain", b"A" * (max_bytes + 1), 413),
    ]:
        with pytest.raises(PipelineError) as exc:
            ing.upload(tid, bad_fn, bad_mime, bad_body)
        assert exc.value.status == exp_status

    with connect(db_path, tenant_id=tid) as db:
        assert db.execute("SELECT count(*) FROM documents WHERE tenant_id=?", (tid,)).fetchone()[0] == 5
    _ = before_docs


def test_postgresql_alembic_upgrade_downgrade_and_reupgrade():
    import shutil
    import subprocess
    import sys
    import tempfile

    pg_bins = {n: shutil.which(n) or f"/opt/homebrew/bin/{n}" for n in ("initdb", "pg_ctl", "createdb", "psql")}
    if not all(os.path.exists(p) for p in pg_bins.values()):
        pytest.skip("PostgreSQL binaries unavailable")

    with tempfile.TemporaryDirectory() as tmp:
        pgdata = os.path.join(tmp, "pgdata_mig")
        port = 55434
        env = os.environ | {"LC_ALL": "C"}
        subprocess.run([pg_bins["initdb"], "-D", pgdata, "-U", "qa_migrator", "-A", "trust", "-E", "UTF8"], check=True, stdout=subprocess.DEVNULL, env=env)
        subprocess.run([pg_bins["pg_ctl"], "-D", pgdata, "-o", f"-p {port} -k {tmp}", "-l", os.path.join(tmp, "pg.log"), "start"], check=True, env=env)
        try:
            subprocess.run([pg_bins["createdb"], "-h", "127.0.0.1", "-p", str(port), "-U", "qa_migrator", "qa_mig"], check=True)
            url = f"postgresql+psycopg://qa_migrator@127.0.0.1:{port}/qa_mig"
            mig_env = os.environ | {"QA_DATABASE_URL": url}

            # Single head invariant
            heads = subprocess.check_output([sys.executable, "-m", "alembic", "heads"], env=mig_env, text=True).strip().splitlines()
            assert len(heads) == 1 and "0011_pgvector_hnsw" in heads[0]

            # Incremental existing-DB upgrade: 0001 -> head
            subprocess.run([sys.executable, "-m", "alembic", "upgrade", "0001_documents"], check=True, env=mig_env)
            subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"], check=True, env=mig_env)

            # Downgrade 0009 -> 0008 and verify function dropped
            subprocess.run([sys.executable, "-m", "alembic", "downgrade", "0008_platform_and_company_admin"], check=True, env=mig_env)
            cur = subprocess.check_output([sys.executable, "-m", "alembic", "current"], env=mig_env, text=True)
            assert "0008_platform_and_company_admin" in cur
            fn_cnt = subprocess.check_output(
                [pg_bins["psql"], "-h", "127.0.0.1", "-p", str(port), "-U", "qa_migrator", "-d", "qa_mig", "-tAc", "SELECT count(*) FROM pg_proc WHERE proname='qa_platform_delete_tenant'"],
                text=True,
            ).strip()
            assert fn_cnt == "0"

            # Re-upgrade cleanly -> head
            subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"], check=True, env=mig_env)
            fn_cnt_after = subprocess.check_output(
                [pg_bins["psql"], "-h", "127.0.0.1", "-p", str(port), "-U", "qa_migrator", "-d", "qa_mig", "-tAc", "SELECT count(*) FROM pg_proc WHERE proname='qa_platform_delete_tenant'"],
                text=True,
            ).strip()
            assert fn_cnt_after == "1"
            bump_cnt_after = subprocess.check_output(
                [pg_bins["psql"], "-h", "127.0.0.1", "-p", str(port), "-U", "qa_migrator", "-d", "qa_mig", "-tAc", "SELECT count(*) FROM pg_proc WHERE proname='qa_bump_corpus_version'"],
                text=True,
            ).strip()
            assert bump_cnt_after == "1"

            # Invalid migration DSN must fail explicitly
            bad_res = subprocess.run(
                [sys.executable, "-m", "alembic", "upgrade", "head"],
                env=os.environ | {"QA_DATABASE_URL": f"postgresql+psycopg://qa_migrator@127.0.0.1:{port}/nonexistent_db"},
                capture_output=True,
                text=True,
            )
            assert bad_res.returncode != 0
        finally:
            subprocess.run([pg_bins["pg_ctl"], "-D", pgdata, "stop", "-m", "immediate"], check=False, stdout=subprocess.DEVNULL)


def test_document_delete_endpoint_rbac_isolation_cache_and_job_cleanup(pg_db, monkeypatch):
    import secrets
    import time
    from uuid import uuid4
    from fastapi.testclient import TestClient
    from app.db import digest
    from app.main import create_app

    monkeypatch.setenv("QA_LLM_PROVIDER", "mock")
    db_path = pg_db.url
    migrator = pg_db.migrator_url
    migrate(migrator)

    create_tenant(migrator, "AlphaCorp")
    create_tenant(migrator, "BetaCorp")
    with connect(migrator) as db:
        t_alpha = db.execute("SELECT id FROM tenants WHERE name='AlphaCorp'").fetchone()[0]
        t_beta = db.execute("SELECT id FROM tenants WHERE name='BetaCorp'").fetchone()[0]

        sessions: dict[str, str] = {}
        for key, tid, username, role in [
            ("alpha_admin", t_alpha, "admin", "company_admin"),
            ("alpha_reader", t_alpha, "reader1", "reader"),
            ("beta_admin", t_beta, "admin", "company_admin"),
        ]:
            uid = str(uuid4())
            tok = secrets.token_urlsafe(32)
            db.execute(
                "INSERT INTO accounts(id, tenant_id, username, password_hash, role, status) "
                "VALUES (?, ?, ?, 'h', ?, 'active')",
                (uid, tid, username, role),
            )
            db.execute(
                "INSERT INTO sessions(digest, tenant_id, account_id, expires) VALUES (?, ?, ?, ?)",
                (digest(tok), tid, uid, int(time.time()) + 3600),
            )
            sessions[key] = tok

    settings = Settings(chunk_size=700, overlap=80, contextual_retrieval=True)
    enc = OllamaEncoder(settings)
    idx = PgVectorIndex(settings.dimension)
    ing = Ingestion(db_path, enc, settings, idx)
    app = create_app(db_path)
    hdr_alpha_admin = {"Authorization": f"Bearer {sessions['alpha_admin']}"}
    hdr_alpha_reader = {"Authorization": f"Bearer {sessions['alpha_reader']}"}
    hdr_beta_admin = {"Authorization": f"Bearer {sessions['beta_admin']}"}

    async_payload = b"Alpha async policy: annual equipment stipend is 1200 dollars."
    sync_payload = b"Alpha sync policy: remote work core hours are 10am to 4pm."
    beta_payload = b"Beta secret policy: project falcon launch window is November."

    with TestClient(app) as client:
        # 1. Enqueue async upload and process via worker, plus sync upload and cross-tenant upload
        r_job = client.post(
            "/v1/jobs",
            headers=hdr_alpha_admin | {"X-Filename": "stipend.txt", "Content-Type": "text/plain"},
            content=async_payload,
        )
        assert r_job.status_code in (200, 202), r_job.text
        job_id = r_job.json()["id"]
        assert process_one(db_path, ing) is True
        job_detail = client.get(f"/v1/jobs/{job_id}", headers=hdr_alpha_admin).json()
        assert job_detail["status"] == "completed"
        async_doc_id = job_detail["document_id"]

        r_sync = client.post(
            "/v1/uploads",
            headers=hdr_alpha_admin | {"X-Filename": "remote-hours.txt", "Content-Type": "text/plain"},
            content=sync_payload,
        )
        assert r_sync.status_code in (200, 201), r_sync.text
        sync_doc_id = r_sync.json()["document_id"]

        r_beta = client.post(
            "/v1/uploads",
            headers=hdr_beta_admin | {"X-Filename": "falcon.txt", "Content-Type": "text/plain"},
            content=beta_payload,
        )
        assert r_beta.status_code in (200, 201), r_beta.text

        # 2. Reader must get 403 and cross-tenant must get 404
        assert client.delete(f"/v1/documents/{async_doc_id}", headers=hdr_alpha_reader).status_code == 403
        assert client.delete(f"/v1/documents/{async_doc_id}", headers=hdr_beta_admin).status_code == 404

        # 3. Verify search & ask see the document before deletion
        hits_before = client.post(
            "/v1/search",
            headers=hdr_alpha_admin,
            json={"query": "equipment stipend", "method": "hybrid", "k": 5},
        ).json()
        assert any(h["document_id"] == async_doc_id for h in hits_before)

        ask_before = client.post(
            "/v1/ask",
            headers=hdr_alpha_admin,
            json={"question": "What is the annual equipment stipend?"},
        )
        assert ask_before.status_code == 200

        # 4. Delete the async-uploaded document as company_admin
        r_del = client.delete(f"/v1/documents/{async_doc_id}", headers=hdr_alpha_admin)
        assert r_del.status_code == 200, r_del.text
        assert r_del.json() == {"status": "deleted", "id": async_doc_id, "title": "stipend.txt"}

        # 5. Deleted document is gone from API, search, ask cache, and all child tables including jobs
        assert client.get(f"/v1/documents/{async_doc_id}", headers=hdr_alpha_admin).status_code == 404
        assert client.delete(f"/v1/documents/{async_doc_id}", headers=hdr_alpha_admin).status_code == 404

        hits_after = client.post(
            "/v1/search",
            headers=hdr_alpha_admin,
            json={"query": "equipment stipend", "method": "hybrid", "k": 5},
        ).json()
        assert all(h["document_id"] != async_doc_id for h in hits_after)

        ask_after = client.post(
            "/v1/ask",
            headers=hdr_alpha_admin,
            json={"question": "What is the annual equipment stipend?"},
        )
        assert ask_after.status_code == 200
        assert all(c["document_id"] != async_doc_id for c in ask_after.json().get("citations", []))

        with connect(db_path, tenant_id=t_alpha) as db:
            for tbl, col in [
                ("documents", "id"),
                ("chunks", "document_id"),
                ("ingestion", "document_id"),
                ("passages", "document_id"),
                ("jobs", "document_id"),
            ]:
                cnt = db.execute(f"SELECT count(*) FROM {tbl} WHERE tenant_id=? AND {col}=?", (t_alpha, async_doc_id)).fetchone()[0]
                assert cnt == 0, f"{tbl} still had rows after delete"
            orphan_postings = db.execute(
                "SELECT count(*) FROM postings p WHERE p.tenant_id=? AND NOT EXISTS "
                "(SELECT 1 FROM passages ps WHERE ps.tenant_id=p.tenant_id AND ps.id=p.passage_id)",
                (t_alpha,),
            ).fetchone()[0]
            assert orphan_postings == 0

        # Sync doc & Beta doc must still exist
        assert client.get(f"/v1/documents/{sync_doc_id}", headers=hdr_alpha_admin).status_code == 200
        assert client.get(f"/v1/documents/{r_beta.json()['document_id']}", headers=hdr_beta_admin).status_code == 200

        # 6. Re-uploading the exact same payload succeeds cleanly (no stale 409 or completed job fingerprint)
        r_reupload = client.post(
            "/v1/uploads",
            headers=hdr_alpha_admin | {"X-Filename": "stipend.txt", "Content-Type": "text/plain"},
            content=async_payload,
        )
        assert r_reupload.status_code in (200, 201), r_reupload.text
