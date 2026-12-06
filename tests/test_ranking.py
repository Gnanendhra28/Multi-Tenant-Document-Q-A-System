import math
import pytest

from app.embeddings import LocalEncoder, embed_batches
from app.extraction import PipelineError
from app.retrieval import rank
from app.settings import Settings


def test_rank_fusion():
    lists = {"dense": [("a", 1), ("b", 0.1)], "bm25": [("b", 400)]}
    b, a = rank(lists, "hybrid", 2, 60)
    assert b["chunk_id"] == "b" and a["chunk_id"] == "a"
    assert b["score"] == pytest.approx(1/61 + 1/62)
    assert b["provenance"]["bm25"]["raw_score"] == 400


def test_offline_encoder():
    s = Settings()
    vectors = embed_batches(LocalEncoder(s), s, ["salary", "remuneration"])
    assert vectors[0] == vectors[1]
    assert math.hypot(*vectors[0]) == pytest.approx(1)


@pytest.mark.parametrize("output", [[], [[0]*8], [[1]], [[float("nan")]*8]])
def test_malformed_vectors(output):
    class Mock:
        identity = "mock"

        def embed(self, texts):
            return output
    with pytest.raises(PipelineError):
        embed_batches(Mock(), Settings(dimension=8), ["term"])


def test_ollama_batch_retry_and_timeout(monkeypatch):
    import httpx
    from app.embeddings import OllamaEncoder
    settings = Settings(dimension=8, retries=1, batch_size=1, timeout=3)
    attempts = []
    def post(url, json, timeout):
        attempts.append((json["input"], timeout))
        if len(attempts) == 1:
            raise httpx.ReadTimeout("timeout")
        return httpx.Response(200, json={"embeddings": [[2.0]*8]}, request=httpx.Request("POST", url))
    monkeypatch.setattr(httpx, "post", post)
    result = embed_batches(OllamaEncoder(settings), settings, ["one", "two"])
    assert len(result) == 2 and attempts == [(["one"], 3), (["one"], 3), (["two"], 3)]
