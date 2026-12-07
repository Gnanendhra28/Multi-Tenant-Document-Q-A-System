"""Run a repeatable end-to-end retrieval evaluation in an ephemeral PostgreSQL + pgvector database."""
import argparse
import json
from pathlib import Path

from app.db import connect, create_tenant
from app.embeddings import OllamaEncoder
from app.ingestion import Ingestion
from app.retrieval import PgVectorIndex, Retrieval
from app.settings import Settings
from evaluation._pg_eval import pg_eval_env


def metrics(ranked, relevant, k):
    """Ranked document IDs must be unique. Unfilled top-k positions receive no credit."""
    matches = [i for i, doc in enumerate(ranked[:k], 1) if doc in relevant]
    return {"recall": len(matches)/len(relevant), "precision": len(matches)/k,
            "mrr": 1/matches[0] if matches else 0, "hit_rate": float(bool(matches))}


def evaluate(dataset, k, *, migrator_url: str | None = None, runtime_url: str | None = None, ollama_url: str | None = None):
    if migrator_url and runtime_url and ollama_url:
        create_tenant(migrator_url, "evaluation")
        with connect(migrator_url) as db:
            tenant = str(db.execute("SELECT id FROM tenants WHERE name=?", ("evaluation",)).fetchone()[0])
        settings = Settings(ollama_url=ollama_url)
        provider, index = OllamaEncoder(settings), PgVectorIndex(settings.dimension)
        ing = Ingestion(runtime_url, provider, settings, index)
        for name, text in dataset["documents"].items():
            ing.upload(tenant, name + ".txt", "text/plain", text.encode())
        search = Retrieval(runtime_url, provider, settings, index)
        report = {}
        for method in ("dense", "bm25", "hybrid"):
            scores = []
            for query, expected in dataset["queries"]:
                hits = search.search(tenant, query, method, k=k, candidates=max(20, k))
                ranked = list(dict.fromkeys(h["title"].removesuffix(".txt") for h in hits))
                scores.append(metrics(ranked, set(expected), k))
            report[method] = {name: sum(s[name] for s in scores)/len(scores) for name in scores[0]}
        return report

    with pg_eval_env() as env:
        return evaluate(dataset, k, migrator_url=env.migrator_url, runtime_url=env.runtime_url, ollama_url=env.ollama_url)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--k", type=int, choices=range(1, 51), default=3)
    args = parser.parse_args()
    dataset = json.loads(Path(__file__).with_name("corpus.json").read_text())
    print(json.dumps(evaluate(dataset, args.k), indent=2))
