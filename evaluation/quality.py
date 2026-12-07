"""Offline retrieval and RAG evaluation with page-level judgments."""
import argparse
import json
import math
from pathlib import Path
from statistics import mean
from time import perf_counter
from uuid import UUID, uuid5

from app.answering import MockLLMProvider, RAGOrchestrator, sentences
from app.db import connect, create_tenant
from app.embeddings import OllamaEncoder
from app.extraction import Source
from app.ingestion import Ingestion
from app.refinement import Refinement
from app.retrieval import PgVectorIndex, Retrieval
from app.settings import Settings
from evaluation._pg_eval import pg_eval_env
from evaluation.run import metrics


class ObservedSearch:
    def __init__(self, search, method, options):
        self.searcher, self.method, self.options, self.path = search, method, options, search.path

    def search(self, tenant, query, **kwargs):
        start = perf_counter()
        kwargs["method"] = self.method
        if self.options:
            kwargs["refinement"] = self.options
        self.hits = self.searcher.search(tenant,query,**kwargs)
        self.ms = (perf_counter()-start)*1000
        return self.hits


def evaluate(mode):
    corpus = json.loads(Path(__file__).with_name("quality.json").read_text())
    rows = []
    with pg_eval_env() as env:
        create_tenant(env.migrator_url, "eval_tenant")
        create_tenant(env.migrator_url, "eval_foreign")
        with connect(env.migrator_url) as db:
            tenant = str(db.execute("SELECT id FROM tenants WHERE name=?", ("eval_tenant",)).fetchone()[0])
            foreign = str(db.execute("SELECT id FROM tenants WHERE name=?", ("eval_foreign",)).fetchone()[0])
        settings = Settings(ollama_url=env.ollama_url)
        encoder, index = OllamaEncoder(settings), PgVectorIndex(settings.dimension)
        ingest = Ingestion(env.runtime_url, encoder, settings, index)
        ingest.upload(foreign, "private.txt", "text/plain", b"Partner confidential password is synthetic.")
        docs = {}
        for title, pages in corpus["documents"].items():
            doc = str(uuid5(UUID(tenant), title))
            docs[doc] = title
            ingest.persist(tenant, doc, title, "text/plain", sum(map(len, pages)), doc, Source(pages), new=True)
        method = mode if mode in ("bm25", "dense") else "hybrid"
        options = Refinement.model_validate({mode: True}) if mode in ("transform", "rerank", "neighbors") else None
        observed = ObservedSearch(Retrieval(env.runtime_url, encoder, settings, index), method, options)
        rag = RAGOrchestrator(observed,MockLLMProvider())
        for q, gold, status, fragments in corpus["queries"]:
            start = perf_counter()
            answer = rag.ask(tenant, q, 3)
            total = (perf_counter() - start) * 1000
            ranked = [f"{docs[h['document_id']]}:{h['page']}" for h in observed.hits]
            cited = [f"{docs[c.document_id]}:{c.page_number}" for c in answer.citations]
            row = metrics(ranked, set(gold), 3) if gold else {}
            if gold:
                dcg = sum((p in gold) / math.log2(i + 2) for i, p in enumerate(ranked))
                row["ndcg"] = dcg / sum(1 / math.log2(i + 2) for i in range(min(3, len(gold))))
                row["citation_completeness"] = len(set(cited) & set(gold)) / len(gold)
            if cited:
                row["citation_precision"] = sum(p in gold for p in cited) / len(cited)
                row["source_accuracy"] = mean(docs[c.document_id] in {p.split(":")[0] for p in gold} for c in answer.citations)
                row["citation_correctness"] = mean(
                    c.page_number is not None
                    and 1 <= c.page_number <= len(corpus["documents"][docs[c.document_id]])
                    and c.excerpt in corpus["documents"][docs[c.document_id]][c.page_number - 1]
                    and c.document_title == docs[c.document_id]
                    for c in answer.citations
                )
            if answer.evidence_status == "supported":
                import re as _re
                ans_sents = sentences(_re.sub(r"(?:\s*\[\d+\])+", "", answer.answer))
                cite_sents = [s for c in answer.citations for s in sentences(c.excerpt)]
                row["faithfulness"] = all(s in cite_sents for s in ans_sents)
            row.update(context_relevance=sum(p in gold for p in ranked)/max(1,len(ranked)),
                       correct=answer.evidence_status==status and all(f in answer.answer for f in fragments),
                       abstention=answer.insufficient_evidence==(status!="supported"),
                       retrieval_ms=observed.ms,total_ms=total)
            if mode=="rerank" and ranked and not any("reranker" in h["provenance"] for h in observed.hits):
                raise RuntimeError("Cross-encoder did not run; refusing to benchmark fallback")
            rows.append(row)
    return {k:round(mean(r[k] for r in rows if k in r),4) for k in sorted(set().union(*rows))}


if __name__=="__main__":
    parser=argparse.ArgumentParser()
    parser.add_argument("modes",nargs="*",default=["dense","bm25","hybrid","transform","neighbors"])
    for mode in parser.parse_args().modes:
        print(mode,json.dumps(evaluate(mode)),flush=True)
