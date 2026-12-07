import math

import pytest

from app.embeddings import OllamaEncoder, create_embedding_provider, embed_batches, verify_embedding_dimension
from app.extraction import PipelineError
from app.ingestion import Ingestion
from app.retrieval import PgVectorIndex, Retrieval, rank
from app.settings import Settings


def test_rank_fusion():
    lists = {"dense": [("a", 1), ("b", 0.1)], "bm25": [("b", 400)]}
    b, a = rank(lists, "hybrid", 2, 60)
    assert b["chunk_id"] == "b" and a["chunk_id"] == "a"
    assert b["score"] == pytest.approx(1 / 61 + 1 / 62)
    assert b["provenance"]["bm25"]["raw_score"] == 400


def test_ollama_provider_dimension_and_normalization():
    s = Settings()
    provider = create_embedding_provider(s)
    assert isinstance(provider, OllamaEncoder)
    assert provider.identity == "ollama:nomic-embed-text:768"
    vectors = embed_batches(provider, s, ["salary", "remuneration"])
    assert len(vectors) == 2
    assert len(vectors[0]) == 768
    assert vectors[0] == vectors[1]
    assert math.hypot(*vectors[0]) == pytest.approx(1.0)
    assert verify_embedding_dimension(provider, s) == 768


@pytest.mark.parametrize("output", [[], [[0] * 8], [[1]], [[float("nan")] * 8]])
def test_malformed_vectors(output):
    class Mock:
        identity = "mock"

        def embed(self, texts):
            return output

    with pytest.raises(PipelineError):
        embed_batches(Mock(), Settings(dimension=8), ["term"])


def test_ollama_batch_retry_and_timeout(monkeypatch):
    import httpx

    settings = Settings(dimension=8, retries=1, batch_size=1, timeout=3)
    attempts = []

    def post(url, json, timeout):
        attempts.append((json["input"], timeout))
        if len(attempts) == 1:
            raise httpx.ReadTimeout("timeout")
        return httpx.Response(200, json={"embeddings": [[2.0] * 8]}, request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx, "post", post)
    result = embed_batches(OllamaEncoder(settings), settings, ["one", "two"])
    assert len(result) == 2 and attempts == [(["one"], 3), (["one"], 3), (["two"], 3)]


def test_ollama_encoder_no_fallback_and_actionable_errors(monkeypatch):
    import httpx

    settings = Settings(provider="ollama", model="nomic-embed-text", dimension=768, retries=1)
    enc = create_embedding_provider(settings)
    assert isinstance(enc, OllamaEncoder)
    assert enc.identity == "ollama:nomic-embed-text:768"
    assert enc.embed([]) == []

    calls = 0

    def post_404(url, json, timeout):
        nonlocal calls
        calls += 1
        req = httpx.Request("POST", url)
        return httpx.Response(404, json={"error": "model 'nomic-embed-text' not found"}, request=req)

    monkeypatch.setattr(httpx, "post", post_404)
    with pytest.raises(PipelineError) as exc_404:
        embed_batches(enc, settings, ["hello"])
    assert exc_404.value.status == 503
    assert "ollama pull nomic-embed-text" in str(exc_404.value)
    assert calls == 1

    def post_mismatch(url, json, timeout):
        req = httpx.Request("POST", url)
        return httpx.Response(200, json={"embeddings": [[1.0] * 384]}, request=req)

    monkeypatch.setattr(httpx, "post", post_mismatch)
    with pytest.raises(PipelineError) as exc_dim:
        verify_embedding_dimension(enc, settings)
    assert "expected 768, got 384" in str(exc_dim.value)

    def post_down(url, json, timeout):
        raise httpx.ConnectError("connection refused", request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx, "post", post_down)
    with pytest.raises(PipelineError) as exc_down:
        embed_batches(enc, settings, ["hello"])
    assert exc_down.value.status == 503
    assert "Ollama embedding service unavailable" in str(exc_down.value)


def test_reembed_migration_atomic_resumable_and_model_isolated(pg_db, monkeypatch):
    import httpx
    from app.db import connect, create_tenant

    create_tenant(pg_db.migrator_url, "Acme")
    create_tenant(pg_db.migrator_url, "Northstar")
    with connect(pg_db.migrator_url) as db:
        t1 = str(db.execute("SELECT id FROM tenants WHERE name='Acme'").fetchone()[0])
        t2 = str(db.execute("SELECT id FROM tenants WHERE name='Northstar'").fetchone()[0])

    # Phase A: Seed under model v1 (768-d)
    v1_settings = Settings(provider="ollama", model="nomic-embed-text-v1", dimension=768, contextual_retrieval=True)
    v1_ing = Ingestion(pg_db.url, OllamaEncoder(v1_settings), v1_settings, PgVectorIndex(dimension=768))
    doc1 = v1_ing.upload(t1, "hr-policy.txt", "text/plain", b"Employee EMP_102 receives 20 days annual leave.")["document_id"]
    doc2 = v1_ing.upload(t1, "expenses.txt", "text/plain", b"Travel receipts under $250 are approved automatically.")["document_id"]
    doc3 = v1_ing.upload(t2, "ids.txt", "text/plain", b"Reference code NA-0001 governs Northstar audit trails.")["document_id"]

    with connect(pg_db.migrator_url) as db:
        before_rows = db.execute(
            "SELECT tenant_id, document_id, id, page, start_offset, end_offset, content FROM passages ORDER BY tenant_id, document_id, position"
        ).fetchall()
        before_snapshot = [tuple(r) for r in before_rows]

    def deterministic_vec(text: str, dim: int = 768) -> list[float]:
        vec = [0.0] * dim
        for idx, ch in enumerate(text.encode("utf-8")):
            vec[idx % dim] += (ch % 13) + 1.0
        return vec

    fail_on_second = {"calls": 0}

    def flaky_post(url, json, timeout):
        fail_on_second["calls"] += 1
        if fail_on_second["calls"] == 2:
            raise httpx.ConnectError("simulated crash on doc2", request=httpx.Request("POST", url))
        return httpx.Response(
            200,
            json={"embeddings": [deterministic_vec(t) for t in json["input"]]},
            request=httpx.Request("POST", url),
        )

    monkeypatch.setattr(httpx, "post", flaky_post)
    v2_settings = Settings(provider="ollama", model="nomic-embed-text", dimension=768, retries=0, contextual_retrieval=True)
    v2_enc = OllamaEncoder(v2_settings)
    v2_ing = Ingestion(pg_db.url, v2_enc, v2_settings, PgVectorIndex(dimension=768))

    assert v2_ing.reembed_document(t1, doc1)["status"] == "reembedded"
    with pytest.raises(PipelineError) as interrupted_exc:
        v2_ing.reembed_document(t1, doc2)
    assert interrupted_exc.value.code == "EMBEDDING_FAILED"

    # Model identity isolation filters out unmigrated v1 doc2 cleanly on dense search
    ret = Retrieval(pg_db.url, v2_enc, v2_settings, PgVectorIndex(dimension=768))
    mixed_dense_hits = ret.search(t1, "EMP_102 annual leave", method="dense", k=5)
    assert [h["document_id"] for h in mixed_dense_hits] == [doc1]

    # Recover and resume remaining docs idempotently
    monkeypatch.setattr(
        httpx,
        "post",
        lambda url, json, timeout: httpx.Response(
            200,
            json={"embeddings": [deterministic_vec(t) for t in json["input"]]},
            request=httpx.Request("POST", url),
        ),
    )
    assert v2_ing.reembed_document(t1, doc1)["status"] == "skipped"
    assert v2_ing.reembed_document(t1, doc2)["status"] == "reembedded"
    assert v2_ing.reembed_document(t2, doc3)["status"] == "reembedded"

    with connect(pg_db.migrator_url) as db:
        after_rows = db.execute(
            "SELECT tenant_id, document_id, id, page, start_offset, end_offset, content FROM passages ORDER BY tenant_id, document_id, position"
        ).fetchall()
        assert [tuple(r) for r in after_rows] == before_snapshot
        models = db.execute("SELECT model, count(*) FROM ingestion GROUP BY model").fetchall()
        assert [(r["model"], r[1]) for r in models] == [("ollama:nomic-embed-text:768", 3)]

    assert any(h["document_id"] == doc1 for h in ret.search(t1, "EMP_102", method="hybrid", k=3))
    assert any(h["document_id"] == doc3 for h in ret.search(t2, "NA-0001", method="hybrid", k=3))
    assert ret.search(t1, "NA-0001", method="bm25", k=3) == []
    assert all(h["document_id"] != doc3 for h in ret.search(t1, "NA-0001", method="hybrid", k=3))
