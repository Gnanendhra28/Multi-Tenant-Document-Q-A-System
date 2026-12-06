from collections import Counter
import hashlib
import math
import re
import time
from typing import Protocol, Sequence
import unicodedata

import httpx

from app.extraction import PipelineError
from app.settings import Settings

_COMPOUND_ID_RE = re.compile(r"[^\W_]+(?:[-_][^\W_]+)+")


def tokens(text: str) -> list[str]:
    normalized = unicodedata.normalize("NFC", text).casefold()
    base = re.findall(r"[^\W_]+", normalized)
    if not base:
        return []
    compounds = [m.group(0) for m in _COMPOUND_ID_RE.finditer(normalized) if len(m.group(0)) <= 48]
    return base + compounds if compounds else base


def has_searchable_tokens(text: str) -> bool:
    return bool(tokens(text))


class EmbeddingProvider(Protocol):
    identity: str
    def embed(self, texts: list[str]) -> list[list[float]]: ...


class LocalEncoder:
    """Small offline feature encoder with a fixed English vocabulary of related terms."""
    groups = ("salary wage wages pay compensation remuneration",
              "holiday holidays vacation pto leave",
              "receipt receipts expenses reimbursement reimburse",
              "hardware laptop computer device",
              "remote telework home hybrid",
              "doctor physician medical healthcare health",
              "course courses training learning tuition",
              "parental maternity paternity newborn")
    concepts = {term: group.split()[0] for group in groups for term in group.split()}

    def __init__(self, settings: Settings):
        self.dim = settings.dimension
        self.identity = f"local-concepts-v1:{self.dim}"

    def embed(self, texts: list[str]) -> list[list[float]]:
        vectors = []
        for text in texts:
            vector = [0.0] * self.dim
            for word, frequency in Counter(tokens(text)).items():
                concept = self.concepts.get(word, word)
                digest = hashlib.blake2b(concept.encode(), digest_size=8).digest()
                index = int.from_bytes(digest, "big") % self.dim
                vector[index] += (1 + math.log(frequency)) * (1 if digest[0] & 1 else -1)
            if not any(vector):
                vector[0] = 1
            vectors.append(vector)
        return vectors


class OllamaEncoder:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.identity = f"ollama:{settings.model}:{settings.dimension}"

    def embed(self, texts: list[str]) -> list[list[float]]:
        s = self.settings
        for attempt in range(s.retries + 1):
            try:
                response = httpx.post(s.ollama_url.rstrip("/") + "/api/embed",
                                      json={"model": s.model, "input": texts, "truncate": False},
                                      timeout=s.timeout)
                if response.status_code == 429 or response.status_code >= 500:
                    raise httpx.TransportError("Transient provider failure")
                response.raise_for_status()
                return response.json()["embeddings"]
            except httpx.TransportError:
                if attempt < s.retries:
                    time.sleep(0.1 * 2**attempt)
                    continue
            except (httpx.HTTPStatusError, KeyError, TypeError, ValueError):
                pass
        raise PipelineError(503, "Embedding service unavailable")


def embed_batches(provider: EmbeddingProvider, settings: Settings, texts: Sequence[str]) -> list[list[float]]:
    output = []
    for start in range(0, len(texts), settings.batch_size):
        batch = list(texts[start:start + settings.batch_size])
        try:
            vectors = provider.embed(batch)
            if len(vectors) != len(batch):
                raise ValueError
            for vector in vectors:
                if len(vector) != settings.dimension:
                    raise ValueError
                norm = math.hypot(*vector)
                if not math.isfinite(norm) or norm == 0:
                    raise ValueError
                output.append([v / norm for v in vector])
        except PipelineError:
            raise
        except Exception:
            raise PipelineError(503, "Invalid embedding response") from None
    return output
