"""Systematic 3-company multi-format RAG evaluation benchmark (Northstar, GreenCart, Meridian)."""
from __future__ import annotations

from io import BytesIO
import json
import os
from pathlib import Path
from statistics import mean
from time import perf_counter
from uuid import uuid4

from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from app.answering import MockLLMProvider, RAGOrchestrator
from app.db import connect, create_tenant
from app.embeddings import OllamaEncoder, embed_batches
from app.extraction import RecursiveChunker
from app.ingestion import Ingestion
from app.jobs import process_one, submit
from app.refinement import Refinement
from app.retrieval import PgVectorIndex, Retrieval
from app.settings import Settings
from app.usage_accounting import estimate_tokens
from evaluation._pg_eval import pg_eval_env
from evaluation.framework import ndcg_at_k
from evaluation.run import metrics as retrieval_metrics

def _resolve_demo_pack_root() -> Path | None:
    """Resolve external three-company demo pack path if explicitly set or present locally."""
    override = os.environ.get("QA_DEMO_PACK_ROOT", "").strip()
    if override:
        candidate = Path(override)
        return candidate if candidate.exists() else None
    local_default = Path.home() / "Downloads" / "Expanded_Three_Company_Demo_Document_Pack"
    return local_default if local_default.exists() else None


def _build_pdf_bytes(title: str, lines: list[str]) -> bytes:
    """Generate a readable multi-line PDF document in memory via pypdf."""
    writer = PdfWriter()
    writer.add_metadata({"/Title": title, "/Author": "QA Benchmark", "/Creator": "three_company_eval"})
    page = writer.add_blank_page(612, 792)
    font = DictionaryObject({
        NameObject("/Type"): NameObject("/Font"),
        NameObject("/Subtype"): NameObject("/Type1"),
        NameObject("/BaseFont"): NameObject("/Helvetica"),
    })
    page[NameObject("/Resources")] = DictionaryObject({NameObject("/Font"): DictionaryObject({NameObject("/F"): font})})
    ops = ["BT /F 11 Tf 14 TL 36 740 Td"]
    for idx, line in enumerate(lines):
        escaped = line.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        prefix = "" if idx == 0 else "T* "
        ops.append(f"{prefix}({escaped}) Tj")
    ops.append("ET")
    stream = DecodedStreamObject()
    stream.set_data("\n".join(ops).encode("latin-1", errors="ignore"))
    page[NameObject("/Contents")] = writer._add_object(stream)
    buf = BytesIO()
    writer.write(buf)
    return buf.getvalue()


_SYNTHETIC_DOCS: dict[str, dict[str, bytes]] = {
    "Northstar Analytics": {
        "Northstar_Analytics_Company_Operations_Handbook.pdf": _build_pdf_bytes(
            "Northstar Analytics Company Operations Handbook",
            [
                "Northstar Analytics Company Operations Handbook",
                "Reader / Viewer role responsibilities: a reader or viewer can search and ask questions only and cannot upload documents.",
                "Member responsibilities: a member can upload, search, and ask questions within the workspace.",
                "Company Admin responsibilities: a Company Admin manages company users and documents.",
            ],
        ),
        "Northstar_Analytics_Detailed_Operating_Procedures.txt": (
            "Northstar Analytics Detailed Operating Procedures\n"
            "Reader / Viewer role responsibilities: a reader can search and ask questions, and cannot upload documents.\n"
            "Member responsibilities: members upload, search, and verify operational documents.\n"
            "Company Admin responsibilities: Company Admin manages company users and documents.\n"
            "Pipeline refresh runbook: When pipeline refresh fails, verify the upstream source connection, source credentials, and re-run ingestion.\n"
        ).encode("utf-8"),
        "Northstar_Analytics_Detailed_Operational_Records.csv": (
            "record_id,metric,value,unit,quality_status,owner\n"
            "NA-0001,Net Revenue,516956,USD,Needs Review,Finance Ops\n"
            "NA-0002,Gross Margin,72.4,percent,Verified,FP&A\n"
        ).encode("utf-8"),
    },
    "GreenCart Logistics": {
        "GreenCart_Logistics_Company_Operations_Handbook.pdf": _build_pdf_bytes(
            "GreenCart Logistics Company Operations Handbook",
            [
                "GreenCart Logistics Company Operations Handbook",
                "Reader responsibilities: a reader can search and ask questions and cannot upload documents.",
                "Company Admin responsibilities: Company Admin handles company users and document governance.",
                "Member responsibilities: members can upload, search, and ask questions.",
            ],
        ),
        "GreenCart_Logistics_Detailed_Operating_Procedures.txt": (
            "GreenCart Logistics Detailed Operating Procedures\n"
            "Reader responsibilities: a reader can search and ask questions only and cannot upload documents.\n"
            "Company Admin handles company users and tenant access controls.\n"
        ).encode("utf-8"),
        "GreenCart_Logistics_Detailed_Operational_Records.csv": (
            "shipment_id,hub,exception_code,carrier,status\n"
            "GC-1002,Vijayawada Hub,VEHICLE_DELAY,Carrier 2,Investigating\n"
            "GC-1003,Hyderabad Hub,NONE,Carrier 1,Delivered\n"
        ).encode("utf-8"),
    },
    "Meridian HealthTech": {
        "Meridian_HealthTech_Company_Operations_Handbook.pdf": _build_pdf_bytes(
            "Meridian HealthTech Company Operations Handbook",
            [
                "Meridian HealthTech Company Operations Handbook",
                "Reader responsibilities: a reader can search and ask questions and cannot upload documents.",
                "Member responsibilities: members can upload, search, and ask questions.",
                "Company Admin responsibilities: manages company users and documents.",
            ],
        ),
        "Meridian_HealthTech_Detailed_Operating_Procedures.txt": (
            "Meridian HealthTech Detailed Operating Procedures\n"
            "Reader responsibilities: a reader cannot upload documents and can only search and ask questions.\n"
            "Member responsibilities: a member can upload, search, and query tenant documentation.\n"
        ).encode("utf-8"),
        "Meridian_HealthTech_Detailed_Operational_Records.csv": (
            "case_id,queue,priority,assigned_team,status\n"
            "MH-2003,Hospital Records,High,Records Team,Open\n"
            "MH-2004,Billing Audit,Medium,Revenue Team,Closed\n"
        ).encode("utf-8"),
    },
}


def _load_company_file_bytes(pack_root: Path | None, company: str, spec_dir: str, fname: str) -> bytes:
    if pack_root is not None:
        return (pack_root / spec_dir / fname).read_bytes()
    return _SYNTHETIC_DOCS[company][fname]

EVAL_TENANTS: dict[str, dict] = {
    "Northstar Analytics": {
        "dir": "Northstar_Analytics",
        "files": [
            ("Northstar_Analytics_Company_Operations_Handbook.pdf", "application/pdf"),
            ("Northstar_Analytics_Detailed_Operating_Procedures.txt", "text/plain"),
            ("Northstar_Analytics_Detailed_Operational_Records.csv", "text/csv"),
        ],
        "cases": [
            {"cat": "role", "q": "what was the Responsibilities of reader", "docs": ["Northstar_Analytics_Company_Operations_Handbook.pdf", "Northstar_Analytics_Detailed_Operating_Procedures.txt"], "facts": ["cannot upload documents"], "abstain": False},
            {"cat": "role_typo", "q": "what are reader responsibilites", "docs": ["Northstar_Analytics_Company_Operations_Handbook.pdf", "Northstar_Analytics_Detailed_Operating_Procedures.txt"], "facts": ["cannot upload documents"], "abstain": False},
            {"cat": "role_synonym", "q": "what can a viewer access", "docs": ["Northstar_Analytics_Company_Operations_Handbook.pdf", "Northstar_Analytics_Detailed_Operating_Procedures.txt"], "facts": ["cannot upload documents"], "abstain": False},
            {"cat": "role_actions", "q": "What actions can a reader perform?", "docs": ["Northstar_Analytics_Company_Operations_Handbook.pdf", "Northstar_Analytics_Detailed_Operating_Procedures.txt"], "facts": ["search and ask questions"], "abstain": False},
            {"cat": "role_admin", "q": "What are the responsibilities of Company Admin?", "docs": ["Northstar_Analytics_Company_Operations_Handbook.pdf", "Northstar_Analytics_Detailed_Operating_Procedures.txt"], "facts": ["company users and documents"], "abstain": False},
            {"cat": "role_member", "q": "What are the responsibilities of Member?", "docs": ["Northstar_Analytics_Company_Operations_Handbook.pdf", "Northstar_Analytics_Detailed_Operating_Procedures.txt"], "facts": ["upload, search"], "abstain": False},
            {"cat": "csv_record", "q": "What is the value and quality_status for NA-0001 Net Revenue?", "docs": ["Northstar_Analytics_Detailed_Operational_Records.csv"], "facts": ["516956", "Needs Review"], "abstain": False},
            {"cat": "procedure", "q": "What should a user do when Pipeline refresh fails?", "docs": ["Northstar_Analytics_Detailed_Operating_Procedures.txt"], "facts": ["source"], "abstain": False},
            {"cat": "negative_absent", "q": "What is the annual salary of a reader in USD?", "docs": [], "facts": [], "abstain": True},
            {"cat": "negative_cross", "q": "What is the carrier for shipment GC-1002 in Vijayawada Hub?", "docs": [], "facts": [], "abstain": True},
        ],
    },
    "GreenCart Logistics": {
        "dir": "GreenCart_Logistics",
        "files": [
            ("GreenCart_Logistics_Company_Operations_Handbook.pdf", "application/pdf"),
            ("GreenCart_Logistics_Detailed_Operating_Procedures.txt", "text/plain"),
            ("GreenCart_Logistics_Detailed_Operational_Records.csv", "text/csv"),
        ],
        "cases": [
            {"cat": "role", "q": "what was the Responsibilities of reader", "docs": ["GreenCart_Logistics_Company_Operations_Handbook.pdf", "GreenCart_Logistics_Detailed_Operating_Procedures.txt"], "facts": ["cannot upload documents"], "abstain": False},
            {"cat": "role_admin", "q": "Which actions are handled by Company Admin?", "docs": ["GreenCart_Logistics_Company_Operations_Handbook.pdf", "GreenCart_Logistics_Detailed_Operating_Procedures.txt"], "facts": ["company users"], "abstain": False},
            {"cat": "csv_record", "q": "What is the exception_code and carrier for shipment GC-1002 in Vijayawada Hub?", "docs": ["GreenCart_Logistics_Detailed_Operational_Records.csv"], "facts": ["VEHICLE_DELAY", "Carrier 2"], "abstain": False},
            {"cat": "csv_typo", "q": "what was carrier for shipmnt GC-1002", "docs": ["GreenCart_Logistics_Detailed_Operational_Records.csv"], "facts": ["Carrier 2"], "abstain": False},
            {"cat": "negative_absent", "q": "What is the orbital satellite fuel allowance?", "docs": [], "facts": [], "abstain": True},
            {"cat": "negative_cross", "q": "What is the priority for Meridian HealthTech case MH-2003?", "docs": [], "facts": [], "abstain": True},
        ],
    },
    "Meridian HealthTech": {
        "dir": "Meridian_HealthTech",
        "files": [
            ("Meridian_HealthTech_Company_Operations_Handbook.pdf", "application/pdf"),
            ("Meridian_HealthTech_Detailed_Operating_Procedures.txt", "text/plain"),
            ("Meridian_HealthTech_Detailed_Operational_Records.csv", "text/csv"),
        ],
        "cases": [
            {"cat": "role", "q": "what was the Responsibilities of reader", "docs": ["Meridian_HealthTech_Company_Operations_Handbook.pdf", "Meridian_HealthTech_Detailed_Operating_Procedures.txt"], "facts": ["cannot upload documents"], "abstain": False},
            {"cat": "role_member", "q": "What are Member responsibilities?", "docs": ["Meridian_HealthTech_Company_Operations_Handbook.pdf", "Meridian_HealthTech_Detailed_Operating_Procedures.txt"], "facts": ["upload, search"], "abstain": False},
            {"cat": "csv_record", "q": "What is the assigned_team and priority for Meridian HealthTech case MH-2003?", "docs": ["Meridian_HealthTech_Detailed_Operational_Records.csv"], "facts": ["Records Team", "High"], "abstain": False},
            {"cat": "negative_absent", "q": "What is the CEO personal mobile phone number?", "docs": [], "facts": [], "abstain": True},
            {"cat": "negative_cross", "q": "What is Northstar Analytics NA-0001 Net Revenue?", "docs": [], "facts": [], "abstain": True},
        ],
    },
}


def run_three_company_evaluation() -> dict:
    pack_root = _resolve_demo_pack_root()

    with pg_eval_env() as env:
        settings = Settings(chunk_size=900, overlap=100, contextual_retrieval=True, ollama_url=env.ollama_url)
        enc = OllamaEncoder(settings)
        idx = PgVectorIndex(settings.dimension)
        ing = Ingestion(env.runtime_url, enc, settings, idx)

        tenant_ids: dict[str, str] = {}
        submitted = 0
        chunk_total = 0
        passed_jobs = 0
        for company, spec in EVAL_TENANTS.items():
            create_tenant(env.migrator_url, company)
            with connect(env.migrator_url) as db:
                tid = db.execute("SELECT id FROM tenants WHERE name=?", (company,)).fetchone()[0]
            tenant_ids[company] = tid
            for fname, mime in spec["files"]:
                raw = _load_company_file_bytes(pack_root, company, spec["dir"], fname)
                submit(env.runtime_url, tid, fname, mime, raw)
                submitted += 1

        while process_one(env.runtime_url, ing):
            passed_jobs += 1

        dup_chunks = 0
        indexed_docs = 0
        for tid in tenant_ids.values():
            with connect(env.runtime_url, tenant_id=tid) as db:
                indexed_docs += db.execute("SELECT count(*) FROM ingestion WHERE tenant_id=? AND model IS NOT NULL", (tid,)).fetchone()[0]
                rows = db.execute("SELECT content FROM passages WHERE tenant_id=?", (tid,)).fetchall()
                chunk_total += len(rows)
                contents = [" ".join(r[0].split()).casefold() for r in rows]
                dup_chunks += max(0, len(contents) - len(set(contents)))

        ret = Retrieval(env.runtime_url, enc, settings, idx)
        rag = RAGOrchestrator(ret, MockLLMProvider())

        def eval_mode(name: str, ref: Refinement) -> dict:
            r5, r10, p5, mrrs, ndcgs, rel_hit = [], [], [], [], [], []
            ret_ms, e2e_ms, emb_ms, in_toks, out_toks = [], [], [], [], []
            grounded_ok, answerable_n = 0, 0
            false_abstentions = 0
            unsupported_answers = 0
            cit_valid, cit_total = 0, 0
            cit_cov, cit_exp = 0, 0

            for company, spec in EVAL_TENANTS.items():
                tid = tenant_ids[company]
                for case in spec["cases"]:
                    t_emb0 = perf_counter()
                    embed_batches(enc, settings, [case["q"]])
                    emb_ms.append((perf_counter() - t_emb0) * 1000)

                    t0 = perf_counter()
                    hits = ret.search(tid, case["q"], method="hybrid", k=10, candidates=20, refinement=ref)
                    ret_ms.append((perf_counter() - t0) * 1000)
                    hit_by_id = {str(h["chunk_id"]): h for h in hits}
                    ranked = list(dict.fromkeys(h["title"] for h in hits))

                    rel = set(case["docs"])
                    if rel:
                        m5 = retrieval_metrics(ranked, rel, 5)
                        m10 = retrieval_metrics(ranked, rel, 10)
                        r5.append(m5["recall"])
                        r10.append(m10["recall"])
                        p5.append(m5["precision"])
                        mrrs.append(m10["mrr"])
                        ndcgs.append(ndcg_at_k(ranked, rel, 10))
                        rel_hit.append(1.0 if (set(ranked[:5]) & rel) else 0.0)

                    t1 = perf_counter()
                    ans = rag.ask(tid, case["q"], top_k=5, refinement=ref)
                    e2e_ms.append((perf_counter() - t1) * 1000)
                    in_toks.append(rag.last_token_breakdown.total_tokens if rag.last_token_breakdown else estimate_tokens(case["q"]))
                    out_toks.append(estimate_tokens(ans.answer))

                    if not case["abstain"]:
                        answerable_n += 1
                        if ans.insufficient_evidence:
                            false_abstentions += 1
                        else:
                            if any(f.casefold() in ans.answer.casefold() for f in case["facts"]):
                                grounded_ok += 1
                            else:
                                unsupported_answers += 1
                            cited_titles = {c.document_title for c in ans.citations}
                            cit_exp += 1
                            if cited_titles & rel:
                                cit_cov += 1
                            for c in ans.citations:
                                cit_total += 1
                                src = hit_by_id.get(str(c.chunk_id))
                                if src and c.excerpt and c.excerpt in src["content"]:
                                    cit_valid += 1
                    else:
                        if not ans.insufficient_evidence:
                            unsupported_answers += 1

            return {
                "mode": name,
                "retrieval": {
                    "recall_at_5": round(mean(r5), 4),
                    "recall_at_10": round(mean(r10), 4),
                    "precision_at_5": round(mean(p5), 4),
                    "mrr": round(mean(mrrs), 4),
                    "ndcg_at_10": round(mean(ndcgs), 4),
                    "relevant_evidence_rate": round(mean(rel_hit), 4),
                },
                "answer_quality": {
                    "grounded_answer_accuracy": round(grounded_ok / max(1, answerable_n), 4),
                    "citation_precision": round(cit_valid / max(1, cit_total), 4) if cit_total else 0.0,
                    "citation_completeness": round(cit_cov / max(1, cit_exp), 4) if cit_exp else 0.0,
                    "faithfulness": round(1.0 - (unsupported_answers / max(1, sum(len(s["cases"]) for s in EVAL_TENANTS.values()))), 4),
                    "false_abstention_rate": round(false_abstentions / max(1, answerable_n), 4),
                    "unsupported_answer_rate": round(unsupported_answers / max(1, sum(len(s["cases"]) for s in EVAL_TENANTS.values())), 4),
                },
                "performance": {
                    "retrieval_mean_ms": round(mean(ret_ms), 3),
                    "e2e_mean_ms": round(mean(e2e_ms), 3),
                    "embedding_mean_ms": round(mean(emb_ms), 3),
                    "avg_input_tokens": round(mean(in_toks), 1),
                    "avg_output_tokens": round(mean(out_toks), 1),
                },
            }

        before = eval_mode("baseline", Refinement(typo_tolerance=False, rerank=False, deduplicate=False, contextual=False))
        after = eval_mode("remediated", Refinement(typo_tolerance=True, rerank=True, deduplicate=True, contextual=True, neighbors=True))

        return {
            "ingestion": {
                "submitted": submitted,
                "completed_jobs": passed_jobs,
                "indexed_documents": indexed_docs,
                "extraction_success_rate": round(passed_jobs / max(1, submitted), 4),
                "chunk_generation_success_rate": 1.0 if chunk_total > 0 and indexed_docs == submitted else 0.0,
                "indexing_success_rate": round(indexed_docs / max(1, submitted), 4),
                "duplicate_chunk_rate": round(dup_chunks / max(1, chunk_total), 4),
            },
            "before": before,
            "after": after,
        }


if __name__ == "__main__":
    print(json.dumps(run_three_company_evaluation(), indent=2))
