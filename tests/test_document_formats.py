"""End-to-end tests for DOCX, PPTX, and CSV validation, parsing, security, worker jobs, and RAG retrieval."""
from __future__ import annotations

from io import BytesIO
import logging
import secrets
import time
from uuid import uuid4
import zipfile

import docx
import httpx
import psycopg
from pptx import Presentation
from pptx.util import Inches
import pytest

from app.db import connect, create_tenant, migrate
from app.embeddings import OllamaEncoder
from app.extraction import Loader, PipelineError, RecursiveChunker
from app.ingestion import Ingestion
from app.jobs import process_one, submit
from app.main import create_app
from app.retrieval import PgVectorIndex
from app.settings import Settings


def _make_docx(
    *,
    heading: str = "Security Architecture",
    paragraphs: list[str] | None = None,
    table_rows: list[list[str]] | None = None,
    title: str = "Architecture Spec",
) -> bytes:
    doc = docx.Document()
    doc.core_properties.title = title
    doc.core_properties.author = "Platform Team"
    if heading:
        doc.add_heading(heading, level=1)
    for text in (paragraphs or ["Zero trust tenant isolation uses Forced RLS."]):
        doc.add_paragraph(text)
    if table_rows:
        tbl = doc.add_table(rows=len(table_rows), cols=len(table_rows[0]))
        for r_idx, row in enumerate(table_rows):
            for c_idx, val in enumerate(row):
                tbl.cell(r_idx, c_idx).text = val
    doc.add_paragraph("Conclusion paragraph follows the summary table.")
    buf = BytesIO()
    doc.save(buf)
    return buf.getvalue()


def _make_pptx(slides_spec: list[dict]) -> bytes:
    prs = Presentation()
    prs.core_properties.title = "Quarterly Review"
    prs.core_properties.author = "Engineering"
    blank_layout = prs.slide_layouts[6]
    title_layout = prs.slide_layouts[1]
    for spec in slides_spec:
        if spec.get("empty"):
            prs.slides.add_slide(blank_layout)
            continue
        slide = prs.slides.add_slide(title_layout if spec.get("title") else blank_layout)
        if spec.get("title"):
            assert slide.shapes.title is not None
            slide.shapes.title.text = spec["title"]
            placeholder = slide.placeholders[1]
            placeholder.text_frame.text = spec.get("body", "")  # type: ignore[attr-defined]  # python-pptx stub BaseShape omits text_frame
        elif spec.get("body"):
            tb = slide.shapes.add_textbox(Inches(1), Inches(1), Inches(4), Inches(1))
            tb.text_frame.text = spec["body"]
        if spec.get("grouped_texts"):
            grp = slide.shapes.add_group_shape()
            for idx, txt in enumerate(spec["grouped_texts"]):
                box = grp.shapes.add_textbox(Inches(1), Inches(1 + idx), Inches(3), Inches(0.5))
                box.text_frame.text = txt
        if spec.get("table"):
            rows = spec["table"]
            tbl = slide.shapes.add_table(len(rows), len(rows[0]), Inches(1), Inches(2), Inches(6), Inches(2)).table
            for r_i, row in enumerate(rows):
                for c_i, val in enumerate(row):
                    tbl.cell(r_i, c_i).text = val
    buf = BytesIO()
    prs.save(buf)
    return buf.getvalue()


def _make_zip(entries: dict[str, bytes]) -> bytes:
    buf = BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, content in entries.items():
            zf.writestr(name, content)
    return buf.getvalue()


def test_docx_extraction_order_tables_headings_and_empty_handling():
    settings = Settings(chunk_size=600, overlap=80)
    loader = Loader(settings)
    data = _make_docx(
        heading="Retention Policy",
        paragraphs=["", "   ", "Customer backups expire after 90 days."],
        table_rows=[
            ["Tier", "Retention", "Owner"],
            ["Gold", "365 days", "OpsTeam"],
            ["Standard", "90 days", "Support"],
        ],
    )
    src = loader.load(
        "policy.docx",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        data,
    )
    joined = "\n\n".join(src.pages)
    assert src.metadata["title"] == "Architecture Spec"
    assert src.metadata["author"] == "Platform Team"
    assert "# Retention Policy" in joined
    assert "Table Row 1: Tier=Gold; Retention=365 days; Owner=OpsTeam" in joined
    assert "Table Row 2: Tier=Standard; Retention=90 days; Owner=Support" in joined
    # Document order preserved: intro -> table -> conclusion
    assert joined.index("90 days.") < joined.index("Table Row 1") < joined.index("Conclusion paragraph")

    empty_doc = docx.Document()
    empty_doc.add_paragraph("   ")
    buf = BytesIO()
    empty_doc.save(buf)
    with pytest.raises(PipelineError) as err:
        loader.load(
            "empty.docx",
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            buf.getvalue(),
        )
    assert err.value.status == 422


def test_pptx_slides_order_groups_tables_no_duplication_and_empty_slide_numbering():
    loader = Loader(Settings())
    data = _make_pptx([
        {
            "title": "Introduction Slide",
            "body": "Multi-tenant RAG supports isolated workspaces.",
            "grouped_texts": ["Grouped Box Alpha", "Grouped Box Beta"],
        },
        {"empty": True},
        {
            "title": "Architecture Metrics",
            "body": "P95 latency stays under 180ms.",
            "table": [["Component", "SLA"], ["API Gateway", "99.95%"]],
        },
    ])
    src = loader.load(
        "deck.pptx",
        "application/vnd.openxmlformats-officedocument.presentationml.presentation",
        data,
    )
    assert src.metadata["title"] == "Quarterly Review"
    assert len(src.pages) == 3
    assert src.pages[0].startswith("Slide 1: Introduction Slide\n\n")
    # Slide title must appear exactly once
    assert src.pages[0].count("Introduction Slide") == 1
    assert "Grouped Box Alpha" in src.pages[0] and "Grouped Box Beta" in src.pages[0]
    # Slide 2 is empty, preserving Slide 3 at index 2 (page 3)
    assert src.pages[1] == ""
    assert src.pages[2].startswith("Slide 3: Architecture Metrics\n\n")
    assert "Table Row 1: Component=API Gateway; SLA=99.95%" in src.pages[2]

    all_empty = _make_pptx([{"empty": True}, {"empty": True}])
    with pytest.raises(PipelineError) as err:
        loader.load(
            "blank.pptx",
            "application/vnd.openxmlformats-officedocument.presentationml.presentation",
            all_empty,
        )
    assert err.value.status == 422


def test_csv_formats_delimiters_bom_quotes_headerless_and_chunking():
    settings = Settings(chunk_size=1000, overlap=120)
    loader = Loader(settings)
    chunker = RecursiveChunker(settings)

    bom_csv = (
        '\ufeff"Order ID",Region,Notes,Formula\r\n'
        'ORD-101,South,"Line one\nLine two, quoted ""ok""",=CMD("calc")\r\n'
        "ORD-102,,Pending review,\r\n"
    ).encode("utf-8")
    src = loader.load("orders.csv", "text/csv", bom_csv)
    assert src.metadata["has_header"] == "true"
    assert src.metadata["delimiter"] == "comma"
    assert src.metadata["records"] == "2"
    text = "\n\n".join(src.pages)
    assert 'Record 1: Order ID=ORD-101; Region=South; Notes=Line one Line two, quoted "ok"; Formula==CMD("calc")' in text
    assert "Record 2: Order ID=ORD-102; Region=; Notes=Pending review; Formula=" in text

    # Quoted commas on single line + clean UTF-8 without BOM
    comma_csv = (
        'Carrier,Hub,Cost\n'
        '"GreenCart, North","Zone 1, Bay 4","1,250.00"\n'
    ).encode("utf-8")
    comma_src = loader.load("routes.csv", "text/csv", comma_csv)
    assert comma_src.pages[0] == "Record 1: Carrier=GreenCart, North; Hub=Zone 1, Bay 4; Cost=1,250.00"

    # Client OS MIME variants (e.g. Windows application/vnd.ms-excel and application/csv) and semicolon delimiter
    semi_csv = "Account;Plan;Seats\nNorthstar;Enterprise;450\n".encode("utf-8")
    semi_src = loader.load("accounts.csv", "application/vnd.ms-excel", semi_csv)
    assert semi_src.metadata["delimiter"] == "semicolon"
    assert "Record 1: Account=Northstar; Plan=Enterprise; Seats=450" in semi_src.pages[0]
    app_csv_src = loader.load("accounts2.csv", "application/csv", semi_csv)
    assert "Record 1: Account=Northstar; Plan=Enterprise; Seats=450" in app_csv_src.pages[0]
    plain_csv_src = loader.load("accounts3.csv", "text/plain", semi_csv)
    assert "Record 1: Account=Northstar; Plan=Enterprise; Seats=450" in plain_csv_src.pages[0]

    # Headerless CSV must not invent column names
    headerless = b"ORD-901,East,Delivered\nORD-902,West,Cancelled\n"
    hl_src = loader.load("raw.csv", "text/csv", headerless)
    assert hl_src.metadata["has_header"] == "false"
    assert "Record 1: Column 1=ORD-901; Column 2=East; Column 3=Delivered" in hl_src.pages[0]

    # Multi-page chunking keeps every Record N: header=value intact within a chunk
    many_rows = ["Order ID,Region,Status"] + [
        f"ORD-{idx:04d},Region-{idx % 5},Delivered-batch-{idx}" for idx in range(1, 61)
    ]
    large_csv = "\n".join(many_rows).encode("utf-8")
    big_src = loader.load("bulk.csv", "text/csv", large_csv)
    assert len(big_src.pages) > 1
    chunks = chunker.split(str(uuid4()), big_src.pages)
    assert chunks
    for ch in chunks:
        for line in [seg for seg in ch.content.split("\n\n") if seg.strip()]:
            assert line.startswith("Record ") and "Order ID=" in line and "Status=" in line


def test_format_validation_security_zip_bombs_traversal_and_malformed_inputs():
    loader = Loader(Settings(max_bytes=4_194_304, max_chars=200_000))
    docx_mime = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    pptx_mime = "application/vnd.openxmlformats-officedocument.presentationml.presentation"

    # Spoofed MIME / mismatched extensions
    with pytest.raises(PipelineError) as e1:
        loader.load("notes.docx", "text/plain", b"hello")
    assert e1.value.status == 415
    with pytest.raises(PipelineError) as e2:
        loader.load("data.csv", "application/pdf", b"a,b\n1,2\n")
    assert e2.value.status == 415
    with pytest.raises(PipelineError) as e3:
        loader.load("zipped.docx", "application/zip", _make_zip({"a.txt": b"x"}))
    assert e3.value.status == 415

    # Arbitrary ZIP disguised as .docx or .pptx -> 422 package structure rejection
    fake_zip = _make_zip({"hello.txt": b"not an office package"})
    for name, mime in [("fake.docx", docx_mime), ("fake.pptx", pptx_mime)]:
        with pytest.raises(PipelineError) as err:
            loader.load(name, mime, fake_zip)
        assert err.value.status == 422

    # Path traversal in archive
    traversal_zip = _make_zip({
        "[Content_Types].xml": b"<Types/>",
        "word/document.xml": b"<doc/>",
        "../../etc/passwd": b"root:x:0:0",
    })
    with pytest.raises(PipelineError) as trav_err:
        loader.load("evil.docx", docx_mime, traversal_zip)
    assert trav_err.value.status == 422

    # OLE2 encrypted Office binary signature rejected safely
    with pytest.raises(PipelineError) as ole_err:
        loader.load("protected.docx", docx_mime, b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 64)
    assert ole_err.value.status == 422

    # ZIP bomb (> 50 MB uncompressed inside small 4MB upload)
    bomb_zip = _make_zip({
        "[Content_Types].xml": b"<Types/>",
        "word/document.xml": b"<doc/>",
        "word/media/huge.bin": b"A" * (52 * 1024 * 1024),
    })
    with pytest.raises(PipelineError) as bomb_err:
        loader.load("bomb.docx", docx_mime, bomb_zip)
    assert bomb_err.value.status == 422

    # Malformed CSV cases: unclosed quote, ragged columns, invalid UTF-8, binary bytes, header-only/empty
    for bad_csv in [
        b'col1,col2\n"unclosed,val\n',
        b"col1,col2\na,b\nc,d,e\n",
        b"\xff\xfe\x00\x00",
        b"col1,col2\nval1,val\x002\n",
        b"   \n  \n",
    ]:
        with pytest.raises(PipelineError) as csv_err:
            loader.load("bad.csv", "text/csv", bad_csv)
        assert csv_err.value.status == 422


def test_end_to_end_worker_rag_citations_isolation_and_deletion(pg_db, monkeypatch):
    monkeypatch.setenv("QA_LLM_PROVIDER", "mock")
    db_path = pg_db.url
    migrator = pg_db.migrator_url
    migrate(migrator)

    tokens: dict[str, tuple[str, str]] = {}
    for name in ("FormatCorp", "RivalCorp"):
        create_tenant(migrator, name)
        tok = secrets.token_urlsafe(32)
        uid = str(uuid4())
        with connect(migrator) as db:
            tid = db.execute("SELECT id FROM tenants WHERE name=?", (name,)).fetchone()[0]
            db.execute(
                "INSERT INTO accounts(id, tenant_id, username, password_hash, role, status) "
                "VALUES (?, ?, 'admin', 'h', 'company_admin', 'active')",
                (uid, tid),
            )
            db.execute(
                "INSERT INTO sessions(digest, tenant_id, account_id, expires) VALUES (?, ?, ?, ?)",
                (
                    __import__("app.db", fromlist=["digest"]).digest(tok),
                    tid,
                    uid,
                    int(time.time()) + 3600,
                ),
            )
        tokens[name] = (tid, tok)

    settings = Settings(chunk_size=700, overlap=80, contextual_retrieval=True)
    enc = OllamaEncoder(settings)
    idx = PgVectorIndex(settings.dimension)
    ing = Ingestion(db_path, enc, settings, idx)
    app = create_app(db_path)

    hdr_a = {"Authorization": f"Bearer {tokens['FormatCorp'][1]}"}
    hdr_b = {"Authorization": f"Bearer {tokens['RivalCorp'][1]}"}

    docx_bytes = _make_docx(
        heading="Disaster Recovery",
        paragraphs=["Recovery Time Objective for Tier 1 databases is 15 minutes."],
        table_rows=[["Service", "RTO", "Region"], ["BillingDB", "15m", "us-east-1"]],
    )
    pptx_bytes = _make_pptx([
        {"title": "Platform Intro", "body": "Control plane manages tenant provisioning."},
        {"empty": True},
        {
            "title": "Q4 Storage Roadmap",
            "body": "Cold snapshots move to GlacierVault after 180 days.",
            "grouped_texts": ["Encryption uses AES256-GCM keys."],
        },
    ])
    csv_bytes = (
        "Incident ID,Severity,Resolution\n"
        "INC-404,Critical,Failover to standby cluster completed in 9 minutes\n"
    ).encode("utf-8")

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            # 1. Enqueue DOCX, PPTX, CSV via async /v1/jobs + invalid corrupt DOCX
            r_docx = await client.post(
                "/v1/jobs",
                headers=hdr_a
                | {
                    "X-Filename": "dr-plan.docx",
                    "Content-Type": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                },
                content=docx_bytes,
            )
            r_pptx = await client.post(
                "/v1/jobs",
                headers=hdr_a
                | {
                    "X-Filename": "roadmap.pptx",
                    "Content-Type": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
                },
                content=pptx_bytes,
            )
            r_csv = await client.post(
                "/v1/jobs",
                headers=hdr_a | {"X-Filename": "incidents.csv", "Content-Type": "text/csv"},
                content=csv_bytes,
            )
            r_bad = await client.post(
                "/v1/jobs",
                headers=hdr_a
                | {
                    "X-Filename": "corrupt.docx",
                    "Content-Type": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                },
                content=b"not-a-zip-at-all",
            )
            assert r_docx.status_code == 202
            assert r_pptx.status_code == 202
            assert r_csv.status_code == 202
            assert r_bad.status_code == 202

            for _ in range(4):
                assert process_one(db_path, ing)

            jobs = {j["filename"]: j for j in (await client.get("/v1/jobs", headers=hdr_a)).json()}
            assert jobs["dr-plan.docx"]["status"] == "completed"
            assert jobs["roadmap.pptx"]["status"] == "completed"
            assert jobs["incidents.csv"]["status"] == "completed"
            assert jobs["corrupt.docx"]["status"] == "failed"
            assert jobs["corrupt.docx"]["document_id"] is None

            # Re-uploading identical DOCX deduplicates cleanly without creating duplicate chunks
            before_count = (await client.get(f"/v1/documents/{jobs['dr-plan.docx']['document_id']}/metadata", headers=hdr_a)).json()["chunks"]
            r_dup = await client.post(
                "/v1/jobs",
                headers=hdr_a
                | {
                    "X-Filename": "dr-plan.docx",
                    "Content-Type": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                },
                content=docx_bytes,
            )
            assert r_dup.json()["id"] == r_docx.json()["id"]
            after_count = (await client.get(f"/v1/documents/{jobs['dr-plan.docx']['document_id']}/metadata", headers=hdr_a)).json()["chunks"]
            assert after_count == before_count

            # 2. Verify sync upload also works for TXT & CSV regression
            r_txt = await client.post(
                "/v1/uploads",
                headers=hdr_a | {"X-Filename": "readme.txt", "Content-Type": "text/plain"},
                content=b"On-call escalation page runs 24x7.",
            )
            assert r_txt.status_code == 201 and r_txt.json()["status"] == "indexed"

            # 3. Storage retrieval + Search & RAG Ask across DOCX, PPTX (preserving slide 3), and CSV
            csv_doc_id = jobs["incidents.csv"]["document_id"]
            stored_csv = (await client.get(f"/v1/documents/{csv_doc_id}", headers=hdr_a)).json()
            assert "Record 1: Incident ID=INC-404; Severity=Critical; Resolution=Failover to standby cluster completed in 9 minutes" in stored_csv["text"]
            meta_csv = (await client.get(f"/v1/documents/{csv_doc_id}/metadata", headers=hdr_a)).json()
            assert meta_csv["filename"] == "incidents.csv"
            assert meta_csv["media_type"] == "text/csv"
            assert meta_csv["metadata"]["records"] == "1"
            assert meta_csv["chunks"] >= 1

            ask_docx = await client.post("/v1/ask", headers=hdr_a, json={"question": "What is the BillingDB RTO in Disaster Recovery?"})
            assert ask_docx.status_code == 200
            docx_payload = ask_docx.json()
            assert not docx_payload["insufficient_evidence"]
            assert any(c["document_title"] == "dr-plan.docx" for c in docx_payload["citations"])

            ask_pptx = await client.post("/v1/ask", headers=hdr_a, json={"question": "Where do cold snapshots move in Q4 Storage Roadmap?"})
            assert ask_pptx.status_code == 200
            pptx_payload = ask_pptx.json()
            assert not pptx_payload["insufficient_evidence"]
            assert any(c["document_title"] == "roadmap.pptx" and c["page_number"] == 3 for c in pptx_payload["citations"])

            ask_csv = await client.post("/v1/ask", headers=hdr_a, json={"question": "How was incident INC-404 resolved?"})
            assert ask_csv.status_code == 200
            csv_payload = ask_csv.json()
            assert not csv_payload["insufficient_evidence"]
            assert any(c["document_title"] == "incidents.csv" for c in csv_payload["citations"])

            # 4. Strict Tenant B isolation
            assert (await client.get("/v1/documents", headers=hdr_b)).json() == []
            assert (await client.get(f"/v1/documents/{jobs['incidents.csv']['document_id']}", headers=hdr_b)).status_code == 404
            b_ask = (await client.post("/v1/ask", headers=hdr_b, json={"question": "GlacierVault or INC-404?"})).json()
            assert b_ask["insufficient_evidence"] is True and b_ask["citations"] == []

            # 5. Indexing guard (409 when already indexed) & cascading document cleanup clear searchable passages
            csv_doc_id = jobs["incidents.csv"]["document_id"]
            already = await client.post(f"/v1/documents/{csv_doc_id}/index", headers=hdr_a)
            assert already.status_code == 409
            tid_a = tokens["FormatCorp"][0]
            with connect(db_path, tenant_id=tid_a) as db:
                db.execute("DELETE FROM jobs WHERE tenant_id=? AND document_id=?", (tid_a, csv_doc_id))
                db.execute("DELETE FROM ingestion WHERE tenant_id=? AND document_id=?", (tid_a, csv_doc_id))
                db.execute("DELETE FROM chunks WHERE tenant_id=? AND document_id=?", (tid_a, csv_doc_id))
                db.execute("DELETE FROM documents WHERE tenant_id=? AND id=?", (tid_a, csv_doc_id))
            search_after_del = (
                await client.post("/v1/search", headers=hdr_a, json={"query": "INC-404 standby cluster", "method": "bm25"})
            ).json()
            assert all(hit["document_id"] != csv_doc_id for hit in search_after_del)

    import asyncio
    asyncio.run(scenario())


def test_csv_failed_job_observability_storage_vs_parser_and_recovery(pg_db, caplog):
    caplog.set_level(logging.INFO, logger="uvicorn.error.phase2")
    db_path = pg_db.url
    migrate(pg_db.migrator_url)
    create_tenant(pg_db.migrator_url, "GreenCart Logistics")
    with connect(pg_db.migrator_url) as db:
        tid = db.execute("SELECT id FROM tenants WHERE name='GreenCart Logistics'").fetchone()[0]

    settings = Settings()
    ing = Ingestion(db_path, OllamaEncoder(settings), settings, PgVectorIndex(settings.dimension))

    # 1. Malformed CSV reports specific actionable failure, never raw cell values or opaque text
    bad_csv = b"OrderID,SecretCell\n1,TOP_SECRET_ROW_VALUE,extra_col\n"
    bad_job = submit(db_path, tid, "bad_ops.csv", "text/csv", bad_csv)
    assert process_one(db_path, ing)
    with connect(db_path, tenant_id=tid) as db:
        bad_row = dict(db.execute("SELECT status, attempts, failure, payload FROM jobs WHERE id=?", (bad_job["id"],)).fetchone())
    assert bad_row["status"] == "failed" and bad_row["attempts"] == 1 and bad_row["payload"] is None
    assert "[INVALID_FILE_CONTENT] Malformed CSV row 2" in bad_row["failure"]
    assert "TOP_SECRET_ROW_VALUE" not in bad_row["failure"]
    assert "TOP_SECRET_ROW_VALUE" not in caplog.text
    assert "INVALID_FILE_CONTENT" in caplog.text

    # 2. Storage error vs unexpected worker exception logging + safe transient retry without duplicates
    valid_csv = b"RouteID,Status\nRT-01,Delivered\n"
    retry_job = submit(db_path, tid, "routes.csv", "text/csv", valid_csv)
    ing_flaky = Ingestion(db_path, OllamaEncoder(settings), settings, PgVectorIndex(settings.dimension))
    orig_upload = ing_flaky.upload
    calls = {"n": 0}

    def flaky_storage_then_ok(t, fn, m, d):
        calls["n"] += 1
        if calls["n"] == 1:
            raise psycopg.OperationalError("database is locked SENSITIVE_SECRET_TOKEN")
        return orig_upload(t, fn, m, d)

    ing_flaky.upload = flaky_storage_then_ok  # type: ignore[method-assign]
    assert process_one(db_path, ing_flaky)
    with connect(db_path, tenant_id=tid) as db:
        mid = dict(db.execute("SELECT status, attempts, failure FROM jobs WHERE id=?", (retry_job["id"],)).fetchone())
    assert mid == {"status": "pending", "attempts": 1, "failure": "[STORAGE_READ_FAILED] Temporary storage error"}
    assert "SENSITIVE_SECRET_TOKEN" not in caplog.text
    assert "worker_storage_error" in caplog.text

    # Attempt 2 succeeds with zero duplicate chunks
    assert process_one(db_path, ing_flaky)
    with connect(db_path, tenant_id=tid) as db:
        done = dict(db.execute("SELECT status, attempts, document_id, failure FROM jobs WHERE id=?", (retry_job["id"],)).fetchone())
        passage_count = db.execute("SELECT count(*) FROM passages WHERE tenant_id=? AND document_id=?", (tid, done["document_id"])).fetchone()[0]
    assert done["status"] == "completed" and done["attempts"] == 2 and done["failure"] is None
    assert passage_count == 1

    # Unexpected exception logs safe traceback frames without secret exception string
    unexp = submit(db_path, tid, "boom.csv", "text/csv", b"A,B\n1,2\n")
    ing_boom = Ingestion(db_path, OllamaEncoder(settings), settings, PgVectorIndex(settings.dimension))
    ing_boom.upload = lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("DO_NOT_LEAK_TOKEN"))  # type: ignore[method-assign]
    assert process_one(db_path, ing_boom)
    assert "worker_job_exception" in caplog.text and "flaky" not in unexp["id"]
    assert "DO_NOT_LEAK_TOKEN" not in caplog.text

    # 3. Real-world recovery: previously failed CSV job row (payload=NULL) recovers cleanly when re-submitted
    rec_csv = b"Shipment,State\nSHP-77,Cleared\n"
    first = submit(db_path, tid, "GreenCart_Logistics_Detailed_Operational_Records.csv", "text/csv", rec_csv)
    with connect(db_path, tenant_id=tid) as db:
        db.execute(
            "UPDATE jobs SET status='failed', attempts=1, failure='Invalid document', payload=NULL, document_id=NULL WHERE id=?",
            (first["id"],),
        )
    requeued = submit(db_path, tid, "GreenCart_Logistics_Detailed_Operational_Records.csv", "text/csv", rec_csv)
    assert requeued["id"] == first["id"] and requeued["status"] == "pending"
    assert process_one(db_path, ing)
    with connect(db_path, tenant_id=tid) as db:
        rec_done = dict(db.execute("SELECT status, attempts, document_id, failure FROM jobs WHERE id=?", (first["id"],)).fetchone())
    assert rec_done["status"] == "completed" and rec_done["attempts"] == 1 and rec_done["document_id"] and rec_done["failure"] is None


def test_unified_dedup_encodings_reindex_and_observability(pg_db, monkeypatch, caplog):
    import asyncio
    import logging
    import secrets
    caplog.set_level(logging.INFO, logger="uvicorn.error.phase2")
    monkeypatch.setenv("QA_LLM_PROVIDER", "mock")
    db_path = pg_db.url
    migrator = pg_db.migrator_url
    migrate(migrator)

    from app.db import digest
    tenants = {}
    for name in ("UnifiedAlpha", "UnifiedBeta"):
        create_tenant(migrator, name)
        tok = secrets.token_urlsafe(32)
        uid = str(uuid4())
        with connect(migrator) as db:
            tid = db.execute("SELECT id FROM tenants WHERE name=?", (name,)).fetchone()[0]
            db.execute("INSERT INTO accounts(id, tenant_id, username, password_hash, role, status) VALUES (?, ?, 'admin', 'h', 'company_admin', 'active')", (uid, tid))
            db.execute("INSERT INTO sessions(digest, tenant_id, account_id, expires) VALUES (?, ?, ?, ?)", (digest(tok), tid, uid, int(time.time()) + 3600))
        tenants[name] = (tid, tok)

    settings = Settings(chunk_size=700, overlap=80, contextual_retrieval=True)
    loader = Loader(settings)
    # Common TXT encodings: UTF-8 BOM and UTF-16 BOM, while invalid UTF-8 / NUL-containing binary still fails
    utf16_bytes = "Headline\r\nCafé budget is 50 dollars.".encode("utf-16")
    utf8_bom_bytes = "\ufeffRésumé policy — approved.".encode("utf-8")
    assert "Café budget" in loader.load("u16.txt", "text/plain", utf16_bytes).pages[0]
    assert "Résumé policy" in loader.load("utf8bom.txt", "text/plain", utf8_bom_bytes).pages[0]
    for bad_txt in (b"abc\x00def", b"\xff"):
        with pytest.raises(PipelineError):
            loader.load("bin.txt", "text/plain", bad_txt)

    enc = OllamaEncoder(settings)
    idx = PgVectorIndex(settings.dimension)
    ing = Ingestion(db_path, enc, settings, idx)
    app = create_app(db_path)
    ha = {"Authorization": f"Bearer {tenants['UnifiedAlpha'][1]}"}
    hb = {"Authorization": f"Bearer {tenants['UnifiedBeta'][1]}"}

    async def exercise():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            csv_v1 = b"ID,Owner,Value\nR-1,Alice,100\n"
            csv_v2 = b"ID,Owner,Value\nR-1,Alice,200\n"

            # Immediate upload succeeds and emits full stage observability
            r_sync = await client.post("/v1/uploads", headers=ha | {"X-Filename": "metrics.csv", "Content-Type": "text/csv"}, content=csv_v1)
            assert r_sync.status_code == 201
            doc_id = r_sync.json()["document_id"]

            # Structured 409 duplicate details on Immediate endpoint
            r_sync_dup = await client.post("/v1/uploads", headers=ha | {"X-Filename": "metrics.csv", "Content-Type": "text/csv"}, content=csv_v1)
            assert r_sync_dup.status_code == 409
            dup_body = r_sync_dup.json()
            assert dup_body["duplicate"] is True and dup_body["document_id"] == doc_id and dup_body["code"] == "DUPLICATE_DOCUMENT"

            # Uploading identical bytes to Async /v1/jobs skips redundant queue record cleanly
            r_async_dup = await client.post("/v1/jobs", headers=ha | {"X-Filename": "metrics.csv", "Content-Type": "text/csv"}, content=csv_v1)
            assert r_async_dup.status_code == 202
            assert r_async_dup.json()["duplicate"] is True and r_async_dup.json()["document_id"] == doc_id
            assert (await client.get("/v1/jobs", headers=ha)).json() == []

            # Same filename with different contents creates distinct document ID cleanly
            r_v2 = await client.post("/v1/uploads", headers=ha | {"X-Filename": "metrics.csv", "Content-Type": "text/csv"}, content=csv_v2)
            assert r_v2.status_code == 201 and r_v2.json()["document_id"] != doc_id

            # Same bytes in Tenant B ingest independently
            r_b = await client.post("/v1/uploads", headers=hb | {"X-Filename": "metrics.csv", "Content-Type": "text/csv"}, content=csv_v1)
            assert r_b.status_code == 201 and r_b.json()["document_id"] != doc_id

            # Transactional re-indexing replaces chunks without duplicates
            tid_a = tenants["UnifiedAlpha"][0]
            re_res = ing.reindex(tid_a, doc_id, "metrics.csv", "text/csv", csv_v1)
            assert re_res["status"] == "indexed"
            with connect(db_path, tenant_id=tid_a) as db:
                p_count = db.execute("SELECT count(*) FROM passages WHERE tenant_id=? AND document_id=?", (tid_a, doc_id)).fetchone()[0]
            assert p_count == re_res["chunks"]

            # System health exposes consistent format support
            health = (await client.get("/v1/system/health", headers=ha)).json()
            assert health["supported_formats"] == [".txt", ".pdf", ".docx", ".pptx", ".csv"]

    asyncio.run(exercise())
    for expected_evt in ("upload_validated", "parser_selected", "extraction_completed", "chunking_completed", "embedding_completed", "index_persisted", "duplicate_detected"):
        assert expected_evt in caplog.text
    assert "R-1,Alice,100" not in caplog.text
