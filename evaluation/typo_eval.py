"""Reproducible Phase 7 evaluation benchmark measuring Before vs After typo-tolerant RAG."""
from __future__ import annotations

from json import dumps
import json
from pathlib import Path
from statistics import mean
from tempfile import TemporaryDirectory
from time import perf_counter
from uuid import NAMESPACE_URL, uuid5

from app.answering import MockLLMProvider, RAGOrchestrator
from app.db import connect, create_tenant, migrate
from app.embeddings import LocalEncoder
from app.extraction import Source
from app.ingestion import Ingestion
from app.query_transform import correct_query
from app.refinement import Refinement
from app.retrieval import Retrieval, SQLiteIndex
from app.settings import Settings
from evaluation.framework import ndcg_at_k, percentile
from evaluation.run import metrics as retrieval_metrics


EVAL_DOCUMENTS: dict[str, tuple[str, dict[str, str]]] = {
    "admin_role": (
        "The Company Admin role manages workspace users, generates onboarding invites, "
        "revokes inactive accounts, and audits document ingestion status across the tenant.",
        {"department": "security", "topic": "administration"},
    ),
    "upload_pipeline": (
        "Document upload accepts PDF, TXT, DOCX, PPTX, and CSV files up to 4 MB. "
        "Files enter the background queue where text is extracted, chunked, and indexed.",
        {"department": "engineering", "topic": "ingestion"},
    ),
    "hybrid_search": (
        "Hybrid search combines dense vector similarity and BM25 lexical scoring via "
        "Reciprocal Rank Fusion (RRF), followed by optional cross-encoder reranking.",
        {"department": "engineering", "topic": "retrieval"},
    ),
    "company_policy": (
        "Company policy grants full-time employees 20 annual vacation days and requires "
        "manager approval with itemized receipts for travel reimbursement up to 1500 dollars.",
        {"department": "hr", "topic": "policy"},
    ),
    "security_auth": (
        "Multi-factor authentication (MFA) and single sign-on (SSO) protect tenant workspaces. "
        "Role-based access control (RBAC) restricts administrative actions and enforces password rules.",
        {"department": "security", "topic": "authentication"},
    ),
    "greencart_ops": (
        "GreenCart Logistics ticket INC-404 on 2026-12-05 had standby failover completed in 9 minutes. "
        "Equipment order EQ42 and shipment ORD-101 are strictly restricted and must not be modified without supervisor sign-off.",
        {"department": "operations", "topic": "logistics"},
    ),
    "billing_guide": (
        "Monthly invoices are generated on the 1st business day and settled via ACH or corporate card.",
        {"department": "finance", "topic": "billing"},
    ),
    "hardware_guide": (
        "Engineering workstation refreshes occur every 36 months and require IT inventory asset tagging.",
        {"department": "it", "topic": "hardware"},
    ),
    "parental_policy": (
        "Primary and secondary caregivers receive 16 weeks of paid parental leave following birth or adoption.",
        {"department": "hr", "topic": "parental"},
    ),
    "oncall_runbook": (
        "Primary on-call responders acknowledge severity-1 alerts within 15 minutes and escalate to incident command.",
        {"department": "sre", "topic": "oncall"},
    ),
    "training_budget": (
        "Each engineer is allocated 2000 dollars annually for approved conferences, courses, and certifications.",
        {"department": "hr", "topic": "training"},
    ),
    "remote_work": (
        "Hybrid schedules allow three days per week from home after completing probation.",
        {"department": "hr", "topic": "remote"},
    ),
    "data_retention": (
        "Audit logs and deleted workspace archives are purged automatically after 365 days under retention schedules.",
        {"department": "compliance", "topic": "retention"},
    ),
    "disaster_dr": (
        "Regional database failover targets Recovery Time Objective of 15 minutes across availability zones.",
        {"department": "sre", "topic": "dr"},
    ),
}


EVAL_CASES: list[dict] = [
    # A. Correctly spelled
    {"category": "A_clean", "query": "what was the role of admin", "expected_docs": ["admin_role"], "expected_facts": ["workspace users", "invites"], "expect_abstain": False, "expected_corrected": None},
    {"category": "A_clean", "query": "how does document upload work", "expected_docs": ["upload_pipeline"], "expected_facts": ["4 MB", "chunked"], "expect_abstain": False, "expected_corrected": None},
    {"category": "A_clean", "query": "explain hybrid search", "expected_docs": ["hybrid_search"], "expected_facts": ["Reciprocal Rank Fusion", "BM25"], "expect_abstain": False, "expected_corrected": None},
    # B. Single-character omissions
    {"category": "B_omission", "query": "what was the role of admi", "expected_docs": ["admin_role"], "expected_facts": ["workspace users"], "expect_abstain": False, "expected_corrected": "what was the role of admin"},
    {"category": "B_omission", "query": "explain the admn role", "expected_docs": ["admin_role"], "expected_facts": ["workspace users"], "expect_abstain": False, "expected_corrected": "explain the admin role"},
    {"category": "B_omission", "query": "wat was the role of admin", "expected_docs": ["admin_role"], "expected_facts": ["workspace users"], "expect_abstain": False, "expected_corrected": "what was the role of admin"},
    {"category": "B_omission", "query": "how dos document upload work", "expected_docs": ["upload_pipeline"], "expected_facts": ["4 MB"], "expect_abstain": False, "expected_corrected": "how does document upload work"},
    {"category": "B_omission", "query": "how does documnt upload work", "expected_docs": ["upload_pipeline"], "expected_facts": ["4 MB"], "expect_abstain": False, "expected_corrected": "how does document upload work"},
    {"category": "B_omission", "query": "what is the compny policy on vacation", "expected_docs": ["company_policy"], "expected_facts": ["20 annual vacation"], "expect_abstain": False, "expected_corrected": "what is the company policy on vacation"},
    # C. Character substitutions
    {"category": "C_substitution", "query": "explain hybred search", "expected_docs": ["hybrid_search"], "expected_facts": ["Reciprocal Rank Fusion"], "expect_abstain": False, "expected_corrected": "explain hybrid search"},
    {"category": "C_substitution", "query": "travel reimbursement reciepts policy", "expected_docs": ["company_policy"], "expected_facts": ["receipts", "1500"], "expect_abstain": False, "expected_corrected": "travel reimbursement receipts policy"},
    # D. Character transpositions
    {"category": "D_transposition", "query": "explain hybird search", "expected_docs": ["hybrid_search"], "expected_facts": ["Reciprocal Rank Fusion"], "expect_abstain": False, "expected_corrected": "explain hybrid search"},
    {"category": "D_transposition", "query": "hybrid serach reranking", "expected_docs": ["hybrid_search"], "expected_facts": ["BM25", "reranking"], "expect_abstain": False, "expected_corrected": "hybrid search reranking"},
    # E. Extra characters
    {"category": "E_extra", "query": "what was the role of addmin", "expected_docs": ["admin_role"], "expected_facts": ["workspace users"], "expect_abstain": False, "expected_corrected": "what was the role of admin"},
    {"category": "E_extra", "query": "explain documeent upload pipeline", "expected_docs": ["upload_pipeline"], "expected_facts": ["4 MB", "background queue"], "expect_abstain": False, "expected_corrected": "explain document upload pipeline"},
    # F. Multiple typos in a single query
    {"category": "F_multi_typo", "query": "wat was te rol of admi", "expected_docs": ["admin_role"], "expected_facts": ["workspace users"], "expect_abstain": False, "expected_corrected": "what was te role of admin"},
    {"category": "F_multi_typo", "query": "how dos documnt uplod work", "expected_docs": ["upload_pipeline"], "expected_facts": ["4 MB"], "expect_abstain": False, "expected_corrected": "how does document upload work"},
    {"category": "F_multi_typo", "query": "explin hybird serch", "expected_docs": ["hybrid_search"], "expected_facts": ["BM25", "RRF"], "expect_abstain": False, "expected_corrected": "explain hybrid search"},
    # G. Case and whitespace variations
    {"category": "G_case_ws", "query": "   WHAT   was  the ROLE of   admi  ", "expected_docs": ["admin_role"], "expected_facts": ["workspace users"], "expect_abstain": False, "expected_corrected": "WHAT was the ROLE of admin"},
    {"category": "G_case_ws", "query": "  Want   was the role of admin ", "expected_docs": ["admin_role"], "expected_facts": ["workspace users"], "expect_abstain": False, "expected_corrected": None},
    # H. Technical terminology & acronyms (must remain intact)
    {"category": "H_acronyms", "query": "how do MFA and SSO protect workspaces", "expected_docs": ["security_auth"], "expected_facts": ["MFA", "SSO"], "expect_abstain": False, "expected_corrected": None},
    {"category": "H_acronyms", "query": "what does RBAC restrict", "expected_docs": ["security_auth"], "expected_facts": ["RBAC"], "expect_abstain": False, "expected_corrected": None},
    # I. Protected entities, IDs, dates, numbers, and negations
    {"category": "I_protected", "query": "GreenCart Logistics INC-404 on 2026-12-05", "expected_docs": ["greencart_ops"], "expected_facts": ["9 minutes"], "expect_abstain": False, "expected_corrected": None},
    {"category": "I_protected", "query": "must shipment ORD-101 not be modified without supervisor sign-off", "expected_docs": ["greencart_ops"], "expected_facts": ["ORD-101"], "expect_abstain": False, "expected_corrected": None},
    # J. Insufficient-evidence queries (must still abstain!)
    {"category": "J_abstain", "query": "what is the luna shuttle launch schedule", "expected_docs": [], "expected_facts": [], "expect_abstain": True, "expected_corrected": None},
    {"category": "J_abstain", "query": "what was the purpose of xyzqw", "expected_docs": [], "expected_facts": [], "expect_abstain": True, "expected_corrected": None},
    {"category": "J_abstain", "query": "what is planetary telemetry quota", "expected_docs": [], "expected_facts": [], "expect_abstain": True, "expected_corrected": None},
]


def _run_mode(ret: Retrieval, rag: RAGOrchestrator, tenant: str, *, typo_tolerance: bool, tenant_vocab: dict[str, int]) -> dict:
    r5, r10, p5, mrrs, ndcgs = [], [], [], [], []
    latencies: list[float] = []
    typo_latencies: list[float] = []
    corr_expected_total = 0
    corr_expected_hit = 0
    protected_total = 0
    false_corr_count = 0
    abstain_total_pred = 0
    abstain_true_pos = 0
    grounded_total = 0
    grounded_hit = 0
    citation_total = 0
    citation_valid = 0

    for case in EVAL_CASES:
        q = case["query"]
        ref = Refinement(typo_tolerance=typo_tolerance, rerank=True, deduplicate=True)

        t0 = perf_counter()
        if typo_tolerance:
            cq, _ = correct_query(q, tenant_vocab=tenant_vocab, min_confidence=ret.settings.typo_confidence_threshold)
        else:
            cq = q
        typo_latencies.append((perf_counter() - t0) * 1000)

        expected_corr = case["expected_corrected"]
        if expected_corr is not None:
            corr_expected_total += 1
            if typo_tolerance and cq.casefold() == expected_corr.casefold():
                corr_expected_hit += 1
        else:
            protected_total += 1
            if typo_tolerance and cq.casefold() != " ".join(q.split()).casefold():
                false_corr_count += 1

        t_ret = perf_counter()
        hits = ret.search(tenant, q, method="hybrid", k=10, candidates=20, refinement=ref)
        latencies.append((perf_counter() - t_ret) * 1000)

        ranked_docs = list(dict.fromkeys(h["title"].removesuffix(".txt") for h in hits))
        rel = set(case["expected_docs"])
        if rel:
            m5 = retrieval_metrics(ranked_docs, rel, 5)
            m10 = retrieval_metrics(ranked_docs, rel, 10)
            r5.append(m5["recall"])
            r10.append(m10["recall"])
            p5.append(m5["precision"])
            mrrs.append(m10["mrr"])
            ndcgs.append(ndcg_at_k(ranked_docs, rel, 10))

        ans = rag.ask(tenant, q, top_k=5, refinement=ref)
        hit_map = {str(h["chunk_id"]): h for h in hits}
        if ans.insufficient_evidence:
            abstain_total_pred += 1
            if case["expect_abstain"]:
                abstain_true_pos += 1
        elif not case["expect_abstain"]:
            ans_low = ans.answer.casefold()
            if any(f.casefold() in ans_low for f in case["expected_facts"]):
                grounded_hit += 1
            for cit in ans.citations:
                citation_total += 1
                src_hit = hit_map.get(str(cit.chunk_id))
                if (
                    src_hit is not None
                    and src_hit["title"] == cit.document_title
                    and cit.excerpt
                    and cit.excerpt in src_hit["content"]
                ):
                    citation_valid += 1
        elif case["expect_abstain"]:
            # False answer on an unanswerable query reduces abstention precision via numerator not incrementing
            pass

    expected_non_abstain = sum(1 for c in EVAL_CASES if not c["expect_abstain"])
    return {
        "recall_at_5": round(mean(r5), 4),
        "recall_at_10": round(mean(r10), 4),
        "precision_at_5": round(mean(p5), 4),
        "mrr": round(mean(mrrs), 4),
        "ndcg_at_10": round(mean(ndcgs), 4),
        "corrected_query_accuracy": round(corr_expected_hit / max(1, corr_expected_total), 4),
        "false_correction_rate": round(false_corr_count / max(1, protected_total), 4),
        "abstention_precision": round(abstain_true_pos / max(1, abstain_total_pred), 4),
        "grounded_answer_accuracy": round(grounded_hit / max(1, expected_non_abstain), 4),
        "citation_validity": round(citation_valid / max(1, citation_total), 4) if citation_total else 0.0,
        "retrieval_mean_ms": round(mean(latencies), 3),
        "retrieval_p95_ms": round(percentile(latencies, 95), 3),
        "correction_mean_ms": round(mean(typo_latencies), 3),
    }


def run_benchmark() -> dict:
    with TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "typo_eval.db"
        migrate(db_path)
        tenant = str(uuid5(NAMESPACE_URL, "typo-eval:tenant"))
        with connect(db_path) as db:
            db.execute(
                "INSERT INTO tenants(id, name, key_hash) VALUES (?, ?, ?)",
                (tenant, "EvalTenant", "typo-eval-key-hash"),
            )

        settings = Settings(chunk_size=600, overlap=80, contextual_retrieval=True)
        enc = LocalEncoder(settings)
        idx = SQLiteIndex()
        ing = Ingestion(db_path, enc, settings, idx)
        for name, (body, meta) in EVAL_DOCUMENTS.items():
            did = str(uuid5(NAMESPACE_URL, f"typo-eval:doc:{name}"))
            ing.persist(tenant, did, f"{name}.txt", "text/plain", len(body), did, Source([body], meta), new=True)

        with connect(db_path, tenant_id=tenant) as db:
            rows = db.execute("SELECT term, sum(frequency) FROM postings WHERE tenant_id=? GROUP BY term", (tenant,)).fetchall()
            tenant_vocab = {str(r[0]): int(r[1]) for r in rows}

        ret = Retrieval(db_path, enc, settings, idx)
        rag = RAGOrchestrator(ret, MockLLMProvider())
        baseline = _run_mode(ret, rag, tenant, typo_tolerance=False, tenant_vocab=tenant_vocab)
        enhanced = _run_mode(ret, rag, tenant, typo_tolerance=True, tenant_vocab=tenant_vocab)
        return {"before": baseline, "after": enhanced, "cases": len(EVAL_CASES)}


if __name__ == "__main__":
    print(json.dumps(run_benchmark(), indent=2))
