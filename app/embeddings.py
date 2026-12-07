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


class OllamaEncoder:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.identity = f"ollama:{settings.model}:{settings.dimension}"

    def embed(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        s = self.settings
        endpoint = s.ollama_url.rstrip("/") + "/api/embed"
        last_error: str | None = None
        for attempt in range(s.retries + 1):
            try:
                response = httpx.post(
                    endpoint,
                    json={"model": s.model, "input": texts, "truncate": False},
                    timeout=s.timeout,
                )
                if response.status_code == 429 or response.status_code >= 500:
                    raise httpx.TransportError(f"HTTP {response.status_code}")
                response.raise_for_status()
                payload = response.json()
                embeddings = payload["embeddings"]
                if not isinstance(embeddings, list):
                    raise TypeError("embeddings must be a list")
                return embeddings
            except httpx.TransportError as exc:
                last_error = f"{type(exc).__name__}: {exc}"
                if attempt < s.retries:
                    time.sleep(0.1 * 2**attempt)
                    continue
                raise PipelineError(
                    503,
                    f"Ollama embedding service unavailable at {s.ollama_url} for model '{s.model}' ({last_error})",
                ) from exc
            except httpx.HTTPStatusError as exc:
                detail = f"HTTP {exc.response.status_code}"
                try:
                    err_body = exc.response.json().get("error")
                    if err_body:
                        detail = str(err_body)
                except Exception:
                    pass
                if exc.response.status_code == 404:
                    raise PipelineError(
                        503,
                        f"Ollama embedding model '{s.model}' is not installed at {s.ollama_url} ({detail}). "
                        f"Run 'ollama pull {s.model}' and retry.",
                    ) from exc
                raise PipelineError(
                    503,
                    f"Ollama embedding request rejected for model '{s.model}': {detail}",
                ) from exc
            except (KeyError, TypeError, ValueError) as exc:
                raise PipelineError(
                    503,
                    f"Invalid JSON response from Ollama embedding endpoint ({s.ollama_url}, model '{s.model}')",
                ) from exc
        raise PipelineError(503, f"Ollama embedding service unavailable at {s.ollama_url} for model '{s.model}'")


def create_embedding_provider(settings: Settings) -> EmbeddingProvider:
    if settings.provider == "ollama":
        return OllamaEncoder(settings)
    raise ValueError(f"Unsupported embedding provider: {settings.provider}; only 'ollama' is supported")


def verify_embedding_dimension(provider: EmbeddingProvider, settings: Settings) -> int:
    """Verify the active embedding provider returns normalized vectors matching settings.dimension."""
    vectors = embed_batches(provider, settings, ["embedding dimension verification"])
    if len(vectors) != 1 or len(vectors[0]) != settings.dimension:
        got = len(vectors[0]) if vectors else 0
        raise PipelineError(
            503,
            f"Embedding dimension mismatch for {provider.identity}: expected {settings.dimension}, got {got}",
        )
    return len(vectors[0])


def embed_batches(provider: EmbeddingProvider, settings: Settings, texts: Sequence[str]) -> list[list[float]]:
    output = []
    for start in range(0, len(texts), settings.batch_size):
        batch = list(texts[start:start + settings.batch_size])
        try:
            vectors = provider.embed(batch)
            if not isinstance(vectors, list) or len(vectors) != len(batch):
                raise ValueError("embedding count mismatch")
            for vector in vectors:
                if not isinstance(vector, Sequence) or isinstance(vector, (str, bytes)):
                    raise ValueError("invalid embedding vector")
                if len(vector) != settings.dimension:
                    raise PipelineError(
                        503,
                        f"Embedding dimension mismatch for {provider.identity}: "
                        f"expected {settings.dimension}, got {len(vector)}",
                    )
                if any(isinstance(v, bool) or not isinstance(v, (int, float)) for v in vector):
                    raise ValueError("non-numeric embedding value")
                norm = math.hypot(*vector)
                if not math.isfinite(norm) or norm == 0:
                    raise ValueError("non-finite or zero-norm embedding vector")
                output.append([float(v) / norm for v in vector])
        except PipelineError:
            raise
        except Exception:
            raise PipelineError(503, "Invalid embedding response") from None
    return output
