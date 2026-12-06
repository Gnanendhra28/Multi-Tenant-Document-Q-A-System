"""Run a repeatable end-to-end retrieval evaluation in a temporary database."""
import argparse
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from app.db import connect, create_tenant, migrate
from app.embeddings import LocalEncoder
from app.ingestion import Ingestion
from app.retrieval import Retrieval, SQLiteIndex
from app.settings import Settings


def metrics(ranked, relevant, k):
    """Ranked document IDs must be unique. Unfilled top-k positions receive no credit."""
    matches = [i for i, doc in enumerate(ranked[:k], 1) if doc in relevant]
    return {"recall": len(matches)/len(relevant), "precision": len(matches)/k,
            "mrr": 1/matches[0] if matches else 0, "hit_rate": float(bool(matches))}


def evaluate(path, dataset, k):
    migrate(path)
    create_tenant(path, "evaluation")
    with connect(path) as db:
        tenant = str(db.execute("SELECT id FROM tenants WHERE name=?", ("evaluation",)).fetchone()[0])
    settings = Settings()
    provider, index = LocalEncoder(settings), SQLiteIndex()
    ing = Ingestion(path, provider, settings, index)
    for name, text in dataset["documents"].items():
        ing.upload(tenant, name + ".txt", "text/plain", text.encode())
    search = Retrieval(path, provider, settings, index)
    report = {}
    for method in ("dense", "bm25", "hybrid"):
        scores = []
        for query, expected in dataset["queries"]:
            hits = search.search(tenant, query, method, k=k, candidates=max(20, k))
            ranked = list(dict.fromkeys(h["title"].removesuffix(".txt") for h in hits))
            scores.append(metrics(ranked, set(expected), k))
        report[method] = {name: sum(s[name] for s in scores)/len(scores) for name in scores[0]}
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--k", type=int, choices=range(1, 51), default=3)
    args = parser.parse_args()
    dataset = json.loads(Path(__file__).with_name("corpus.json").read_text())
    with TemporaryDirectory() as temp:
        print(json.dumps(evaluate(Path(temp)/"eval.db", dataset, args.k), indent=2))
