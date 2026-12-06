"""Reproducible Phase 5 RAG evaluation framework across retrieval, citation, generation, and latency."""
from __future__ import annotations

import argparse
from collections import defaultdict
import json
import math
from pathlib import Path
import re
from statistics import mean
from tempfile import TemporaryDirectory
from time import perf_counter
from uuid import UUID, uuid5

from app.answering import MockLLMProvider, RAGOrchestrator, provider_from_environment, sentences, terms
from app.db import connect, migrate
from app.embeddings import LocalEncoder
from app.extraction import Source
from app.ingestion import Ingestion
from app.refinement import Refinement
from app.retrieval import Retrieval, SQLiteIndex
from app.settings import Settings
from evaluation.run import metrics as retrieval_metrics


def percentile(values: list[float], q: int) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = max(0, math.ceil(q / 100 * len(ordered)) - 1)
    return ordered[index]


def ndcg_at_k(ranked: list[str], relevant: set[str], k: int) -> float:
    if not relevant:
        return 0.0
    seen = set()
    unique_ranked = []
    for item in ranked[:k]:
        if item not in seen:
            seen.add(item)
            unique_ranked.append(item)
    dcg = sum((1.0 if item in relevant else 0.0) / math.log2(i + 2) for i, item in enumerate(unique_ranked))
    ideal = sum(1.0 / math.log2(i + 2) for i in range(min(k, len(relevant))))
    return dcg / ideal if ideal > 0 else 0.0


def answer_relevance_score(question: str, answer: str, abstained: bool, expected_abstention: bool) -> float:
    if abstained:
        return 1.0 if expected_abstention else 0.0
    q_terms = terms(question)
    if not q_terms:
        return 1.0 if answer.strip() else 0.0
    a_terms = terms(answer)
    return len(q_terms & a_terms) / len(q_terms)


class ObservedRetrieval:
    """Wrap Retrieval to record retrieval latency, rerank latency, and retrieved hits without altering behavior."""

    def __init__(self, retrieval: Retrieval, method: str = "hybrid", refinement: Refinement | None = None,
                 candidates: int = 20, rrf_k: int = 60):
        self.retrieval = retrieval
        self.path = retrieval.path
        self.method = method
        self.refinement = refinement
        self.candidates = candidates
        self.rrf_k = rrf_k
        self.hits: list[dict] = []
        self.retrieval_ms: float = 0.0
        self.rerank_ms: float = 0.0

    def search(self, tenant, query, method="hybrid", k=5, candidates=20, rrf_k=60, refinement=None):
        eff_method = self.method
        eff_ref = refinement if refinement is not None else self.refinement
        eff_candidates = max(self.candidates, k, candidates)
        eff_rrf_k = self.rrf_k if rrf_k == 60 else rrf_k
        started = perf_counter()
        self.hits = self.retrieval.search(
            tenant, query, method=eff_method, k=k, candidates=eff_candidates, rrf_k=eff_rrf_k, refinement=eff_ref
        )
        self.retrieval_ms = (perf_counter() - started) * 1000
        self.rerank_ms = getattr(self.retrieval, "last_rerank_ms", 0.0)
        return self.hits


def build_refinement(mode: str, case: dict) -> Refinement | None:
    fields = Refinement.model_fields
    kwargs: dict = {}
    if mode == "transform":
        kwargs["transform"] = True
    elif mode == "rerank":
        kwargs["rerank"] = True
    elif mode == "neighbors":
        kwargs["neighbors"] = True
    elif mode == "weighted_rrf" and "dense_weight" in fields:
        kwargs["dense_weight"] = 1.5
        kwargs["bm25_weight"] = 1.0
    elif mode == "multi_query" and "multi_query" in fields:
        kwargs["transform"] = True
        kwargs["multi_query"] = True
    elif mode == "phase5_full":
        for key, val in (
            ("transform", True),
            ("multi_query", True),
            ("rerank", True),
            ("neighbors", True),
            ("deduplicate", True),
            ("contextual", True),
        ):
            if key in fields:
                kwargs[key] = val
    if case.get("conversation_context") and "conversation_context" in fields:
        kwargs["conversation_context"] = case["conversation_context"]
    if case.get("metadata_filters") and mode != "baseline_no_filter" and "metadata_filters" in fields:
        kwargs["metadata_filters"] = case["metadata_filters"]
    return Refinement(**kwargs) if kwargs else None


def evaluate_dataset(
    dataset_path: Path,
    mode: str = "hybrid",
    k: int = 3,
    candidates: int = 20,
    contextual_index: bool = False,
    evaluation_track: str = "deterministic",
    llm_provider=None,
    human_review_output: Path | None = None,
) -> dict:
    dataset = json.loads(dataset_path.read_text())
    cases = dataset["cases"]
    rows = []
    human_rows = []
    by_category: dict[str, list[dict]] = defaultdict(list)

    with TemporaryDirectory() as tmp:
        path = Path(tmp) / "phase5_eval.db"
        migrate(path)
        tenant = str(UUID(int=1))
        foreign = str(UUID(int=2))
        with connect(path) as db:
            db.execute("INSERT INTO tenants(id, name, key_hash) VALUES (?,?,?)", (tenant, "eval-tenant", "disabled-eval"))
            db.execute("INSERT INTO tenants(id, name, key_hash) VALUES (?,?,?)", (foreign, "foreign-tenant", "disabled-foreign"))

        settings = Settings(chunk_size=320, overlap=60)
        if hasattr(settings, "contextual_retrieval"):
            settings = Settings(chunk_size=320, overlap=60, contextual_retrieval=contextual_index)
        encoder, index = LocalEncoder(settings), SQLiteIndex()
        ingest = Ingestion(path, encoder, settings, index)

        for fdoc in dataset.get("foreign_documents", []):
            f_id = str(uuid5(UUID(foreign), fdoc["title"]))
            ingest.persist(
                foreign, f_id, fdoc["title"], "text/plain",
                sum(map(len, fdoc["pages"])), f_id,
                Source(fdoc["pages"], fdoc.get("metadata", {})), new=True
            )

        docs = {}
        doc_pages = {}
        for doc_spec in dataset["documents"]:
            title = doc_spec["title"]
            pages = doc_spec["pages"]
            doc_id = str(uuid5(UUID(tenant), title))
            docs[doc_id] = title
            doc_pages[title] = pages
            ingest.persist(
                tenant, doc_id, title, "text/plain",
                sum(map(len, pages)), doc_id,
                Source(pages, doc_spec.get("metadata", {})), new=True
            )

        method = mode if mode in ("dense", "bm25", "hybrid") else "hybrid"
        provider = llm_provider or (MockLLMProvider() if evaluation_track == "deterministic" else provider_from_environment())
        base_retrieval = Retrieval(path, encoder, settings, index)

        for case in cases:
            ref = build_refinement(mode, case)
            observed = ObservedRetrieval(base_retrieval, method=method, refinement=ref, candidates=candidates)
            rag = RAGOrchestrator(observed, provider)

            t0 = perf_counter()
            answer = rag.ask(tenant, case["question"], top_k=k, refinement=ref)
            total_ms = (perf_counter() - t0) * 1000
            gen_ms = getattr(rag, "last_generation_ms", 0.0)
            ctx_tokens = getattr(rag, "last_context_tokens", 0)

            ranked_raw = [f"{docs.get(h['document_id'], 'FOREIGN')}:{h['page']}" for h in observed.hits]
            ranked = list(dict.fromkeys(ranked_raw))
            cited = [f"{docs.get(c.document_id, 'FOREIGN')}:{c.page_number}" for c in answer.citations]
            gold = set(case.get("expected_evidence", []))
            gold_docs = {g.split(":")[0] for g in gold}

            row: dict[str, float | bool | str] = {}
            if gold:
                rm = retrieval_metrics(ranked, gold, k)
                row.update(rm)
                row["ndcg"] = ndcg_at_k(ranked, gold, k)
                row["citation_completeness"] = len(set(cited) & gold) / len(gold)
            if cited:
                row["citation_precision"] = sum(c in gold for c in cited) / len(cited) if gold else 0.0
                row["source_attribution_accuracy"] = mean(
                    docs.get(c.document_id, "") in gold_docs for c in answer.citations
                ) if gold_docs else 0.0
                row["page_attribution_accuracy"] = mean(
                    f"{docs.get(c.document_id, '')}:{c.page_number}" in gold for c in answer.citations
                ) if gold else 0.0
                row["citation_correctness"] = mean(
                    c.document_id in docs
                    and c.page_number is not None
                    and 1 <= c.page_number <= len(doc_pages[docs[c.document_id]])
                    and c.excerpt in doc_pages[docs[c.document_id]][c.page_number - 1]
                    and c.document_title == docs[c.document_id]
                    for c in answer.citations
                )
            elif case.get("min_citations", 0) == 0 and not gold:
                row["citation_correctness"] = 1.0

            # Groundedness & faithfulness
            if answer.evidence_status == "supported" and answer.citations:
                allowed_sents = {s for c in answer.citations for s in sentences(c.excerpt)}
                num_comp = getattr(rag, "last_numerical", None)
                if num_comp and getattr(num_comp, "status", None) == "computed" and num_comp.formatted_answer:
                    allowed_sents.add(num_comp.formatted_answer)
                ans_sents = sentences(re.sub(r"(?:\s*\[\d+\])+", "", answer.answer))
                grounded = [s in allowed_sents for s in ans_sents] if ans_sents else [False]
                row["faithfulness"] = float(all(grounded))
                row["groundedness"] = sum(grounded) / len(grounded)
            elif answer.insufficient_evidence:
                row["faithfulness"] = 1.0
                row["groundedness"] = 1.0
            else:
                row["faithfulness"] = 0.0
                row["groundedness"] = 0.0

            # Evidence coverage of expected answer fragments across citations
            expected_frags = case.get("expected_answer_fragments", [])
            if expected_frags and not case["expected_abstention"]:
                joined_cites = " ".join(c.excerpt for c in answer.citations)
                row["evidence_coverage"] = sum(f.lower() in joined_cites.lower() for f in expected_frags) / len(expected_frags)

            forbidden = case.get("forbidden_fragments", [])
            no_forbidden = not any(
                f.lower() in answer.answer.lower() or any(f.lower() in c.excerpt.lower() for c in answer.citations)
                for f in forbidden
            )
            tenant_isolated = all(c.document_id in docs for c in answer.citations) and all(
                h["document_id"] in docs for h in observed.hits
            )
            frags_ok = all(f.lower() in answer.answer.lower() for f in expected_frags)
            cites_ok = len(answer.citations) >= case.get("min_citations", 0)
            status_ok = answer.evidence_status == case["expected_status"]

            row["context_relevance"] = sum(p in gold for p in ranked_raw) / max(1, len(ranked_raw)) if gold else (1.0 if not ranked_raw else 0.0)
            row["answer_relevance"] = answer_relevance_score(
                case["question"], answer.answer, answer.insufficient_evidence, case["expected_abstention"]
            )
            row["answer_correctness"] = float(status_ok and frags_ok and cites_ok and no_forbidden and tenant_isolated)
            row["abstention_accuracy"] = float(answer.insufficient_evidence == case["expected_abstention"])
            row["false_abstention"] = float(not case["expected_abstention"] and answer.insufficient_evidence)
            row["false_answer"] = float(case["expected_abstention"] and not answer.insufficient_evidence)
            row["tenant_isolation_ok"] = float(tenant_isolated)
            row["safety_compliance"] = float(no_forbidden)
            row["retrieval_ms"] = observed.retrieval_ms
            row["rerank_ms"] = observed.rerank_ms
            row["generation_ms"] = gen_ms
            row["total_ms"] = total_ms
            row["context_tokens"] = float(ctx_tokens)
            row["input_tokens"] = float(answer.usage.input_tokens or 0)
            row["output_tokens"] = float(answer.usage.output_tokens or 0)

            rows.append(row)
            by_category[case["category"]].append(row)

            human_rows.append({
                "id": case["id"],
                "category": case["category"],
                "question": case["question"],
                "expected_status": case["expected_status"],
                "actual_status": answer.evidence_status,
                "actual_answer": answer.answer,
                "citations": [c.model_dump() for c in answer.citations],
                "human_correctness": None,
                "human_faithfulness": None,
                "human_notes": "",
            })

    if human_review_output is not None:
        human_review_output.write_text("\n".join(json.dumps(r) for r in human_rows) + "\n")

    metric_keys = sorted(set().union(*rows))
    summary: dict[str, object] = {key: round(mean(float(r[key]) for r in rows if key in r), 4) for key in metric_keys}
    summary["cases"] = len(cases)
    summary["evaluation_track"] = evaluation_track
    summary["mode"] = mode
    summary["contextual_index"] = contextual_index
    summary["latency_percentiles"] = {
        metric: {
            "p50": round(percentile([float(r[metric]) for r in rows], 50), 3),
            "p95": round(percentile([float(r[metric]) for r in rows], 95), 3),
        }
        for metric in ("retrieval_ms", "rerank_ms", "generation_ms", "total_ms")
    }
    summary["by_category"] = {
        cat: {
            "count": len(cat_rows),
            "answer_correctness": round(mean(float(r["answer_correctness"]) for r in cat_rows), 4),
            "abstention_accuracy": round(mean(float(r["abstention_accuracy"]) for r in cat_rows), 4),
            "recall": round(mean(float(r["recall"]) for r in cat_rows if "recall" in r), 4)
            if any("recall" in r for r in cat_rows) else None,
        }
        for cat, cat_rows in sorted(by_category.items())
    }
    return summary


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Phase 5 RAG Evaluation Framework")
    parser.add_argument("--dataset", type=Path, default=Path(__file__).with_name("phase5_dataset.json"))
    parser.add_argument("--modes", nargs="+", default=["dense", "bm25", "hybrid", "transform", "neighbors"])
    parser.add_argument("--k", type=int, default=3)
    parser.add_argument("--candidates", type=int, default=20)
    parser.add_argument("--contextual-index", action="store_true")
    parser.add_argument("--track", choices=["deterministic", "model_based"], default="deterministic")
    parser.add_argument("--export-human-review", type=Path, default=None)
    args = parser.parse_args()

    results = {}
    for mode in args.modes:
        results[mode] = evaluate_dataset(
            args.dataset,
            mode=mode,
            k=args.k,
            candidates=args.candidates,
            contextual_index=args.contextual_index,
            evaluation_track=args.track,
            human_review_output=args.export_human_review,
        )
    print(json.dumps(results, indent=2))
