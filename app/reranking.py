"""Modular CPU cross-encoder reranking with isolated HF subprocess and deterministic offline fallback."""
from __future__ import annotations

from dataclasses import dataclass
import json
import math
import os
import re
import subprocess
import sys
from time import perf_counter
from typing import Protocol

from app.embeddings import tokens
from app.events import event
from app.query_transform import ACRONYMS, INJECTION_GUARD, QUERY_STOP, SYNONYMS, content_tokens


def _split_atomic_tokens(text: str, *, drop_stop: bool = False) -> list[str]:
    """Tokenize into clean alphanumeric units so snake_case/hyphenated fields match natural language."""
    parts = [t for t in re.findall(r"[^\W_]+", text.casefold()) if len(t) > 1 or t.isdigit()]
    return [t for t in parts if t not in QUERY_STOP] if drop_stop else parts


def _sigmoid(x: float) -> float:
    if x >= 0:
        z = math.exp(-x)
        return 1.0 / (1.0 + z)
    z = math.exp(x)
    return z / (1.0 + z)


def _stem(word: str) -> str:
    if len(word) > 5 and word.endswith("ies"):
        return word[:-3] + "y"
    for suffix in ("ing", "ed", "es", "s", "ly"):
        if len(word) > len(suffix) + 3 and word.endswith(suffix):
            return word[: -len(suffix)]
    return word


@dataclass
class RerankResult:
    hits: list[dict]
    applied: bool
    backend: str
    model: str
    latency_ms: float


class Reranker(Protocol):
    backend: str
    model: str

    def score(self, query: str, hits: list[dict]) -> list[float]: ...


class HuggingFaceCrossEncoderReranker:
    """Runs BGE / MS-MARCO sequence-classification rerankers in a bounded CPU subprocess."""

    backend = "huggingface"

    def __init__(self, model: str, timeout: float = 15.0):
        self.model = model
        self.timeout = timeout

    def score(self, query: str, hits: list[dict]) -> list[float]:
        payload = json.dumps([[query, h["content"]] for h in hits])
        proc = subprocess.run(
            [sys.executable, "-m", "app.pair_score", self.model],
            input=payload,
            text=True,
            capture_output=True,
            timeout=self.timeout,
            check=True,
        )
        raw_scores = json.loads(proc.stdout)
        if not isinstance(raw_scores, list) or len(raw_scores) != len(hits):
            raise ValueError("Invalid reranker score count")
        scores = [float(s) for s in raw_scores]
        if not all(math.isfinite(s) for s in scores):
            raise ValueError("Non-finite reranker score")
        return scores


class LexicalCrossEncoderReranker:
    """Deterministic zero-dependency CPU pair-interaction scorer for offline evaluation and fallback."""

    backend = "lexical"

    def __init__(self, model: str = "lexical-cross-encoder-v1"):
        self.model = model

    def score(self, query: str, hits: list[dict]) -> list[float]:
        q_raw_tokens = content_tokens(query)
        q_tokens = _split_atomic_tokens(query, drop_stop=True) or q_raw_tokens
        q_stems = {_stem(t) for t in q_tokens} | {_stem(t) for t in q_raw_tokens}
        expanded_stems = set(q_stems)
        for tok in q_tokens + q_raw_tokens:
            for exp_dict in (ACRONYMS, SYNONYMS):
                if tok in exp_dict:
                    for exp in exp_dict[tok].split():
                        expanded_stems.add(_stem(exp.casefold()))

        q_bigrams = {tuple(q_tokens[i : i + 2]) for i in range(len(q_tokens) - 1)}
        scores: list[float] = []
        for hit in hits:
            text = hit.get("content", "")
            title = hit.get("title", "")
            meta = hit.get("metadata") or {}
            meta_text = " ".join(str(v) for v in meta.values()) if isinstance(meta, dict) else ""
            doc_tokens = _split_atomic_tokens(text)
            doc_compounds = tokens(text)
            doc_stems = [_stem(t) for t in doc_tokens]
            doc_stem_set = set(doc_stems) | {_stem(t) for t in doc_compounds}
            title_stems = {_stem(t) for t in tokens(f"{title} {meta_text}")}

            if not expanded_stems:
                scores.append(0.5)
                continue

            exact_cov = len(q_stems & doc_stem_set) / max(1, len(q_stems))
            exp_cov = len(expanded_stems & doc_stem_set) / max(1, len(expanded_stems))
            title_cov = len(expanded_stems & title_stems) / max(1, len(expanded_stems))

            doc_bigrams = {tuple(doc_tokens[i : i + 2]) for i in range(len(doc_tokens) - 1)}
            bigram_cov = len(q_bigrams & doc_bigrams) / len(q_bigrams) if q_bigrams else 0.0

            # Proximity bonus: minimum span covering matched query stems.
            positions = [idx for idx, st in enumerate(doc_stems) if st in expanded_stems]
            if len(positions) >= 2:
                span = positions[-1] - positions[0] + 1
                proximity = min(1.0, len(positions) / max(1, span))
            else:
                proximity = 0.0

            # Penalize chunks dominated by prompt-injection directives or table-of-contents leader dots.
            injection_penalty = 0.35 if INJECTION_GUARD.search(text) and exact_cov < 0.5 else 0.0
            toc_penalty = 1.8 if len(re.findall(r"(?:\.\s*){6,}", text)) >= 2 else 0.0
            norm_q = " ".join(re.findall(r"[a-z0-9]+", query.casefold()))
            norm_t = " ".join(doc_tokens)
            phrase_bonus = 1.2 if len(norm_q) >= 8 and norm_q in norm_t else 0.0
            short_cover_penalty = 0.6 if len(doc_tokens) < 20 and 0.0 < exact_cov < 0.5 else 0.0
            raw_logit = (3.0 * exact_cov) + (1.6 * exp_cov) + (1.2 * bigram_cov) + (0.8 * proximity) + (0.6 * title_cov) + phrase_bonus - (2.5 * injection_penalty) - toc_penalty - short_cover_penalty - 1.5
            scores.append(round(_sigmoid(raw_logit), 6))
        return scores


def select_reranker(model: str | None = None, backend: str | None = None, timeout: float | None = None) -> Reranker:
    eff_model = model or os.getenv("QA_RERANK_MODEL")
    eff_backend = (backend or os.getenv("QA_RERANK_BACKEND") or "auto").lower()
    eff_timeout = timeout or float(os.getenv("QA_RERANK_TIMEOUT", "15"))

    if eff_backend == "lexical" or eff_model == "lexical-cross-encoder-v1":
        return LexicalCrossEncoderReranker(eff_model or "lexical-cross-encoder-v1")
    if eff_backend == "hf" or (eff_backend == "auto" and eff_model):
        return HuggingFaceCrossEncoderReranker(eff_model or "BAAI/bge-reranker-base", timeout=eff_timeout)
    return LexicalCrossEncoderReranker()


def rerank_hits(
    query: str,
    hits: list[dict],
    *,
    model: str | None = None,
    backend: str | None = None,
    timeout: float | None = None,
) -> RerankResult:
    if not hits:
        return RerankResult(hits=[], applied=False, backend="none", model="none", latency_ms=0.0)
    reranker = select_reranker(model=model, backend=backend, timeout=timeout)
    started = perf_counter()
    applied = False
    out_hits = hits
    try:
        scores = reranker.score(query, hits)
        if len(scores) != len(hits) or not all(math.isfinite(s) for s in scores):
            raise ValueError("Invalid reranker output")
        ranked = [
            pair
            for _, pair in sorted(
                enumerate(zip(scores, hits)),
                key=lambda item: (-item[1][0], item[0]),
            )
        ]
        for rank_idx, (score, hit) in enumerate(ranked, 1):
            hit.setdefault("provenance", {})["reranker"] = {
                "rank": rank_idx,
                "raw_score": float(score),
                "contribution": float(score),
            }
        out_hits = [hit for _, hit in ranked]
        applied = True
    except (OSError, ValueError, TypeError, subprocess.SubprocessError):
        out_hits = hits
        applied = False
    finally:
        ms = round((perf_counter() - started) * 1000, 3)
        event("rerank", applied=applied, backend=reranker.backend, model=reranker.model, ms=ms)
    return RerankResult(hits=out_hits, applied=applied, backend=reranker.backend, model=reranker.model, latency_ms=ms)
