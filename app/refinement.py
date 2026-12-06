"""Optional query transformations, retrieval refinements, and modular CPU reranking."""
from __future__ import annotations

from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.query_transform import ACRONYMS, SYNONYMS, QueryTransformer
from app.reranking import rerank_hits


class Refinement(BaseModel):
    model_config = ConfigDict(extra="forbid")
    transform: bool = False
    rerank: bool = False
    neighbors: bool = False
    document_id: UUID | None = None
    page: int | None = Field(default=None, ge=1)
    dense_weight: float = Field(default=1.0, ge=0.0, le=10.0)
    bm25_weight: float = Field(default=1.0, ge=0.0, le=10.0)
    contextual: bool = False
    deduplicate: bool = False
    neighbor_window: int = Field(default=1, ge=1, le=3)
    multi_query: bool = False
    conversation_context: list[str] | None = Field(default=None, max_length=20)
    metadata_filters: dict[str, str] | None = None
    confidence_threshold: float | None = Field(default=None, ge=0.0, le=1.0)
    rerank_model: str | None = None
    rerank_backend: str | None = None
    typo_tolerance: bool | None = None


EXPANSIONS = {**ACRONYMS, **{k: v.split()[0] for k, v in SYNONYMS.items() if k in ("computer", "telework")}}
_DEFAULT_TRANSFORMER = QueryTransformer()


def rewrite(query: str) -> str:
    result = _DEFAULT_TRANSFORMER.transform(query, enable_transform=True)
    return result.rewritten_query


def rerank(query: str, hits: list[dict], *, model: str | None = None, backend: str | None = None,
           timeout: float | None = None) -> list[dict]:
    return rerank_hits(query, hits, model=model, backend=backend, timeout=timeout).hits
