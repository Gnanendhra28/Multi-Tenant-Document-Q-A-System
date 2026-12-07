"""Calibrated retrieval confidence scoring, conflict detection, ambiguity checks, and abstention decisions."""
from __future__ import annotations

from dataclasses import dataclass, field
import math
import re
from typing import Literal

from app.embeddings import tokens
from app.query_transform import ACRONYMS, SYNONYMS, content_tokens

NUMERIC_UNITS = (
    "days", "day", "weeks", "week", "months", "month", "years", "year",
    "hours", "hour", "minutes", "minute", "seconds", "second",
    "dollars", "dollar", "usd", "percent", "%", "attempts", "factors", "gb",
)

UNIT_CANON = {
    "day": "days", "days": "days",
    "week": "weeks", "weeks": "weeks",
    "month": "months", "months": "months",
    "year": "years", "years": "years",
    "hour": "hours", "hours": "hours",
    "minute": "minutes", "minutes": "minutes",
    "second": "seconds", "seconds": "seconds",
    "dollar": "dollars", "dollars": "dollars", "usd": "dollars",
    "percent": "%", "%": "%",
    "attempts": "attempts", "factors": "factors", "gb": "gb",
}


def _sigmoid(x: float) -> float:
    if x >= 0:
        z = math.exp(-x)
        return 1.0 / (1.0 + z)
    z = math.exp(x)
    return z / (1.0 + z)


def _calibrate_bm25(raw: float) -> float:
    if raw <= 0:
        return 0.0
    return raw / (raw + 2.0)


def _calibrate_dense(raw: float) -> float:
    return max(0.0, min(1.0, raw))


def _calibrate_reranker(raw: float) -> float:
    if 0.0 <= raw <= 1.0:
        return raw
    return _sigmoid(raw)


_HEADER_PREFIX = re.compile(r"^\s*(?:page|section|slide)\s+\d+\s*[:.\-]\s*", re.I)
_STRUCTURAL_HEADER_NUM = re.compile(r"\b(?:page|section|slide)\s+\d+\b", re.I)
_BOILERPLATE_NUMERIC_LINE = re.compile(
    r"©|\b(?:chapter|module|edition|isbn)\b|\.com\d+|\bpython\b|^\s*#",
    re.I,
)


def _strip_structural_headers(sent: str) -> str:
    """Remove structural page/section/slide ordinal labels that never express metric conflicts."""
    cleaned = _HEADER_PREFIX.sub("", sent.strip())
    return _STRUCTURAL_HEADER_NUM.sub("", cleaned).strip()


def _extract_numeric_claims(text: str) -> list[tuple[tuple[str, ...], str, set[str]]]:
    """Extract (numbers, unit, subject_tokens) per sentence."""
    claims = []
    for sent in re.split(r"(?<=[.!?])\s+|\n+", text):
        sent = _strip_structural_headers(sent)
        if not sent or _BOILERPLATE_NUMERIC_LINE.search(sent):
            continue
        numbers = tuple(re.findall(r"\d+(?:\.\d+)?", sent))
        if not numbers:
            continue
        words = re.findall(r"[a-zA-Z%]+", sent.casefold())
        unit = ""
        for w in words:
            if w in UNIT_CANON:
                unit = UNIT_CANON[w]
                break
        subject = set(content_tokens(sent)) - set(UNIT_CANON.keys())
        claims.append((numbers, unit, subject))
    return claims


_TABULAR_ROW_PREFIX = re.compile(r"^\s*(?:Record|Table Row)\s+(\d+)\s*:\s*", re.I)


def _tabular_row_key(sent: str) -> str | None:
    """Identify distinct structured CSV/table records so different rows are not treated as conflicts."""
    m = _TABULAR_ROW_PREFIX.match(sent)
    if not m:
        return None
    body = sent[m.end() :]
    first_pair = body.split(";", 1)[0].strip()
    if "=" in first_pair:
        return first_pair.casefold()
    return f"row:{m.group(1)}"


def detect_conflict(selected: list[dict], question: str = "") -> bool:
    """Detect numeric disagreements both by exact template and cross-phrasing shared topic + unit."""
    templates: dict[str, tuple[list[str], str]] = {}
    parsed: list[tuple[str, tuple[str, ...], str, set[str], str | None]] = []
    q_tokens = set(content_tokens(question))
    entity_words = {
        w.casefold()
        for idx, w in enumerate(re.findall(r"[A-Za-z][A-Za-z0-9_-]*", question))
        if idx > 0 and w[0].isupper() and not w.isupper()
    }
    topic_q = (q_tokens - entity_words) or q_tokens

    for hit in selected:
        cid = str(hit.get("chunk_id", ""))
        content = hit.get("content", "")
        for sent in re.split(r"(?<=[.!?])\s+|\n+", content):
            sent = _strip_structural_headers(sent)
            if not sent or _BOILERPLATE_NUMERIC_LINE.search(sent):
                continue
            numbers = re.findall(r"\d+(?:\.\d+)?", sent)
            if not numbers:
                continue
            sent_tokens = set(content_tokens(sent))
            if topic_q and not (topic_q & sent_tokens):
                continue
            row_key = _tabular_row_key(sent)
            template = re.sub(r"\d+(?:\.\d+)?", "#", sent.casefold())
            if row_key is not None:
                template = f"{row_key}::{template}"
            if template in templates and templates[template][1] != cid and templates[template][0] != numbers:
                return True
            templates[template] = (numbers, cid)

        for claim_nums, unit, subject in _extract_numeric_claims(content):
            # Ignore generic tabular records with distinct row keys during cross-phrasing conflict checks.
            parsed.append((cid, claim_nums, unit, subject, None))
        # Mark tabular sentences with their distinct row key for cross-phrasing guard.
        for sent in re.split(r"\n+", content):
            rk = _tabular_row_key(sent.strip())
            if rk is not None:
                for idx in range(len(parsed) - 1, -1, -1):
                    if parsed[idx][0] == cid and parsed[idx][4] is None:
                        c_id, nums, u, subj, _ = parsed[idx]
                        parsed[idx] = (c_id, nums, u, subj, rk)

    # Cross-phrasing conflict: different chunks asserting different numbers for the same unit & overlapping subject.
    # Ignore proper-noun entity names (e.g., company/hub names) when measuring whether two chunks assert the same metric.
    for i in range(len(parsed)):
        cid_a, num_a, unit_a, subj_a, rk_a = parsed[i]
        for j in range(i + 1, len(parsed)):
            cid_b, num_b, unit_b, subj_b, rk_b = parsed[j]
            if cid_a == cid_b:
                continue
            if rk_a is not None and rk_b is not None and rk_a != rk_b:
                continue
            if num_a == num_b:
                continue
            if not unit_a or unit_a != unit_b:
                continue
            shared = (subj_a & subj_b) - entity_words
            q_relevant_pair = not topic_q or (bool(topic_q & (subj_a - entity_words)) and bool(topic_q & (subj_b - entity_words)))
            # Require shared topic terms aligned with the question when a question is supplied.
            if q_relevant_pair and (
                len(shared) >= 2
                or (topic_q and len(shared & topic_q) >= 1 and len(topic_q & subj_a) >= 1 and len(topic_q & subj_b) >= 1)
            ):
                # Avoid false conflict when sentences explicitly contrast disjoint budgets/expenditure roles.
                disjoint_roles = ({"budget", "expenditure"}, {"meal", "hotel", "accommodation"})
                if any((r & subj_a) and (r & subj_b) and (r & subj_a) != (r & subj_b) for r in disjoint_roles):
                    continue
                return True
    return False


def detect_ambiguity(question: str, selected: list[dict]) -> bool:
    """Detect underspecified queries matching disjoint domains/units across distinct documents."""
    q_tokens = content_tokens(question)
    if len(q_tokens) > 2 or len(selected) < 2:
        return False
    # Check if selected chunks span distinct domains/units while query has <= 2 content terms.
    units_seen: set[str] = set()
    distinct_subjects: list[set[str]] = []
    for hit in selected:
        for _, unit, subject in _extract_numeric_claims(hit.get("content", "")):
            if unit:
                units_seen.add(unit)
            distinct_subjects.append(subject - set(q_tokens))
    # Multiple distinct units (e.g., "75 dollars" vs "5 attempts") for a vague query ("What is the daily limit?")
    if len(units_seen) >= 2:
        return True
    # Multiple unrelated non-overlapping subjects (>=3 distinct chunks with disjoint topics or competing numbers) for a 1-word query ("How many days?")
    if len(q_tokens) == 1:
        q_set = set(q_tokens)
        chunk_terms: dict[str, set[str]] = {}
        numeric_vals: set[str] = set()
        for hit in selected:
            cid = str(hit.get("chunk_id"))
            content = hit.get("content", "")
            chunk_terms[cid] = set(content_tokens(content)) - q_set
            for num, unit, subj in _extract_numeric_claims(content):
                if (unit and unit in q_set) or (subj & q_set):
                    numeric_vals.update(num)
        if len(chunk_terms) >= 3:
            term_sets = list(chunk_terms.values())
            disjoint_pairs = sum(
                1
                for i in range(len(term_sets))
                for j in range(i + 1, len(term_sets))
                if len(term_sets[i] & term_sets[j]) < max(1, min(2, len(term_sets[i]), len(term_sets[j])))
            )
            total_pairs = len(term_sets) * (len(term_sets) - 1) // 2
            if len(numeric_vals) >= 2 and disjoint_pairs >= 1:
                return True
            if total_pairs > 0 and disjoint_pairs == total_pairs:
                return True
    return False


@dataclass
class ConfidenceAssessment:
    score: float
    band: Literal["high", "medium", "low"]
    signals: dict[str, float] = field(default_factory=dict)
    should_abstain: bool = False
    reason: str | None = None
    conflicting: bool = False
    ambiguous: bool = False


def assess_confidence(
    question: str,
    hits: list[dict],
    selected: list[dict],
    *,
    threshold: float = 0.0,
    rrf_k: int = 60,
    expanded_terms: set[str] | None = None,
) -> ConfidenceAssessment:
    if not hits or not selected:
        return ConfidenceAssessment(
            score=0.0,
            band="low",
            signals={"dense": 0.0, "bm25": 0.0, "rrf": 0.0, "reranker": 0.0, "coverage": 0.0},
            should_abstain=True,
            reason="no_relevant_evidence",
        )

    dense_scores: list[float] = []
    bm25_scores: list[float] = []
    rerank_scores: list[float] = []
    rrf_scores: list[float] = []

    for hit in hits:
        prov = hit.get("provenance", {})
        for name, entry in prov.items():
            raw = float(entry.get("raw_score", 0.0))
            if name.startswith("dense"):
                dense_scores.append(_calibrate_dense(raw))
            elif name.startswith("bm25"):
                bm25_scores.append(_calibrate_bm25(raw))
            elif name == "reranker":
                rerank_scores.append(_calibrate_reranker(raw))
        # Calibrate RRF score relative to single-list rank-1 ceiling 1/(rrf_k+1) or multi-list sum.
        non_rerank_contrib = sum(
            float(v.get("contribution", 0.0))
            for k, v in prov.items()
            if k not in ("reranker", "neighbor", "contextual")
        )
        list_count = max(1, sum(1 for k in prov if k.startswith("dense") or k.startswith("bm25")))
        max_possible = list_count / (rrf_k + 1)
        if max_possible > 0 and non_rerank_contrib > 0:
            rrf_scores.append(min(1.0, non_rerank_contrib / max_possible))

    q_tokens_raw = set(content_tokens(question))
    q_tokens: set[str] = set()
    for tok in q_tokens_raw:
        if "_" in tok or "-" in tok:
            q_tokens.update(p for p in re.split(r"[_-]+", tok) if len(p) > 1 or p.isdigit())
        else:
            q_tokens.add(tok)
    exp_tokens = set(q_tokens) | set(expanded_terms or ())
    for tok in list(q_tokens) + list(q_tokens_raw):
        for mapping in (ACRONYMS, SYNONYMS):
            if tok in mapping:
                exp_tokens.update(mapping[tok].split())

    sel_tokens = set()
    for s in selected:
        sel_tokens.update(tokens(s.get("content", "")))
    coverage = len(exp_tokens & sel_tokens) / max(1, len(q_tokens)) if q_tokens else 0.0
    coverage = min(1.0, coverage)

    dense_sig = max(dense_scores) if dense_scores else 0.0
    bm25_sig = max(bm25_scores) if bm25_scores else 0.0
    rrf_sig = max(rrf_scores) if rrf_scores else 0.0
    rerank_sig = max(rerank_scores) if rerank_scores else 0.0

    # Weighted convex combination over available calibrated signals.
    weighted_terms: list[tuple[float, float]] = [(0.35, coverage)]
    if dense_scores:
        weighted_terms.append((0.20, dense_sig))
    if bm25_scores:
        weighted_terms.append((0.20, bm25_sig))
    if rrf_scores:
        weighted_terms.append((0.10, rrf_sig))
    if rerank_scores:
        weighted_terms.append((0.25, rerank_sig))

    total_w = sum(w for w, _ in weighted_terms)
    score = round(sum(w * val for w, val in weighted_terms) / total_w, 4) if total_w > 0 else 0.0

    conflicting = detect_conflict(selected, question)
    ambiguous = False if conflicting else detect_ambiguity(question, selected)

    reason: str | None = None
    should_abstain = False
    if conflicting:
        should_abstain = True
        reason = "conflicting_evidence"
    elif ambiguous:
        should_abstain = True
        reason = "ambiguous_query"
    elif threshold > 0.0 and score < threshold:
        should_abstain = True
        reason = "below_confidence_threshold"

    band: Literal["high", "medium", "low"] = "high" if score >= 0.7 else ("medium" if score >= 0.45 else "low")
    return ConfidenceAssessment(
        score=score,
        band=band,
        signals={
            "dense": round(dense_sig, 4),
            "bm25": round(bm25_sig, 4),
            "rrf": round(rrf_sig, 4),
            "reranker": round(rerank_sig, 4),
            "coverage": round(coverage, 4),
        },
        should_abstain=should_abstain,
        reason=reason,
        conflicting=conflicting,
        ambiguous=ambiguous,
    )
