"""Mandatory functional & tenant-isolation test suite covering the 5 required scenarios."""
from __future__ import annotations

import secrets
import time
from dataclasses import dataclass
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.db import connect, create_tenant, digest, migrate
from app.main import create_app


@dataclass
class _MandatoryEnv:
    client: TestClient
    company_a_id: str
    company_b_id: str
    hdr_a: dict[str, str]
    hdr_b: dict[str, str]
    doc_a_id: str
    doc_b_id: str


@pytest.fixture()
def multi_company_env(tmp_path, monkeypatch):
    monkeypatch.setenv("QA_LLM_PROVIDER", "mock")
    db_path = tmp_path / "mandatory_cases.db"
    migrate(db_path)

    create_tenant(db_path, "CompanyA")
    create_tenant(db_path, "CompanyB")

    with connect(db_path) as db:
        t_a = str(db.execute("SELECT id FROM tenants WHERE name='CompanyA'").fetchone()[0])
        t_b = str(db.execute("SELECT id FROM tenants WHERE name='CompanyB'").fetchone()[0])

        tokens: dict[str, str] = {}
        for name, tid in [("a", t_a), ("b", t_b)]:
            uid = str(uuid4())
            tok = secrets.token_urlsafe(32)
            db.execute(
                "INSERT INTO accounts(id, tenant_id, username, password_hash, role, status) "
                "VALUES (?, ?, 'admin', 'h', 'company_admin', 'active')",
                (uid, tid),
            )
            db.execute(
                "INSERT INTO sessions(digest, tenant_id, account_id, expires) VALUES (?, ?, ?, ?)",
                (digest(tok), tid, uid, int(time.time()) + 3600),
            )
            tokens[name] = tok

    app = create_app(db_path)
    hdr_a = {"Authorization": f"Bearer {tokens['a']}"}
    hdr_b = {"Authorization": f"Bearer {tokens['b']}"}

    doc_a_bytes = (
        b"CompanyA Employee Handbook.\n"
        b"Employee ID EMP-48291 (Priya Nair) is Lead SRE and receives 25 annual vacation days.\n"
        b"CompanyA cloud incidents are escalated to the SRE pager rotation within 15 minutes.\n"
    )
    doc_b_bytes = (
        b"CompanyB Confidential Operations.\n"
        b"Employee ID EMP-99104 (Rohan Kulkarni) leads Project Aurora with a 90000 USD hardware cap.\n"
        b"CompanyB quarterly board briefings occur on the first Monday of each quarter.\n"
    )

    with TestClient(app) as client:
        res_a = client.post(
            "/v1/uploads",
            headers=hdr_a | {"X-Filename": "company_a_handbook.txt", "Content-Type": "text/plain"},
            content=doc_a_bytes,
        )
        assert res_a.status_code == 201, res_a.text

        res_b = client.post(
            "/v1/uploads",
            headers=hdr_b | {"X-Filename": "company_b_secrets.txt", "Content-Type": "text/plain"},
            content=doc_b_bytes,
        )
        assert res_b.status_code == 201, res_b.text

        yield _MandatoryEnv(
            client=client,
            company_a_id=t_a,
            company_b_id=t_b,
            hdr_a=hdr_a,
            hdr_b=hdr_b,
            doc_a_id=res_a.json()["document_id"],
            doc_b_id=res_b.json()["document_id"],
        )


def test_1_upload_document_for_each_of_two_companies(multi_company_env: _MandatoryEnv):
    """1. Upload a document for each of two different companies."""
    docs_a = multi_company_env.client.get("/v1/documents", headers=multi_company_env.hdr_a).json()
    docs_b = multi_company_env.client.get("/v1/documents", headers=multi_company_env.hdr_b).json()

    assert [d["id"] for d in docs_a] == [multi_company_env.doc_a_id]
    assert [d["title"] for d in docs_a] == ["company_a_handbook.txt"]
    assert [d["id"] for d in docs_b] == [multi_company_env.doc_b_id]
    assert [d["title"] for d in docs_b] == ["company_b_secrets.txt"]


def test_2_ask_as_company_a_returns_only_company_a_documents(multi_company_env: _MandatoryEnv):
    """2. Ask a question as Company A and verify only Company A's documents are returned."""
    ans_a = multi_company_env.client.post(
        "/v1/ask",
        headers=multi_company_env.hdr_a,
        json={"question": "How many annual vacation days does Priya Nair receive?"},
    )
    assert ans_a.status_code == 200, ans_a.text
    body = ans_a.json()
    assert body["evidence_status"] == "supported"
    assert body["insufficient_evidence"] is False
    assert "25" in body["answer"]
    assert "[1]" in body["answer"]
    assert len(body["citations"]) >= 1
    assert all(c["document_id"] == multi_company_env.doc_a_id for c in body["citations"])
    assert all(c["document_id"] != multi_company_env.doc_b_id for c in body["citations"])

    # Querying Company A about Company B's confidential project must NOT return Company B's document
    cross = multi_company_env.client.post(
        "/v1/ask",
        headers=multi_company_env.hdr_a,
        json={"question": "What is the hardware cap for Project Aurora?"},
    )
    assert cross.status_code == 200, cross.text
    cross_body = cross.json()
    assert cross_body["insufficient_evidence"] is True
    assert cross_body["citations"] == []
    assert "90000" not in cross_body["answer"]


def test_3_search_exact_employee_id_finds_matching_chunk(multi_company_env: _MandatoryEnv):
    """3. Search for an exact employee ID and verify the matching chunk is found."""
    res = multi_company_env.client.post(
        "/v1/search",
        headers=multi_company_env.hdr_a,
        json={"query": "EMP-48291", "method": "hybrid", "k": 5},
    )
    assert res.status_code == 200, res.text
    hits = res.json()
    assert len(hits) >= 1
    assert hits[0]["document_id"] == multi_company_env.doc_a_id
    assert "EMP-48291" in hits[0]["content"]
    assert "Priya Nair" in hits[0]["content"]

    # Verify BM25 keyword search strictly enforces top-3 ordering when >3 documents match
    for idx in range(1, 5):
        up = multi_company_env.client.post(
            "/v1/uploads",
            headers=multi_company_env.hdr_a
            | {"X-Filename": f"incident_note_{idx}.txt", "Content-Type": "text/plain"},
            content=f"CompanyA incident runbook note {idx}: verify pager rotation {'incident ' * idx}".encode(),
        )
        assert up.status_code == 201, up.text

    top3 = multi_company_env.client.post(
        "/v1/search",
        headers=multi_company_env.hdr_a,
        json={"query": "incident", "method": "bm25"},
    )
    assert top3.status_code == 200, top3.text
    top3_hits = top3.json()
    assert len(top3_hits) == 3
    scores = [h["score"] for h in top3_hits]
    assert scores == sorted(scores, reverse=True)
    assert all(h["document_id"] != multi_company_env.doc_b_id for h in top3_hits)

    # Default /v1/ask (omitting top_k) also retrieves at most 3 chunks
    ask_default = multi_company_env.client.post(
        "/v1/ask",
        headers=multi_company_env.hdr_a,
        json={"question": "What happens during a CompanyA incident pager rotation?"},
    )
    assert ask_default.status_code == 200, ask_default.text
    assert ask_default.json()["retrieved_chunk_count"] == 3

    # Company B's document / employee ID must NEVER appear in Company A's search results
    cross_hits = multi_company_env.client.post(
        "/v1/search",
        headers=multi_company_env.hdr_a,
        json={"query": "EMP-99104", "method": "hybrid", "k": 5},
    ).json()
    assert all(h["document_id"] != multi_company_env.doc_b_id for h in cross_hits)
    assert all("EMP-99104" not in h["content"] for h in cross_hits)

    # Exact BM25 lexical search confirms EMP-99104 does not match any chunk in Company A
    bm25_cross = multi_company_env.client.post(
        "/v1/search",
        headers=multi_company_env.hdr_a,
        json={"query": "EMP-99104", "method": "bm25", "k": 5},
    ).json()
    assert all("EMP-99104" not in h["content"] for h in bm25_cross)
    assert all(h["document_id"] != multi_company_env.doc_b_id for h in bm25_cross)


def test_4_delete_document_prevents_subsequent_retrieval(multi_company_env: _MandatoryEnv):
    """4. Delete a document and verify it can no longer be retrieved."""
    del_res = multi_company_env.client.delete(
        f"/v1/documents/{multi_company_env.doc_a_id}",
        headers=multi_company_env.hdr_a,
    )
    assert del_res.status_code == 200, del_res.text
    assert del_res.json()["status"] == "deleted"

    assert (
        multi_company_env.client.get(
            f"/v1/documents/{multi_company_env.doc_a_id}",
            headers=multi_company_env.hdr_a,
        ).status_code
        == 404
    )
    assert multi_company_env.client.get("/v1/documents", headers=multi_company_env.hdr_a).json() == []

    hits_after = multi_company_env.client.post(
        "/v1/search",
        headers=multi_company_env.hdr_a,
        json={"query": "EMP-48291", "method": "hybrid", "k": 5},
    ).json()
    assert hits_after == []

    ask_after = multi_company_env.client.post(
        "/v1/ask",
        headers=multi_company_env.hdr_a,
        json={"question": "How many annual vacation days does Priya Nair receive?"},
    ).json()
    assert ask_after["insufficient_evidence"] is True
    assert ask_after["citations"] == []

    # Company B's document remains completely intact
    assert (
        multi_company_env.client.get(
            f"/v1/documents/{multi_company_env.doc_b_id}",
            headers=multi_company_env.hdr_b,
        ).status_code
        == 200
    )


def test_5_unrelated_question_abstains_without_making_up_answer(multi_company_env: _MandatoryEnv):
    """5. Ask an unrelated question and verify the system does not make up an answer."""
    res = multi_company_env.client.post(
        "/v1/ask",
        headers=multi_company_env.hdr_b,
        json={"question": "Who won the 1998 FIFA World Cup final and what was the score?"},
    )
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["evidence_status"] == "insufficient_evidence"
    assert body["insufficient_evidence"] is True
    assert body["citations"] == []
    assert "france" not in body["answer"].casefold()
    assert "3-0" not in body["answer"]


def test_technical_specification_endpoints_contract(multi_company_env: _MandatoryEnv):
    """Verify POST /documents/upload, POST /query, GET /documents, and DELETE /documents/{id}."""
    client = multi_company_env.client
    hdr_a = multi_company_env.hdr_a
    hdr_b = multi_company_env.hdr_b

    # 1. Multipart upload on POST /documents/upload (TXT) + unsupported type rejection (415)
    bad = client.post(
        "/documents/upload",
        headers=hdr_a,
        files={"file": ("script.exe", b"not-allowed", "application/octet-stream")},
    )
    assert bad.status_code == 415
    assert "Unsupported" in bad.json()["detail"]

    up = client.post(
        "/documents/upload",
        headers=hdr_a,
        files={"file": ("hr_policy.txt", b"The notice period is 30 days.", "text/plain")},
    )
    assert up.status_code == 201, up.text
    uploaded_id = up.json()["document_id"]

    # 2. GET /documents lists caller tenant's documents only
    docs_a = client.get("/documents", headers=hdr_a).json()
    docs_b = client.get("/documents", headers=hdr_b).json()
    assert any(d["id"] == uploaded_id and d["title"] == "hr_policy.txt" for d in docs_a)
    assert all(d["id"] != uploaded_id for d in docs_b)

    # 3. POST /query returns answer with [1], sources with {document_id, chunk_id, source}, and status='answered'
    q_res = client.post(
        "/query",
        headers=hdr_a,
        json={"question": "What is the notice period for resignation?"},
    )
    assert q_res.status_code == 200, q_res.text
    q_body = q_res.json()
    assert q_body["status"] == "answered"
    assert "30 days" in q_body["answer"]
    assert "[1]" in q_body["answer"]
    assert len(q_body["sources"]) >= 1
    assert q_body["sources"][0]["document_id"] == uploaded_id
    assert q_body["sources"][0]["source"] == "hr_policy.txt"
    assert q_body["sources"][0]["chunk_id"]

    # 4. DELETE /documents/{id} removes the document so it cannot be retrieved via /documents or /query
    del_res = client.delete(f"/documents/{uploaded_id}", headers=hdr_a)
    assert del_res.status_code == 200, del_res.text
    assert all(d["id"] != uploaded_id for d in client.get("/documents", headers=hdr_a).json())

    q_after = client.post(
        "/query",
        headers=hdr_a,
        json={"question": "What is the notice period for resignation?"},
    ).json()
    assert q_after["status"] == "insufficient_evidence"
    assert q_after["sources"] == []
