"""Comprehensive 3-tenant, 5-format (PDF, TXT, CSV, DOCX, PPTX) ingestion, failure taxonomy, security, and RAG test suite."""
from __future__ import annotations

import asyncio
from io import BytesIO
import logging
from pathlib import Path
import secrets
import time
from uuid import uuid4

import docx
import httpx
from pptx import Presentation
import pytest

from app.db import connect, create_tenant, digest, migrate
from app.embeddings import OllamaEncoder
from app.extraction import PipelineError
import app.extraction as extraction_mod
from app.ingestion import Ingestion
from app.jobs import process_one, submit
from app.main import create_app
from app.retrieval import PgVectorIndex
from app.settings import Settings

DEMO_PACK_ROOT = Path("/Users/gnanendhrajoy/Downloads/Expanded_Three_Company_Demo_Document_Pack")

COMPANIES: dict[str, dict] = {
    "GreenCart Logistics": {
        "dir": "GreenCart_Logistics",
        "files": [
            ("GreenCart_Logistics_Company_Operations_Handbook.pdf", "application/pdf"),
            ("GreenCart_Logistics_Detailed_Operating_Procedures.txt", "text/plain"),
            ("GreenCart_Logistics_Detailed_Operational_Records.csv", "text/csv"),
        ],
        "csv_question": "What is the exception_code and carrier for shipment GC-1002 in Vijayawada Hub?",
        "csv_expected": "VEHICLE_DELAY",
        "docx_fact": "GreenCart Logistics quarterly cold-chain calibration happens every 14 days at Hyderabad Hub.",
        "docx_question": "How often does GreenCart Logistics calibrate cold-chain equipment at Hyderabad Hub?",
        "pptx_fact": "GreenCart Logistics autonomous fleet expansion targets Zone D in Q3 2026.",
        "pptx_question": "Which zone does GreenCart Logistics autonomous fleet expansion target?",
    },
    "Northstar Analytics": {
        "dir": "Northstar_Analytics",
        "files": [
            ("Northstar_Analytics_Company_Operations_Handbook.pdf", "application/pdf"),
            ("Northstar_Analytics_Detailed_Operating_Procedures.txt", "text/plain"),
            ("Northstar_Analytics_Detailed_Operational_Records.csv", "text/csv"),
        ],
        "csv_question": "What is the value and quality_status for Northstar Analytics record NA-0001 Net Revenue?",
        "csv_expected": "516956",
        "docx_fact": "Northstar Analytics warehouse SLA requires dbt incremental models to finish by 05:00 UTC.",
        "docx_question": "By what time must Northstar Analytics dbt incremental models finish?",
        "pptx_fact": "Northstar Analytics executive telemetry dashboard refreshes every 30 minutes.",
        "pptx_question": "How frequently does the Northstar Analytics executive telemetry dashboard refresh?",
    },
    "Meridian HealthTech": {
        "dir": "Meridian_HealthTech",
        "files": [
            ("Meridian_HealthTech_Company_Operations_Handbook.pdf", "application/pdf"),
            ("Meridian_HealthTech_Detailed_Operating_Procedures.txt", "text/plain"),
            ("Meridian_HealthTech_Detailed_Operational_Records.csv", "text/csv"),
        ],
        "csv_question": "What is the assigned_team and priority for Meridian HealthTech case MH-2003?",
        "csv_expected": "Records Team",
        "docx_fact": "Meridian HealthTech portal administrative access reviews run every 45 days.",
        "docx_question": "How often do Meridian HealthTech portal administrative access reviews run?",
        "pptx_fact": "Meridian HealthTech HL7 bridge failover completes within 60 seconds.",
        "pptx_question": "Within how many seconds does Meridian HealthTech HL7 bridge failover complete?",
    },
}


def _make_docx_fixture(company: str, fact: str) -> bytes:
    d = docx.Document()
    d.core_properties.title = f"{company} Operations Supplement"
    d.add_heading(f"{company} Operational Supplement", level=1)
    d.add_paragraph(fact)
    tbl = d.add_table(rows=2, cols=2)
    tbl.cell(0, 0).text = "Company"
    tbl.cell(0, 1).text = "Verification"
    tbl.cell(1, 0).text = company
    tbl.cell(1, 1).text = "Approved"
    buf = BytesIO()
    d.save(buf)
    return buf.getvalue()


def _make_pptx_fixture(company: str, fact: str) -> bytes:
    prs = Presentation()
    prs.core_properties.title = f"{company} Architecture Deck"
    slide1 = prs.slides.add_slide(prs.slide_layouts[1])
    assert slide1.shapes.title is not None
    slide1.shapes.title.text = f"{company} Overview"
    slide1.placeholders[1].text_frame.text = f"Primary workspace presentation for {company}."  # type: ignore[attr-defined]  # python-pptx stub BaseShape omits text_frame
    slide2 = prs.slides.add_slide(prs.slide_layouts[1])
    assert slide2.shapes.title is not None
    slide2.shapes.title.text = f"{company} Operations Target"
    slide2.placeholders[1].text_frame.text = fact  # type: ignore[attr-defined]  # python-pptx stub BaseShape omits text_frame
    buf = BytesIO()
    prs.save(buf)
    return buf.getvalue()


@pytest.mark.skipif(not DEMO_PACK_ROOT.exists(), reason="Three-company demo pack directory not present on host")
def test_all_nine_demo_documents_plus_docx_pptx_across_three_tenants(pg_db, monkeypatch):
    monkeypatch.setenv("QA_LLM_PROVIDER", "mock")
    monkeypatch.setenv("QA_ASK_CACHE", "1")
    db_path = pg_db.url
    migrator = pg_db.migrator_url
    migrate(migrator)

    tenant_meta: dict[str, dict] = {}
    for company_name in COMPANIES:
        create_tenant(migrator, company_name)
        tok = secrets.token_urlsafe(32)
        uid = str(uuid4())
        with connect(migrator) as db:
            tid = db.execute("SELECT id FROM tenants WHERE name=?", (company_name,)).fetchone()[0]
            db.execute(
                "INSERT INTO accounts(id, tenant_id, username, password_hash, role, status) VALUES (?, ?, 'admin', 'h', 'company_admin', 'active')",
                (uid, tid),
            )
            db.execute(
                "INSERT INTO sessions(digest, tenant_id, account_id, expires) VALUES (?, ?, ?, ?)",
                (digest(tok), tid, uid, int(time.time()) + 3600),
            )
        tenant_meta[company_name] = {"tid": tid, "headers": {"Authorization": f"Bearer {tok}"}}

    settings = Settings(chunk_size=900, overlap=100, contextual_retrieval=True)
    enc = OllamaEncoder(settings)
    idx = PgVectorIndex(settings.dimension)
    ing = Ingestion(db_path, enc, settings, idx)
    app = create_app(db_path)

    async def exercise():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
            enqueued_count = 0
            docs_by_company: dict[str, dict[str, str]] = {name: {} for name in COMPANIES}

            # 1. Enqueue all 9 demo files (PDF, TXT, CSV per company) + DOCX & PPTX fixtures per company = 15 jobs
            for company_name, spec in COMPANIES.items():
                hdr = tenant_meta[company_name]["headers"]
                comp_dir = DEMO_PACK_ROOT / spec["dir"]
                for fname, mime in spec["files"]:
                    fpath = comp_dir / fname
                    assert fpath.is_file(), f"Missing demo file {fpath}"
                    r = await c.post(
                        "/v1/jobs",
                        headers=hdr | {"X-Filename": fname, "Content-Type": mime},
                        content=fpath.read_bytes(),
                    )
                    assert r.status_code == 202 and r.json()["status"] == "pending"
                    enqueued_count += 1

                docx_name = f"{spec['dir']}_Supplement.docx"
                r_dx = await c.post(
                    "/v1/jobs",
                    headers=hdr
                    | {
                        "X-Filename": docx_name,
                        "Content-Type": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                    },
                    content=_make_docx_fixture(company_name, spec["docx_fact"]),
                )
                assert r_dx.status_code == 202
                enqueued_count += 1

                pptx_name = f"{spec['dir']}_Deck.pptx"
                r_px = await c.post(
                    "/v1/jobs",
                    headers=hdr
                    | {
                        "X-Filename": pptx_name,
                        "Content-Type": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
                    },
                    content=_make_pptx_fixture(company_name, spec["pptx_fact"]),
                )
                assert r_px.status_code == 202
                enqueued_count += 1

            # 2. Drain background worker until all 15 jobs complete cleanly
            processed = 0
            while process_one(db_path, ing):
                processed += 1
            assert processed == enqueued_count == 15

            # 3. Validate job transitions, metadata persistence, chunking, indexing, and RAG citations per company
            for company_name, spec in COMPANIES.items():
                hdr = tenant_meta[company_name]["headers"]
                jobs = {j["filename"]: j for j in (await c.get("/v1/jobs", headers=hdr)).json()}
                assert len(jobs) == 5
                for fname, j in jobs.items():
                    assert j["status"] == "completed", f"{company_name} {fname} failed: {j['failure']}"
                    assert j["attempts"] == 1
                    assert j["document_id"] is not None
                    meta = (await c.get(f"/v1/documents/{j['document_id']}/metadata", headers=hdr)).json()
                    assert meta["status"] == "indexed"
                    assert meta["chunks"] >= 1
                    docs_by_company[company_name][fname] = j["document_id"]

                ref = {"rerank": True, "deduplicate": True, "contextual": True}

                # CSV RAG question + citation traceability
                csv_ans = (await c.post("/v1/ask", headers=hdr, json={"question": spec["csv_question"], "refinement": ref})).json()
                assert not csv_ans["insufficient_evidence"] and spec["csv_expected"] in csv_ans["answer"]
                assert any(cit["document_title"].endswith(".csv") for cit in csv_ans["citations"])

                # DOCX RAG question + citation traceability
                docx_ans = (await c.post("/v1/ask", headers=hdr, json={"question": spec["docx_question"], "refinement": ref})).json()
                assert not docx_ans["insufficient_evidence"]
                assert any(cit["document_title"].endswith(".docx") for cit in docx_ans["citations"])

                # PPTX Slide 2 citation preservation
                pptx_ans = (await c.post("/v1/ask", headers=hdr, json={"question": spec["pptx_question"], "refinement": ref})).json()
                assert not pptx_ans["insufficient_evidence"]
                assert any(cit["document_title"].endswith(".pptx") and cit["page_number"] == 2 for cit in pptx_ans["citations"])

                # PDF + TXT search smoke verification
                pdf_hits = (await c.post("/v1/search", headers=hdr, json={"query": f"{company_name} Operations Handbook", "method": "hybrid"})).json()
                assert any(h["title"].endswith(".pdf") for h in pdf_hits)
                txt_hits = (await c.post("/v1/search", headers=hdr, json={"query": f"{company_name} Operating Procedures", "method": "bm25"})).json()
                assert any(h["title"].endswith(".txt") for h in txt_hits)

                # Exact Reader-role regression, typo variant, synonym variant, and unsupported Reader-role abstention
                for r_q in (
                    "what was the Responsibilities of reader",
                    "responsibilites of reader",
                    "what are reader responsibilites",
                    "what was the role of reader",
                    "what can a reader do",
                    "what can a viewer access",
                    "what can a read only user access",
                    "What actions can a reader perform?",
                ):
                    r_ans = (await c.post("/v1/ask", headers=hdr, json={"question": r_q, "refinement": ref})).json()
                    assert r_ans["evidence_status"] == "supported" and not r_ans["insufficient_evidence"], f"Failed on {company_name} query {r_q}"
                    assert "cannot upload documents" in r_ans["answer"].lower()
                    assert any(cit["document_title"].endswith((".pdf", ".txt")) for cit in r_ans["citations"])

                roles_ans = (await c.post("/v1/ask", headers=hdr, json={"question": "what are the roles", "refinement": ref})).json()
                assert roles_ans["evidence_status"] == "supported" and not roles_ans["insufficient_evidence"]
                assert roles_ans["citations"]

                unsp_reader = (
                    await c.post(
                        "/v1/ask",
                        headers=hdr,
                        json={"question": "What is the annual salary of a reader in USD?", "refinement": ref},
                    )
                ).json()
                assert unsp_reader["insufficient_evidence"] is True and unsp_reader["citations"] == []

                # Insufficient evidence still abstains
                abst = (await c.post("/v1/ask", headers=hdr, json={"question": "What is the Martian orbital transfer window?"})).json()
                assert abst["insufficient_evidence"] is True and abst["citations"] == []

            # 4. Strict Cross-Tenant Isolation across all 3 tenants & AskCache
            gc_hdr = tenant_meta["GreenCart Logistics"]["headers"]
            na_hdr = tenant_meta["Northstar Analytics"]["headers"]
            mh_hdr = tenant_meta["Meridian HealthTech"]["headers"]

            na_csv_id = docs_by_company["Northstar Analytics"]["Northstar_Analytics_Detailed_Operational_Records.csv"]
            assert (await c.get(f"/v1/documents/{na_csv_id}", headers=gc_hdr)).status_code == 404
            assert (await c.get(f"/v1/documents/{na_csv_id}", headers=mh_hdr)).status_code == 404

            # Cached answer in Northstar must not leak when GreenCart asks identical question
            gc_leak = (await c.post("/v1/ask", headers=gc_hdr, json={"question": COMPANIES["Northstar Analytics"]["csv_question"]})).json()
            assert gc_leak["insufficient_evidence"] is True and gc_leak["citations"] == []
            mh_leak = (await c.post("/v1/ask", headers=mh_hdr, json={"question": COMPANIES["GreenCart Logistics"]["csv_question"]})).json()
            assert mh_leak["insufficient_evidence"] is True and mh_leak["citations"] == []
            na_leak = (await c.post("/v1/ask", headers=na_hdr, json={"question": COMPANIES["Meridian HealthTech"]["csv_question"]})).json()
            assert na_leak["insufficient_evidence"] is True and na_leak["citations"] == []

    asyncio.run(exercise())


def test_structured_error_codes_and_stage_isolation(pg_db, monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="uvicorn.error.phase2")
    db_path = pg_db.url
    migrate(pg_db.migrator_url)
    create_tenant(pg_db.migrator_url, "TaxoTenant")
    with connect(pg_db.migrator_url) as db:
        tid = db.execute("SELECT id FROM tenants WHERE name='TaxoTenant'").fetchone()[0]

    settings = Settings()
    enc = OllamaEncoder(settings)
    idx = PgVectorIndex(settings.dimension)

    # 1. UNSUPPORTED_FILE_TYPE rejected upfront at submit()
    with pytest.raises(PipelineError) as e_type:
        submit(db_path, tid, "malware.exe", "application/octet-stream", b"MZ")
    assert e_type.value.status == 415 and e_type.value.code == "UNSUPPORTED_FILE_TYPE"

    # 2. FILE_TOO_LARGE rejected upfront at submit()
    with pytest.raises(PipelineError) as e_big:
        submit(db_path, tid, "big.csv", "text/csv", b"a,b\n1,2\n", max_bytes=4)
    assert e_big.value.status == 413 and e_big.value.code == "FILE_TOO_LARGE"

    # 3. EMPTY_EXTRACTION marks failed with [EMPTY_EXTRACTION]
    ing = Ingestion(db_path, enc, settings, idx)
    empty_txt = submit(db_path, tid, "blank.txt", "text/plain", b"   \n  ")
    assert process_one(db_path, ing)
    with connect(db_path, tenant_id=tid) as db:
        r_emp = dict(db.execute("SELECT status, failure, document_id FROM jobs WHERE id=?", (empty_txt["id"],)).fetchone())
    assert r_emp["status"] == "failed" and r_emp["document_id"] is None
    assert r_emp["failure"].startswith("[EMPTY_EXTRACTION]")

    # 4. STORAGE_READ_FAILED when payload is missing on claimed pending job
    ghost = submit(db_path, tid, "ghost.csv", "text/csv", b"a,b\n1,2\n")
    with connect(db_path, tenant_id=tid) as db:
        db.execute("UPDATE jobs SET payload=NULL WHERE id=?", (ghost["id"],))
    assert process_one(db_path, ing)
    with connect(db_path, tenant_id=tid) as db:
        r_ghost = dict(db.execute("SELECT status, failure FROM jobs WHERE id=?", (ghost["id"],)).fetchone())
    assert r_ghost["status"] == "failed" and r_ghost["failure"].startswith("[STORAGE_READ_FAILED]")

    # 5. PARSER_NOT_REGISTERED when DOCX runtime dependency is unavailable
    monkeypatch.setattr(extraction_mod, "DocxDocument", None)
    missing_dep = submit(
        db_path,
        tid,
        "missing_dep.docx",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        b"PK\x03\x04placeholder",
    )
    assert process_one(db_path, ing)
    with connect(db_path, tenant_id=tid) as db:
        r_dep = dict(db.execute("SELECT status, failure FROM jobs WHERE id=?", (missing_dep["id"],)).fetchone())
    assert r_dep["status"] == "failed" and r_dep["failure"].startswith("[PARSER_NOT_REGISTERED]")
    monkeypatch.undo()

    # 6. CHUNK_GENERATION_FAILED / EMBEDDING_FAILED / INDEXING_FAILED never mark document indexed
    class BoomChunker:
        def split(self, doc_id, pages):
            raise RuntimeError("chunk crash")

    ing_chunk_err = Ingestion(db_path, enc, settings, idx)
    ing_chunk_err.chunker = BoomChunker()  # type: ignore[assignment]
    c_job = submit(db_path, tid, "c_err.csv", "text/csv", b"k,v\nx,1\n")
    assert process_one(db_path, ing_chunk_err)
    assert process_one(db_path, ing_chunk_err)
    assert process_one(db_path, ing_chunk_err)
    with connect(db_path, tenant_id=tid) as db:
        rc = dict(db.execute("SELECT status, failure, document_id FROM jobs WHERE id=?", (c_job["id"],)).fetchone())
    assert rc["status"] == "failed" and rc["document_id"] is None and "[CHUNK_GENERATION_FAILED]" in rc["failure"]

    class BoomEncoder:
        identity = "boom:1"
        def embed(self, texts):
            raise RuntimeError("encoder down")

    ing_emb_err = Ingestion(db_path, BoomEncoder(), settings, idx)  # type: ignore[arg-type]
    e_job = submit(db_path, tid, "e_err.csv", "text/csv", b"k,v\ny,2\n")
    for _ in range(3):
        assert process_one(db_path, ing_emb_err)
    with connect(db_path, tenant_id=tid) as db:
        re_row = dict(db.execute("SELECT status, failure, document_id FROM jobs WHERE id=?", (e_job["id"],)).fetchone())
        doc_rows = db.execute("SELECT count(*) FROM documents WHERE tenant_id=?", (tid,)).fetchone()[0]
    assert re_row["status"] == "failed" and re_row["document_id"] is None and "[EMBEDDING_FAILED]" in re_row["failure"]
    assert doc_rows == 0

    class BoomIndex:
        def write(self, db, tenant, doc, passages, vectors):
            raise RuntimeError("index write failed")
        def dense(self, *a, **kw):
            return []

    ing_idx_err = Ingestion(db_path, enc, settings, BoomIndex())  # type: ignore[arg-type]
    i_job = submit(db_path, tid, "i_err.csv", "text/csv", b"k,v\nz,3\n")
    for _ in range(3):
        assert process_one(db_path, ing_idx_err)
    with connect(db_path, tenant_id=tid) as db:
        ri_row = dict(db.execute("SELECT status, failure, document_id FROM jobs WHERE id=?", (i_job["id"],)).fetchone())
        doc_rows_after = db.execute("SELECT count(*) FROM documents WHERE tenant_id=?", (tid,)).fetchone()[0]
    assert ri_row["status"] == "failed" and ri_row["document_id"] is None and "[INDEXING_FAILED]" in ri_row["failure"]
    assert doc_rows_after == 0, "Failed indexing must roll back document row cleanly"
