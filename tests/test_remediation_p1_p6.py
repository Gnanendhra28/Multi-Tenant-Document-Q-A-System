"""Regression suite for P1-P6 remediation fixes:
- P1: Monotonic corpus_version cache keying, invalidation, concurrency, rollback, Redis fallback, TTL, multi-instance.
- P2: Top-k search ranking preserved with neighbors=True, supplementary neighbor context separation, determinism & isolation.
- P3: Punctuation/whitespace/empty query rejection before embedding + 422 HTTP Search validation.
- P6A: Compound identifier tokenization & exact-match ranking (EMP_102, NA-0001).
- P6B: Multi-source inline citation attribution without fabrication.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import secrets
import sqlite3
import time
from uuid import uuid4

from fastapi.testclient import TestClient
import pytest
from redis import RedisError

from app.answering import (
    AnswerRequest,
    Citation,
    LLMProvider,
    LLMResult,
    MockLLMProvider,
    RAGOrchestrator,
    Usage,
    _attach_inline_citations,
)
from app.db import (
    bump_corpus_version,
    connect,
    create_tenant,
    digest,
    get_corpus_version,
    migrate,
)
from app.embeddings import LocalEncoder, has_searchable_tokens, tokens
from app.extraction import Source
import app.infrastructure as infra
from app.ingestion import Ingestion
from app.main import create_app
from app.refinement import Refinement
from app.retrieval import Retrieval, SQLiteIndex
from app.settings import Settings
from app.usage_accounting import AskCache, GLOBAL_ASK_CACHE, invalidate_ask_cache


def _seed_two_tenants(tmp_path, db_name: str = "remed_p1_p6.db"):
    db_path = tmp_path / db_name
    migrate(db_path)
    create_tenant(db_path, "TenantAlpha")
    create_tenant(db_path, "TenantBeta")
    tokens_map: dict[str, str] = {}
    with connect(db_path) as db:
        t_alpha = str(db.execute("SELECT id FROM tenants WHERE name='TenantAlpha'").fetchone()[0])
        t_beta = str(db.execute("SELECT id FROM tenants WHERE name='TenantBeta'").fetchone()[0])
        for key, tid in [("alpha", t_alpha), ("beta", t_beta)]:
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
            tokens_map[key] = tok
    return db_path, t_alpha, t_beta, tokens_map


# ---------------- P1: Monotonic Cache Versioning & Invalidation ----------------


def test_p1_upload_cache_delete_equal_passage_replace_no_stale_hit(tmp_path, monkeypatch):
    monkeypatch.setenv("QA_LLM_PROVIDER", "mock")
    monkeypatch.setenv("QA_ASK_CACHE", "1")
    GLOBAL_ASK_CACHE.invalidate_tenant("all")
    db_path, t_alpha, _, toks = _seed_two_tenants(tmp_path, "p1_equal_replace.db")
    hdr = {"Authorization": f"Bearer {toks['alpha']}"}
    app = create_app(db_path)

    doc_v1 = b"Alpha retention policy states all audit logs are kept for 30 days."
    doc_v2 = b"Alpha retention policy states all audit logs are kept for 90 days."

    with TestClient(app) as client:
        r1 = client.post(
            "/v1/uploads",
            headers=hdr | {"X-Filename": "retention_v1.txt", "Content-Type": "text/plain"},
            content=doc_v1,
        )
        assert r1.status_code == 201, r1.text
        doc1_id = r1.json()["document_id"]
        assert r1.json()["chunks"] == 1

        with connect(db_path, tenant_id=t_alpha) as db:
            v_after_upload = get_corpus_version(db, t_alpha)
        assert v_after_upload >= 1
        assert AskCache._version(db_path, t_alpha).startswith(f"{v_after_upload}:")

        q1 = client.post("/v1/ask", headers=hdr, json={"question": "How long are audit logs kept?"})
        assert q1.status_code == 200
        assert "30 days" in q1.json()["answer"]

        # Cache hit serves exact previous answer without re-running generation
        ver_v1 = AskCache._version(db_path, t_alpha)
        keys_v1 = [k for k in GLOBAL_ASK_CACHE._store if k.startswith(f"{t_alpha}:{ver_v1}:")]
        assert len(keys_v1) == 1
        assert GLOBAL_ASK_CACHE.get(keys_v1[0]) is not None

        d1 = client.delete(f"/v1/documents/{doc1_id}", headers=hdr)
        assert d1.status_code == 200
        with connect(db_path, tenant_id=t_alpha) as db:
            v_after_delete = get_corpus_version(db, t_alpha)
        assert v_after_delete > v_after_upload
        assert GLOBAL_ASK_CACHE.get(keys_v1[0]) is None

        # Upload a brand new document with the exact same passage count (1)
        r2 = client.post(
            "/v1/uploads",
            headers=hdr | {"X-Filename": "retention_v2.txt", "Content-Type": "text/plain"},
            content=doc_v2,
        )
        assert r2.status_code == 201, r2.text
        doc2_id = r2.json()["document_id"]
        assert r2.json()["chunks"] == 1

        with connect(db_path, tenant_id=t_alpha) as db:
            v_after_replace = get_corpus_version(db, t_alpha)
        assert v_after_replace > v_after_delete
        ver_v2 = AskCache._version(db_path, t_alpha)
        assert ver_v2 != ver_v1

        # Previously identical doc/ingestion/passage counts (1/1/1) MUST NOT return stale "30 days"
        q2 = client.post("/v1/ask", headers=hdr, json={"question": "How long are audit logs kept?"})
        assert q2.status_code == 200
        body2 = q2.json()
        assert "90 days" in body2["answer"]
        assert "30 days" not in body2["answer"]
        assert all(c["document_id"] == doc2_id for c in body2["citations"])

        u = infra.usage(db_path, t_alpha)
        assert u == {"documents": 1, "indexed": 1, "passages": 1}


def test_p1_repeated_delete_and_upload_monotonic_and_tenant_isolation(tmp_path, monkeypatch):
    monkeypatch.setenv("QA_LLM_PROVIDER", "mock")
    monkeypatch.setenv("QA_ASK_CACHE", "1")
    db_path, t_alpha, t_beta, toks = _seed_two_tenants(tmp_path, "p1_repeat_iso.db")
    hdr_a = {"Authorization": f"Bearer {toks['alpha']}"}
    hdr_b = {"Authorization": f"Bearer {toks['beta']}"}
    app = create_app(db_path)

    with TestClient(app) as client:
        # Seed Tenant B and warm Tenant B's cache
        rb = client.post(
            "/v1/uploads",
            headers=hdr_b | {"X-Filename": "beta.txt", "Content-Type": "text/plain"},
            content=b"Beta cloud budget cap is 50000 USD annually.",
        )
        assert rb.status_code == 201
        qb1 = client.post("/v1/ask", headers=hdr_b, json={"question": "What is Beta cloud budget cap?"})
        assert qb1.status_code == 200 and "50000 USD" in qb1.json()["answer"]

        ver_b = AskCache._version(db_path, t_beta)
        keys_b = [k for k in GLOBAL_ASK_CACHE._store if k.startswith(f"{t_beta}:{ver_b}:")]
        assert len(keys_b) == 1
        key_b = keys_b[0]
        assert GLOBAL_ASK_CACHE.get(key_b) is not None

        with connect(db_path, tenant_id=t_beta) as db:
            beta_ver_initial = get_corpus_version(db, t_beta)

        versions_seen: list[int] = []
        for idx, amount in enumerate(["11 days", "22 days", "33 days"]):
            ra = client.post(
                "/v1/uploads",
                headers=hdr_a | {"X-Filename": f"cycle_{idx}.txt", "Content-Type": "text/plain"},
                content=f"Alpha leave notice window is {amount}.".encode(),
            )
            assert ra.status_code == 201
            did = ra.json()["document_id"]
            with connect(db_path, tenant_id=t_alpha) as db:
                versions_seen.append(get_corpus_version(db, t_alpha))

            qa = client.post("/v1/ask", headers=hdr_a, json={"question": "What is Alpha leave notice window?"})
            assert qa.status_code == 200 and amount in qa.json()["answer"]

            da = client.delete(f"/v1/documents/{did}", headers=hdr_a)
            assert da.status_code == 200
            with connect(db_path, tenant_id=t_alpha) as db:
                versions_seen.append(get_corpus_version(db, t_alpha))

        # Strictly monotonically increasing across every upload and delete
        assert versions_seen == sorted(set(versions_seen)) and len(versions_seen) == 6

        # Tenant B's version & cached entry must be completely unaffected
        with connect(db_path, tenant_id=t_beta) as db:
            assert get_corpus_version(db, t_beta) == beta_ver_initial
        assert GLOBAL_ASK_CACHE.get(key_b) is not None
        qb2 = client.post("/v1/ask", headers=hdr_b, json={"question": "What is Beta cloud budget cap?"})
        assert qb2.status_code == 200 and "50000 USD" in qb2.json()["answer"]


def test_p1_concurrent_corpus_version_increments_and_rollback_safety(tmp_path, monkeypatch):
    db_path, t_alpha, _, toks = _seed_two_tenants(tmp_path, "p1_conc.db")
    with connect(db_path, tenant_id=t_alpha) as db:
        v0 = get_corpus_version(db, t_alpha)

    def _worker_bump(_: int) -> int:
        with connect(db_path, tenant_id=t_alpha) as db:
            ver = bump_corpus_version(db, t_alpha)
            if isinstance(db, sqlite3.Connection):
                db.commit()
            return ver

    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(_worker_bump, range(12)))

    with connect(db_path, tenant_id=t_alpha) as db:
        v_final = get_corpus_version(db, t_alpha)
    assert v_final == v0 + 12
    assert len(set(results)) == 12

    # Failed upload / rolled back persist / nonexistent delete must NOT bump corpus_version
    monkeypatch.setenv("QA_LLM_PROVIDER", "mock")
    app = create_app(db_path)
    hdr = {"Authorization": f"Bearer {toks['alpha']}"}
    with TestClient(app) as client:
        bad_ext = client.post(
            "/v1/uploads",
            headers=hdr | {"X-Filename": "malware.exe", "Content-Type": "application/octet-stream"},
            content=b"MZbad",
        )
        assert bad_ext.status_code in (400, 415)

        bad_pdf = client.post(
            "/v1/uploads",
            headers=hdr | {"X-Filename": "broken.pdf", "Content-Type": "application/pdf"},
            content=b"not a real pdf",
        )
        assert bad_pdf.status_code in (400, 422)

        missing_del = client.delete(f"/v1/documents/{uuid4()}", headers=hdr)
        assert missing_del.status_code == 404

    with connect(db_path, tenant_id=t_alpha) as db:
        assert get_corpus_version(db, t_alpha) == v_final

    # Simulated mid-transaction failure inside Ingestion.persist rolls back bump
    settings = Settings()
    idx = SQLiteIndex()
    ing = Ingestion(db_path, LocalEncoder(settings), settings, idx)

    def _boom(*args, **kwargs):
        raise RuntimeError("simulated indexing error")

    monkeypatch.setattr(idx, "write", _boom)
    with pytest.raises(RuntimeError, match="simulated indexing error"):
        ing.persist(t_alpha, str(uuid4()), "fail.txt", "text/plain", 20, str(uuid4()), Source(["Rollback test content."]), new=True)

    with connect(db_path, tenant_id=t_alpha) as db:
        assert get_corpus_version(db, t_alpha) == v_final


def test_p1_redis_outage_ttl_and_multi_instance_invalidation(tmp_path, monkeypatch):
    monkeypatch.setenv("QA_LLM_PROVIDER", "mock")
    monkeypatch.setenv("QA_REDIS_URL", "redis://127.0.0.1:1/0")
    infra.close_redis_client()
    try:
        _run_p1_redis_outage_ttl_and_multi_instance(tmp_path, monkeypatch)
    finally:
        monkeypatch.undo()
        infra.close_redis_client()


def _run_p1_redis_outage_ttl_and_multi_instance(tmp_path, monkeypatch):
    db_path, t_alpha, _, _ = _seed_two_tenants(tmp_path, "p1_redis_multi.db")
    settings = Settings(chunk_size=700, overlap=80)
    enc = LocalEncoder(settings)
    idx = SQLiteIndex()
    ing = Ingestion(db_path, enc, settings, idx)
    ret = Retrieval(db_path, enc, settings, idx)

    d1 = str(uuid4())
    ing.persist(t_alpha, d1, "doc1.txt", "text/plain", 40, d1, Source(["Office pantry restocks on Tuesday."]), new=True)

    class _DownRedis:
        def get(self, *_args, **_kwargs):
            raise RedisError("redis down")

        def setex(self, *_args, **_kwargs):
            raise RedisError("redis down")

        def delete(self, *_args, **_kwargs):
            raise RedisError("redis down")

        def scan_iter(self, *_args, **_kwargs):
            raise RedisError("redis down")

    monkeypatch.setattr(infra, "client", lambda: _DownRedis())

    # Redis unreachable -> usage() & AskCache still operate cleanly without raising
    assert infra.usage(db_path, t_alpha) == {"documents": 1, "indexed": 1, "passages": 1}

    class _CountingProvider(MockLLMProvider):
        def __init__(self):
            super().__init__()
            self.calls = 0

        def generate(self, question: str, evidence: list[dict], *, strict: bool = False) -> LLMResult:
            self.calls += 1
            return super().generate(question, evidence)

    # TTL expiration on AskCache
    ttl_prov = _CountingProvider()
    cache_ttl = AskCache(ttl_seconds=0.05)
    orch_ttl = RAGOrchestrator(ret, provider=ttl_prov, cache=cache_ttl)
    r_first = orch_ttl.ask(t_alpha, "When does pantry restock?")
    assert "Tuesday" in r_first.answer and ttl_prov.calls == 1
    assert orch_ttl.ask(t_alpha, "When does pantry restock?").answer == r_first.answer
    assert ttl_prov.calls == 1  # served from cache
    time.sleep(0.08)
    assert orch_ttl.ask(t_alpha, "When does pantry restock?").answer == r_first.answer
    assert ttl_prov.calls == 2  # TTL expired -> recomputed

    # Two independent app instances with separate in-memory AskCache sharing the DB
    p1_prov = _CountingProvider()
    p2_prov = _CountingProvider()
    orch1 = RAGOrchestrator(ret, provider=p1_prov, cache=AskCache())
    orch2 = RAGOrchestrator(ret, provider=p2_prov, cache=AskCache())

    assert "Tuesday" in orch1.ask(t_alpha, "When does pantry restock?").answer and p1_prov.calls == 1
    assert "Tuesday" in orch2.ask(t_alpha, "When does pantry restock?").answer and p2_prov.calls == 1
    assert "Tuesday" in orch2.ask(t_alpha, "When does pantry restock?").answer and p2_prov.calls == 1  # hit

    # Delete + replace with equal passage count updates DB corpus_version
    with connect(db_path, tenant_id=t_alpha) as db:
        db.execute("DELETE FROM documents WHERE tenant_id=? AND id=?", (t_alpha, d1))
        bump_corpus_version(db, t_alpha)
        if isinstance(db, sqlite3.Connection):
            db.commit()
    invalidate_ask_cache(t_alpha)

    d2 = str(uuid4())
    ing.persist(t_alpha, d2, "doc2.txt", "text/plain", 40, d2, Source(["Office pantry restocks on Friday."]), new=True)

    # orch2 never had its local cache object touched, yet DB corpus_version invalidates its stale key
    after_orch2 = orch2.ask(t_alpha, "When does pantry restock?")
    assert p2_prov.calls == 2
    assert "Friday" in after_orch2.answer
    assert "Tuesday" not in after_orch2.answer


# ---------------- P2: Top-k Search Ranking Preserved With Neighbors ----------------


def test_p2_neighbors_never_evicts_top_k_results_across_k_and_methods(tmp_path, monkeypatch):
    monkeypatch.setenv("QA_LLM_PROVIDER", "mock")
    db_path, t_alpha, t_beta, _ = _seed_two_tenants(tmp_path, "p2_top3.db")
    settings = Settings(chunk_size=110, overlap=0)
    enc = LocalEncoder(settings)
    idx = SQLiteIndex()
    ing = Ingestion(db_path, enc, settings, idx)
    ret = Retrieval(db_path, enc, settings, idx)

    # Doc 1 ranks #1 (seed for neighbor expansion) and has an adjacent unrelated chunk on the same page
    doc1_res = ing.upload(
        t_alpha,
        "alpha_severance.txt",
        "text/plain",
        (
            b"Severance payout policy guide: severance payout policy grants 6 months payout. "
            b"Parking garage badges must be returned at front desk reception upon building departure."
        ),
    )
    d1 = doc1_res["document_id"]
    assert doc1_res["chunks"] >= 2

    # Doc 2 & Doc 3 are distinct ranked hits for "severance payout policy"
    d2 = ing.upload(
        t_alpha,
        "standard_severance.txt",
        "text/plain",
        b"Standard severance policy provides 2 weeks payout per service year.",
    )["document_id"]
    d3 = ing.upload(
        t_alpha,
        "contractor_severance.txt",
        "text/plain",
        b"Contractor severance policy excludes transition payout for temporary vendors.",
    )["document_id"]
    # Tenant B secret doc sharing terms must never appear in Tenant A results or neighbors
    db_beta = ing.upload(
        t_beta,
        "beta_severance.txt",
        "text/plain",
        b"Beta secret severance policy pays 99 months transition payout. Beta secret parking badge code 777.",
    )["document_id"]

    for method in ("bm25", "hybrid"):
        for k in (1, 2, 3):
            plain = ret.search(t_alpha, "severance payout policy", method=method, k=k, refinement=Refinement(neighbors=False))
            with_nb = ret.search(t_alpha, "severance payout policy", method=method, k=k, refinement=Refinement(neighbors=True))
            assert [h["chunk_id"] for h in with_nb] == [h["chunk_id"] for h in plain]
            assert len(with_nb) == k
            assert all(h["document_id"] != db_beta for h in with_nb)
            assert all(h["document_id"] != db_beta for h in ret.last_neighbor_hits)

            if k == 3:
                ranked_doc_ids = {h["document_id"] for h in with_nb}
                assert ranked_doc_ids == {d1, d2, d3}, "Neighbor chunk from Doc1 must NOT evict Doc3!"
                # Supplementary neighbor from d1 is captured separately without altering top-3 hits
                assert any(nb["document_id"] == d1 for nb in ret.last_neighbor_hits)

    # Determinism check across repeated tied/scored searches
    h_a = [h["chunk_id"] for h in ret.search(t_alpha, "severance payout policy", method="bm25", k=3, refinement=Refinement(neighbors=True))]
    h_b = [h["chunk_id"] for h in ret.search(t_alpha, "severance payout policy", method="bm25", k=3, refinement=Refinement(neighbors=True))]
    assert h_a == h_b

    # End-to-end RAGOrchestrator passes top-3 citations + neighbor context cleanly
    orch = RAGOrchestrator(ret, MockLLMProvider(), cache=AskCache())
    ans = orch.ask(t_alpha, "What is the severance payout policy?", top_k=3, refinement=Refinement(neighbors=True))
    assert ans.evidence_status in ("supported", "insufficient_evidence", "partially_supported")
    assert ans.retrieved_chunk_count == 3


# ---------------- P3: Invalid Search Queries & Valid Tokens ----------------


def test_p3_invalid_queries_rejected_and_compound_unicode_allowed(tmp_path, monkeypatch):
    monkeypatch.setenv("QA_LLM_PROVIDER", "mock")
    db_path, t_alpha, _, toks = _seed_two_tenants(tmp_path, "p3_queries.db")
    hdr = {"Authorization": f"Bearer {toks['alpha']}"}

    settings = Settings()
    enc = LocalEncoder(settings)
    idx = SQLiteIndex()
    ing = Ingestion(db_path, enc, settings, idx)
    ing.persist(
        t_alpha, str(uuid4()), "unicode_id.txt", "text/plain", 80, "u1",
        Source(["München office code NA-0001 uses badge EMP_102 since 2026."]),
        new=True,
    )

    ret = Retrieval(db_path, enc, settings, idx)
    embed_calls = 0
    orig_embed = enc.embed

    def _counting_embed(texts):
        nonlocal embed_calls
        embed_calls += 1
        return orig_embed(texts)

    monkeypatch.setattr(enc, "embed", _counting_embed)

    for bad in ("", "   ", "???", "!!!", "---___", "..."):
        assert has_searchable_tokens(bad) is False
        assert ret.search(t_alpha, bad, method="hybrid", k=3) == []
    assert embed_calls == 0

    app = create_app(db_path)
    with TestClient(app) as client:
        for bad in ("", "   ", "???", "!!!", "---___"):
            r = client.post("/v1/search", headers=hdr, json={"query": bad, "k": 3})
            assert r.status_code == 422, (bad, r.status_code, r.text)

            qa = client.post("/v1/ask", headers=hdr, json={"question": bad})
            if bad.strip() == "":
                assert qa.status_code == 422
            else:
                assert qa.status_code == 200
                assert qa.json()["evidence_status"] == "insufficient_evidence"
                assert qa.json()["insufficient_evidence"] is True
                assert qa.json()["citations"] == []

            q_compat = client.post("/query", headers=hdr, json={"question": bad})
            if bad.strip() == "":
                assert q_compat.status_code == 422
            else:
                assert q_compat.status_code == 200
                assert q_compat.json()["status"] == "insufficient_evidence"

        for good in ("EMP_102", "NA-0001", "München", "2026", "Q4_2025 budget?"):
            assert has_searchable_tokens(good) is True
            r_ok = client.post("/v1/search", headers=hdr, json={"query": good, "k": 3})
            assert r_ok.status_code == 200, (good, r_ok.text)


# ---------------- P6A & P6B: Compound IDs & Multi-Source Citations ----------------


def test_p6a_compound_identifiers_rank_exact_matches_first(tmp_path):
    db_path, t_alpha, _, _ = _seed_two_tenants(tmp_path, "p6a_ids.db")
    toks = tokens("EMP_102 NA-0001")
    assert "emp_102" in toks and "emp" in toks and "102" in toks
    assert "na-0001" in toks and "na" in toks and "0001" in toks

    settings = Settings()
    enc = LocalEncoder(settings)
    idx = SQLiteIndex()
    ing = Ingestion(db_path, enc, settings, idx)
    ret = Retrieval(db_path, enc, settings, idx)

    d_distractor = str(uuid4())
    ing.persist(
        t_alpha, d_distractor, "distractor.txt", "text/plain", 80, d_distractor,
        Source(["Badge EMP 104 escalation room 102 handles ticket NA 9999 queue 0001."]),
        new=True,
    )
    d_exact = str(uuid4())
    ing.persist(
        t_alpha, d_exact, "exact.txt", "text/plain", 80, d_exact,
        Source(["Employee EMP_102 owns service agreement NA-0001 for tier-1 escalations."]),
        new=True,
    )

    for q in ("EMP_102", "NA-0001"):
        for method in ("bm25", "hybrid"):
            hits = ret.search(t_alpha, q, method=method, k=2)
            assert len(hits) >= 1
            assert hits[0]["document_id"] == d_exact, (q, method, hits)


def test_p6b_multi_source_inline_citation_attribution_and_no_fabrication(tmp_path):
    db_path, t_alpha, _, _ = _seed_two_tenants(tmp_path, "p6b_cite.db")
    settings = Settings()
    enc = LocalEncoder(settings)
    idx = SQLiteIndex()
    ing = Ingestion(db_path, enc, settings, idx)
    ret = Retrieval(db_path, enc, settings, idx)

    ing.persist(
        t_alpha, str(uuid4()), "notice.txt", "text/plain", 60, "n1",
        Source(["Resignation notice period is 30 calendar days for all full-time staff."]),
        new=True,
    )
    ing.persist(
        t_alpha, str(uuid4()), "stipend.txt", "text/plain", 60, "s1",
        Source(["Annual equipment stipend is 1200 dollars for home office gear."]),
        new=True,
    )

    class _BlendedMultiSourceLLM(LLMProvider):
        model = "stub-blended"
        provider_name = "custom"

        def generate(self, question: str, evidence: list[dict], *, strict: bool = False) -> LLMResult:
            ids = [e["chunk_id"] for e in evidence[:2]]
            return LLMResult(
                output=AnswerRequest(
                    answer="Resignation notice period is 30 calendar days and annual equipment stipend is 1200 dollars.",
                    evidence_chunk_ids=ids,
                    insufficient_evidence=False,
                ),
                usage=Usage(input_tokens=20, output_tokens=20),
                provider=self.provider_name,
                model=self.model,
                latency_ms=1.0,
            )

    orch = RAGOrchestrator(ret, provider=_BlendedMultiSourceLLM(), cache=AskCache())
    res = orch.ask(t_alpha, "What are the notice period and equipment stipend?", top_k=3)
    assert res.evidence_status == "supported"
    assert len(res.citations) == 2
    assert "[1]" in res.answer and "[2]" in res.answer
    assert "[3]" not in res.answer

    # Direct unit check: single-source sentence must NOT add unrelated source [2]
    attached = _attach_inline_citations(
        "Resignation notice period is 30 calendar days.",
        [
            Citation(document_id="d1", document_title="notice.txt", chunk_id="c1", page_number=1, excerpt="Resignation notice period is 30 calendar days."),
            Citation(document_id="d2", document_title="stipend.txt", chunk_id="c2", page_number=1, excerpt="Annual equipment stipend is 1200 dollars."),
        ],
    )
    assert "[1]" in attached and "[2]" not in attached
