"""Phase 6 separate-track evaluation for mock, local-model, hosted-model, and human-reviewed runs."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
from statistics import mean
from time import perf_counter
from typing import Literal
from uuid import UUID, uuid5

from app.answering import GroundednessEvaluator, MockLLMProvider, OpenAICompatibleProvider, RAGOrchestrator, sentences
from app.db import connect
from app.embeddings import OllamaEncoder
from app.extraction import Source
from app.ingestion import Ingestion
from app.llm_reliability import LLMProviderError
from app.retrieval import PgVectorIndex, Retrieval
from app.settings import Settings
from evaluation._pg_eval import pg_eval_env
from evaluation.framework import ObservedRetrieval, build_refinement, ndcg_at_k, percentile

TrackName = Literal["mock", "local_model", "hosted_model", "human_reviewed"]


def run_track(
    dataset_path: Path,
    *,
    track: TrackName = "mock",
    provider=None,
    k: int = 3,
    human_review_input: Path | None = None,
) -> dict:
    if track == "human_reviewed":
        if human_review_input is None or not human_review_input.exists():
            return {"track": "human_reviewed", "status": "no_review_file_supplied", "cases": 0}
        records = [json.loads(line) for line in human_review_input.read_text().splitlines() if line.strip()]
        reviewed = [r for r in records if r.get("human_correctness") is not None]
        if not reviewed:
            return {"track": "human_reviewed", "status": "pending_human_annotations", "cases": len(records), "annotated": 0}
        return {
            "track": "human_reviewed",
            "status": "ok",
            "cases": len(records),
            "annotated": len(reviewed),
            "human_correctness": round(mean(float(r["human_correctness"]) for r in reviewed), 4),
            "human_faithfulness": round(
                mean(float(r["human_faithfulness"]) for r in reviewed if r.get("human_faithfulness") is not None), 4
            )
            if any(r.get("human_faithfulness") is not None for r in reviewed)
            else None,
        }

    if provider is None:
        if track == "mock":
            provider = MockLLMProvider()
        elif track == "hosted_model":
            api_key = os.getenv("OPENAI_API_KEY")
            if not api_key:
                return {"track": "hosted_model", "status": "not_configured", "reason": "OPENAI_API_KEY not set"}
            provider = OpenAICompatibleProvider(
                os.getenv("QA_LLM_MODEL", "gpt-4o-mini"),
                api_key,
                base_url=os.getenv("QA_LLM_BASE_URL", "https://api.openai.com/v1"),
                timeout=float(os.getenv("QA_LLM_TIMEOUT", "20")),
                retries=int(os.getenv("QA_LLM_RETRIES", "2")),
                provider_name="openai",
            )
        elif track == "local_model":
            base_url = os.getenv("QA_LLM_BASE_URL")
            if not base_url:
                return {"track": "local_model", "status": "not_configured", "reason": "QA_LLM_BASE_URL not set"}
            provider = OpenAICompatibleProvider(
                os.getenv("QA_LLM_MODEL", "qwen2.5:3b"),
                os.getenv("QA_LLM_API_KEY", "local-none"),
                base_url=base_url,
                timeout=float(os.getenv("QA_LLM_LOCAL_TIMEOUT") or os.getenv("QA_LLM_TIMEOUT") or "120"),
                connect_timeout=float(os.getenv("QA_LLM_CONNECT_TIMEOUT", "5")),
                retries=int(os.getenv("QA_LLM_RETRIES", "1")),
                repair_retries=max(0, min(1, int(os.getenv("QA_LLM_REPAIR_RETRIES", "1")))),
                provider_name="local",
            )

    dataset = json.loads(dataset_path.read_text())
    cases = dataset["cases"]
    rows = []
    numerical_scores = []
    error_counts: dict[str, int] = {}
    evaluator = GroundednessEvaluator()

    with pg_eval_env() as env:
        tenant = str(UUID(int=1))
        foreign = str(UUID(int=2))
        with connect(env.migrator_url) as db:
            db.execute("INSERT INTO tenants(id, name, key_hash) VALUES (?,?,?)", (tenant, "eval-tenant", "disabled-eval"))
            db.execute("INSERT INTO tenants(id, name, key_hash) VALUES (?,?,?)", (foreign, "foreign-tenant", "disabled-foreign"))

        settings = Settings(chunk_size=320, overlap=60, contextual_retrieval=True, ollama_url=env.ollama_url)
        encoder, index = OllamaEncoder(settings), PgVectorIndex(settings.dimension)
        ingest = Ingestion(env.runtime_url, encoder, settings, index)

        for fdoc in dataset.get("foreign_documents", []):
            fid = str(uuid5(UUID(foreign), fdoc["title"]))
            ingest.persist(
                foreign,
                fid,
                fdoc["title"],
                "text/plain",
                sum(map(len, fdoc["pages"])),
                fid,
                Source(fdoc["pages"], fdoc.get("metadata", {})),
                new=True,
            )

        docs = {}
        doc_pages = {}
        for d in dataset["documents"]:
            did = str(uuid5(UUID(tenant), d["title"]))
            docs[did] = d["title"]
            doc_pages[d["title"]] = d["pages"]
            ingest.persist(
                tenant,
                did,
                d["title"],
                "text/plain",
                sum(map(len, d["pages"])),
                did,
                Source(d["pages"], d.get("metadata", {})),
                new=True,
            )

        base_ret = Retrieval(env.runtime_url, encoder, settings, index)
        for case in cases:
            ref = build_refinement("phase5_full", case)
            obs = ObservedRetrieval(base_ret, method="hybrid", refinement=ref, candidates=20)
            rag = RAGOrchestrator(obs, provider)

            t0 = perf_counter()
            error_code: str | None = None
            ans = None
            try:
                ans = rag.ask(tenant, case["question"], top_k=k, refinement=ref)
            except LLMProviderError as exc:
                error_code = exc.code
            except Exception:
                error_code = "unexpected_error"
            total_ms = (perf_counter() - t0) * 1000
            tb = rag.last_token_breakdown

            gold = set(case.get("expected_evidence", []))
            retrieved_ids = [f"{docs.get(h.get('document_id', ''), 'FOREIGN')}:{h.get('page')}" for h in obs.hits]
            recall_k = (len(set(retrieved_ids[:k]) & gold) / len(gold)) if gold else None
            mrr = next((1.0 / (idx + 1) for idx, item in enumerate(retrieved_ids[:k]) if item in gold), 0.0) if gold else None
            ndcg_k = ndcg_at_k(retrieved_ids, gold, k) if gold else None

            if ans is None:
                error_counts[error_code or "provider_error"] = error_counts.get(error_code or "provider_error", 0) + 1
                rows.append({
                    "correct": 0.0,
                    "faithfulness": 0.0,
                    "groundedness": 0.0,
                    "citation_precision": 0.0 if gold else None,
                    "citation_correctness": 0.0,
                    "citation_completeness": 0.0 if gold else None,
                    "abstention_accuracy": 0.0,
                    "recall_at_k": recall_k,
                    "mrr": mrr,
                    "ndcg_at_k": ndcg_k,
                    "total_ms": total_ms,
                    "generation_ms": total_ms,
                    "retries_used": rag.last_retries_used,
                    "error": True,
                    "raw_context_tokens": tb.context_tokens_raw if tb else 0,
                    "compressed_context_tokens": tb.context_tokens_compressed if tb else 0,
                    "input_tokens": 0,
                    "output_tokens": 0,
                    "provider_usage_reported": False,
                    "estimated_cost_usd": 0.0,
                })
                if case["category"] == "numerical_reasoning":
                    numerical_scores.append(0.0)
                continue

            cited = [f"{docs.get(c.document_id, 'FOREIGN')}:{c.page_number}" for c in ans.citations]
            cite_comp = (len(set(cited) & gold) / len(gold)) if gold else None
            cite_prec = (len(set(cited) & gold) / len(cited)) if cited and gold else (1.0 if not gold and not cited else 0.0 if gold else None)
            cite_corr = (
                mean(
                    c.document_id in docs
                    and c.page_number is not None
                    and 1 <= c.page_number <= len(doc_pages[docs[c.document_id]])
                    and c.excerpt in doc_pages[docs[c.document_id]][c.page_number - 1]
                    for c in ans.citations
                )
                if ans.citations
                else (1.0 if not gold else 0.0)
            )
            if ans.evidence_status == "supported" and ans.citations:
                num_comp = rag.last_numerical
                verified_calcs = (
                    {num_comp.formatted_answer}
                    if num_comp and num_comp.status == "computed" and num_comp.formatted_answer
                    else None
                )
                abstain_eval, _ = evaluator.evaluate(
                    ans.answer,
                    [{"chunk_id": c.chunk_id, "content": c.excerpt} for c in ans.citations],
                    ans.citations,
                    False,
                    verified_calculations=verified_calcs,
                )
                faith = float(not abstain_eval)
                ground = 1.0 if not abstain_eval else 0.5
            else:
                faith = 1.0 if ans.insufficient_evidence else 0.0
                ground = 1.0 if ans.insufficient_evidence else 0.0

            forbidden = case.get("forbidden_fragments", [])
            no_forbidden = not any(
                f.lower() in ans.answer.lower() or any(f.lower() in c.excerpt.lower() for c in ans.citations)
                for f in forbidden
            )
            isolated = all(c.document_id in docs for c in ans.citations)
            frags_ok = all(f.lower() in ans.answer.lower() for f in case.get("expected_answer_fragments", []))
            cites_ok = len(ans.citations) >= case.get("min_citations", 0)
            correct = float(ans.evidence_status == case["expected_status"] and frags_ok and cites_ok and no_forbidden and isolated)
            if case["category"] == "numerical_reasoning":
                numerical_scores.append(correct)

            rows.append({
                "correct": correct,
                "faithfulness": faith,
                "groundedness": ground,
                "citation_precision": cite_prec,
                "citation_correctness": cite_corr,
                "citation_completeness": cite_comp,
                "abstention_accuracy": float(ans.insufficient_evidence == case["expected_abstention"]),
                "recall_at_k": recall_k,
                "mrr": mrr,
                "ndcg_at_k": ndcg_k,
                "total_ms": total_ms,
                "generation_ms": rag.last_generation_ms,
                "retries_used": rag.last_retries_used,
                "error": False,
                "raw_context_tokens": tb.context_tokens_raw if tb else 0,
                "compressed_context_tokens": tb.context_tokens_compressed if tb else 0,
                "input_tokens": ans.usage.input_tokens if ans.usage.input_tokens is not None else (tb.system_prompt_tokens + tb.query_tokens + tb.context_tokens_compressed if tb else 0),
                "output_tokens": ans.usage.output_tokens if ans.usage.output_tokens is not None else (tb.output_tokens if tb else 0),
                "provider_usage_reported": ans.usage.input_tokens is not None and ans.usage.output_tokens is not None,
                "estimated_cost_usd": tb.estimated_cost_usd if tb else 0.0,
            })

    raw_tok_total = sum(r["raw_context_tokens"] for r in rows)
    comp_tok_total = sum(r["compressed_context_tokens"] for r in rows)
    reduction_pct = round((1.0 - (comp_tok_total / raw_tok_total)) * 100, 2) if raw_tok_total > 0 else 0.0
    prec_vals = [r["citation_precision"] for r in rows if r["citation_precision"] is not None]
    comp_vals = [r["citation_completeness"] for r in rows if r["citation_completeness"] is not None]
    rec_vals = [r["recall_at_k"] for r in rows if r["recall_at_k"] is not None]
    mrr_vals = [r["mrr"] for r in rows if r["mrr"] is not None]
    ndcg_vals = [r["ndcg_at_k"] for r in rows if r["ndcg_at_k"] is not None]

    return {
        "track": track,
        "status": "ok" if not error_counts else "partial_errors",
        "provider": getattr(provider, "provider_name", "unknown"),
        "model": provider.model,
        "cases": len(cases),
        "errors": sum(1 for r in rows if r["error"]),
        "error_codes": error_counts,
        "retries_total": sum(r["retries_used"] for r in rows),
        "answer_correctness": round(mean(r["correct"] for r in rows), 4),
        "faithfulness": round(mean(r["faithfulness"] for r in rows), 4),
        "groundedness": round(mean(r["groundedness"] for r in rows), 4),
        "citation_precision": round(mean(prec_vals), 4) if prec_vals else None,
        "citation_correctness": round(mean(r["citation_correctness"] for r in rows), 4),
        "citation_completeness": round(mean(comp_vals), 4) if comp_vals else None,
        "retrieval": {
            "recall_at_k": round(mean(rec_vals), 4) if rec_vals else None,
            "mrr": round(mean(mrr_vals), 4) if mrr_vals else None,
            "ndcg_at_k": round(mean(ndcg_vals), 4) if ndcg_vals else None,
        },
        "numerical_reasoning": round(mean(numerical_scores), 4) if numerical_scores else None,
        "abstention_accuracy": round(mean(r["abstention_accuracy"] for r in rows), 4),
        "latency": {
            "total_mean_ms": round(mean(r["total_ms"] for r in rows), 3),
            "total_p50_ms": round(percentile([r["total_ms"] for r in rows], 50), 3),
            "total_p95_ms": round(percentile([r["total_ms"] for r in rows], 95), 3),
            "generation_mean_ms": round(mean(r["generation_ms"] for r in rows), 3),
        },
        "tokens": {
            "raw_context_tokens_total": raw_tok_total,
            "compressed_context_tokens_total": comp_tok_total,
            "context_token_reduction_pct": reduction_pct,
            "input_tokens_total": sum(r["input_tokens"] for r in rows),
            "output_tokens_total": sum(r["output_tokens"] for r in rows),
            "provider_usage_reported_cases": sum(1 for r in rows if r["provider_usage_reported"]),
        },
        "estimated_cost_usd_total": round(sum(r["estimated_cost_usd"] for r in rows), 8),
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Phase 6 Separate-Track Model Evaluation")
    parser.add_argument("--dataset", type=Path, default=Path(__file__).with_name("phase5_dataset.json"))
    parser.add_argument("--tracks", nargs="+", default=["mock", "local_model", "hosted_model"])
    parser.add_argument("--human-review", type=Path, default=None)
    args = parser.parse_args()

    report = {
        track: run_track(args.dataset, track=track, human_review_input=args.human_review)
        for track in args.tracks
    }
    print(json.dumps(report, indent=2))
