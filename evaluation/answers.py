"""Exercise ingestion, hybrid retrieval and answer validation on isolated synthetic cases."""
import json
from pathlib import Path
from uuid import UUID

from app.answering import ContextBuilder, MockLLMProvider, RAGOrchestrator
from app.db import connect
from app.embeddings import OllamaEncoder
from app.ingestion import Ingestion
from app.retrieval import PgVectorIndex, Retrieval
from app.settings import Settings
from evaluation._pg_eval import pg_eval_env


def run():
    cases = json.loads(Path(__file__).with_name("answers.json").read_text())
    correct = abstentions = valid = 0
    with pg_eval_env() as env:
        settings = Settings(ollama_url=env.ollama_url)
        encoder, index = OllamaEncoder(settings), PgVectorIndex(settings.dimension)
        ingestion = Ingestion(env.runtime_url, encoder, settings, index)
        rag = RAGOrchestrator(Retrieval(env.runtime_url, encoder, settings, index), MockLLMProvider(), ContextBuilder())
        for i, case in enumerate(cases):
            tenant = str(UUID(int=i+1))
            with connect(env.migrator_url) as db:
                db.execute("INSERT INTO tenants(id, name, key_hash) VALUES (?,?,?)", (tenant,tenant,tenant))
            sources = case["evidence"]
            if isinstance(sources,str):
                sources = [sources]
            docs = {}
            for j, source in enumerate(sources):
                doc = ingestion.upload(tenant, f"{j}.txt","text/plain",source.encode())
                docs[doc["document_id"]] = source
            response = rag.ask(tenant, case["question"])
            expected = case["expected"]
            fragments = expected if isinstance(expected,list) else [expected]
            status = case.get("status","insufficient_evidence" if case["should_abstain"] else "supported")
            citations_ok = len(response.citations) == case.get("citations",int(not case["should_abstain"])) and all(
                cite.document_id in docs and cite.excerpt in docs[cite.document_id] for cite in response.citations)
            valid += citations_ok
            correct += citations_ok and response.evidence_status == status and all(f in response.answer for f in fragments)
            abstentions += response.insufficient_evidence == case["should_abstain"]
    return {"cases":len(cases),"answer_correctness":correct/len(cases),
            "abstention_accuracy":abstentions/len(cases),"citation_case_accuracy":valid/len(cases)}


if __name__ == "__main__":
    print(json.dumps(run(),indent=2))
