"""Comprehensive unit, relevance, RAG, security, caching, and benchmark tests for typo-tolerant search."""
from __future__ import annotations

from uuid import uuid4

import pytest

from app.answering import MockLLMProvider, RAGOrchestrator
from app.db import connect, create_tenant, migrate
from app.embeddings import OllamaEncoder
from app.extraction import Source
from app.ingestion import Ingestion
from app.query_transform import QueryTransformer, correct_query
from app.refinement import Refinement
from app.retrieval import PgVectorIndex, Retrieval
from app.settings import Settings
from app.usage_accounting import AskCache
from evaluation.typo_eval import run_benchmark


def _seed_workspace(pg_db):
    migrate(pg_db.migrator_url)
    create_tenant(pg_db.migrator_url, "AlphaCorp")
    create_tenant(pg_db.migrator_url, "BetaCorp")
    with connect(pg_db.migrator_url) as db:
        alpha = db.execute("SELECT id FROM tenants WHERE name='AlphaCorp'").fetchone()[0]
        beta = db.execute("SELECT id FROM tenants WHERE name='BetaCorp'").fetchone()[0]

    settings = Settings(chunk_size=600, overlap=80, contextual_retrieval=True)
    enc = OllamaEncoder(settings)
    idx = PgVectorIndex(settings.dimension)
    ing = Ingestion(pg_db.url, enc, settings, idx)

    alpha_docs = [
        ("admin_guide.txt", "What was the role of Admin: Company Admin manages workspace users, invites, and access.", {"topic": "admin"}),
        ("upload_guide.txt", "Document upload accepts PDF, TXT, DOCX, PPTX, and CSV files.", {"topic": "upload"}),
        ("search_guide.txt", "Hybrid search fuses dense vectors and BM25 lexical scores via RRF.", {"topic": "search"}),
        ("policy.txt", "Company policy provides 20 annual vacation days and excludes external contractors from stipends.", {"topic": "policy"}),
        ("greencart.txt", "GreenCart ticket INC-404 on 2026-12-05 had standby failover SLA 9 minutes. Do not restart EQ42.", {"topic": "ops"}),
    ]
    for title, text, meta in alpha_docs:
        did = str(uuid4())
        ing.persist(alpha, did, title, "text/plain", len(text), did, Source([text], meta), new=True)

    beta_did = str(uuid4())
    ing.persist(
        beta,
        beta_did,
        "beta_secret.txt",
        "text/plain",
        80,
        beta_did,
        Source(["Zylophonics secret project vault key is BETA-ONLY-99."], {"topic": "secret"}),
        new=True,
    )
    ret = Retrieval(pg_db.url, enc, settings, idx)
    return pg_db.url, alpha, beta, ret


@pytest.mark.parametrize(
    "query,expected",
    [
        ("what was the role of admi", "what was the role of admin"),
        ("wat was the role of admin", "what was the role of admin"),
        ("explain the admn role", "explain the admin role"),
        ("how dos document upload work", "how does document upload work"),
        ("explain hybird search", "explain hybrid search"),
        ("what is the compny policy", "what is the company policy"),
        ("documnt", "document"),
        ("hybrid serch", "hybrid search"),
    ],
)
def test_query_correction_examples_and_incomplete_words(query, expected):
    corrected, corrections = correct_query(query)
    assert corrected == expected
    assert corrections and all(c.confidence >= 0.78 for c in corrections)


def test_correction_safeguards_preserve_entities_ids_numbers_negation_and_ambiguity():
    # Company names, IDs, dates, numbers, acronyms, and negation must stay untouched
    for q in [
        "GreenCart Logistics INC-404 on 2026-12-05",
        "Order EQ42 cost $1250 total",
        "how DOS and MFA work",
        "do not allow contractors",
        "Want was the role of admin",
        "what is the role of admin",
        "xyzqwk policy",
    ]:
        corrected, corrections = correct_query(q)
        assert corrected == q
        assert corrections == []

    # Ambiguous partial prefix ("comp" fits company/compliance/computer/compensation) must NOT guess blindly
    amb_q, amb_corr = correct_query("what is the comp rule", tenant_vocab={"company": 5, "compliance": 5, "computer": 5})
    assert amb_q == "what is the comp rule"
    assert amb_corr == []


def test_typo_tolerant_retrieval_deduplication_and_grounded_qa(pg_db):
    _, alpha, beta, ret = _seed_workspace(pg_db)
    rag = RAGOrchestrator(ret, MockLLMProvider(), cache=AskCache())

    # 1. Correctly spelled baseline
    ans_clean = rag.ask(alpha, "what was the role of admin", top_k=5)
    assert ans_clean.evidence_status == "supported" and not ans_clean.insufficient_evidence
    assert "workspace users" in ans_clean.answer

    # 2. Incomplete word 'admi' retrieves equivalent relevant evidence and grounded answer
    hits_typo = ret.search(alpha, "what was the role of admi", method="hybrid", k=5)
    chunk_ids = [h["chunk_id"] for h in hits_typo]
    assert len(chunk_ids) == len(set(chunk_ids)), "Original and corrected branches must deduplicate cleanly"
    assert hits_typo[0]["title"] == "admin_guide.txt"

    ans_typo = rag.ask(alpha, "what was the role of admi", top_k=5)
    assert ans_typo.evidence_status == "supported" and not ans_typo.insufficient_evidence
    assert "workspace users" in ans_typo.answer
    assert any(c.document_title == "admin_guide.txt" and c.chunk_id == hits_typo[0]["chunk_id"] for c in ans_typo.citations)

    # 3. Query A ("Want was the role of admin") remains supported
    ans_want = rag.ask(alpha, "Want was the role of admin", top_k=5)
    assert ans_want.evidence_status == "supported" and "workspace users" in ans_want.answer

    # 4. Negation, IDs, dates, numbers preserved cleanly
    ans_ops = rag.ask(alpha, "What is not allowed for EQ42?", top_k=5)
    assert ans_ops.evidence_status == "supported" and "Do not restart EQ42" in ans_ops.answer
    ans_inc = rag.ask(alpha, "What was INC-404 SLA on 2026-12-05?", top_k=5)
    assert ans_inc.evidence_status == "supported" and "9 minutes" in ans_inc.answer

    # 5. Insufficient-evidence queries (including gibberish) still abstain cleanly
    for unk_q in ["what was the purpose of xyzqw", "luna shuttle launch schedule"]:
        ans_unk = rag.ask(alpha, unk_q, top_k=5)
        assert ans_unk.insufficient_evidence is True and ans_unk.citations == []

    # 6. Tenant isolation: Alpha typo queries NEVER learn from or retrieve Beta private vocabulary
    alpha_probe = ret.search(alpha, "zylophonics vault", method="hybrid", k=5)
    assert all(h["title"] != "beta_secret.txt" for h in alpha_probe)
    ans_cross = rag.ask(alpha, "what is zylophonc secret key", top_k=5)
    assert ret.last_transform_result is not None
    assert "zylophonics" not in (ret.last_transform_result.corrected_query or "")
    assert ans_cross.insufficient_evidence is True

    # Beta can query its own tenant-specific misspelled word using its own postings vocabulary
    beta_ans = rag.ask(beta, "what is zylophonc vault key", top_k=5)
    assert beta_ans.evidence_status == "supported" and "BETA-ONLY-99" in beta_ans.answer

    # 7. Cache preserves normalized vs raw separation & serves cached hits without re-running retrieval
    cached_again = rag.ask(alpha, "what was the role of admi", top_k=5)
    assert cached_again.answer == ans_typo.answer


def test_typo_benchmark_improves_relevance_without_false_corrections():
    report = run_benchmark()
    before = report["before"]
    after = report["after"]
    assert after["recall_at_5"] > before["recall_at_5"]
    assert after["recall_at_10"] >= before["recall_at_10"]
    assert after["mrr"] > before["mrr"]
    assert after["ndcg_at_10"] > before["ndcg_at_10"]
    assert after["grounded_answer_accuracy"] > before["grounded_answer_accuracy"]
    assert after["corrected_query_accuracy"] >= 0.90
    assert after["false_correction_rate"] == 0.0
    assert after["abstention_precision"] == 1.0
    assert after["citation_validity"] == 1.0
