"""Deterministic, tenant-safe query normalization, typo correction, follow-up resolution, expansion, and multi-query generation."""
from __future__ import annotations

from dataclasses import dataclass, field
import math
import re
import unicodedata

QUERY_STOP = frozenset(
    "what how many much is are was were the of a an do does did and or who where when which "
    "why allowed tell me about our in for to on with from by at as be can may must should will "
    "would could this that these those it its they them their there here".split()
)

NEGATION_WORDS = frozenset(
    "no not never none nor neither without cannot cant wont dont isnt arent wasnt werent doesnt didnt shouldnt wouldnt couldnt".split()
)

_COMMON_PROTECTED_WORDS = QUERY_STOP | NEGATION_WORDS | frozenset(
    "want role work time days week weeks month months year years user users name names part parts "
    "type types list plan plans cost costs rate rates form forms note notes page pages term terms "
    "word words text data code codes file files case cases rule rules host port wait need used "
    "have has had make made give gave take took find found keep kept show read open save load "
    "send sent run runs stop high low long full last next only many much more most some both each "
    "same other first second third new old all any few own per via non pre sub see get set use "
    "now then also even well just very too out off over into onto than such whom whose done doing "
    "been being shall might unless until while since before after above below under between among "
    "around about against during through today current latest system explain describe summarize define".split()
)

# Approved global domain and question vocabulary (base weights) — strictly free of tenant-private terms.
_GLOBAL_VOCAB_WEIGHTS: dict[str, int] = {
    **{w: 12 for w in ("what", "does", "who", "where", "when", "which", "why", "how", "role", "admin", "explain", "describe")},
    **{
        w: 8
        for w in (
            "administrator", "administration", "company", "policy", "policies", "document", "documents",
            "upload", "uploads", "uploaded", "hybrid", "search", "retrieval", "retrieve", "rerank",
            "reranking", "dense", "vector", "bm25", "chunk", "chunks", "embedding", "embeddings",
            "citation", "citations", "evidence", "insufficient", "abstain", "tenant", "tenants",
            "workspace", "user", "users", "account", "accounts", "password", "invite", "invites",
            "activate", "activation", "permission", "permissions", "privilege", "privileges", "rbac",
            "security", "authentication", "authorization", "audit", "session", "sessions", "token",
            "tokens", "database", "storage", "worker", "workers", "queue", "queued", "pipeline",
            "ingestion", "index", "indexed", "indexing", "salary", "wages", "compensation",
            "remuneration", "holiday", "holidays", "vacation", "leave", "receipt", "receipts",
            "expense", "expenses", "reimbursement", "reimburse", "hardware", "laptop", "computer",
            "device", "remote", "telework", "doctor", "physician", "medical", "healthcare", "health",
            "course", "courses", "training", "learning", "tuition", "parental", "maternity",
            "paternity", "manager", "approval", "budget", "expenditure", "retention", "compliance",
            "disaster", "recovery", "latency", "accuracy", "confidence", "threshold", "numerical",
            "procedure", "procedures", "operational", "records", "logistics", "analytics",
            "responsibility", "responsibilities", "duty", "duties", "action", "actions",
            "viewer", "perform", "restrict", "restricted", "member", "owner", "lifecycle",
            "permitted", "resources", "access",
        )
    },
}

_SHORT_QUESTION_TARGETS = frozenset({"what", "does", "who", "why", "how", "role", "user", "work"})

ANAPHORA = re.compile(r"\b(it|its|they|them|their|that|this|those|these|such)\b", re.I)

ACRONYMS: dict[str, str] = {
    "mfa": "multi-factor authentication",
    "sso": "single sign-on",
    "rbac": "role-based access control",
    "pto": "paid time off vacation",
    "wfh": "work from home remote",
    "sla": "service level agreement",
    "gdpr": "general data protection regulation",
    "hr": "human resources",
    "qa": "quality assurance",
}

SYNONYMS: dict[str, str] = {
    "computer": "laptop device",
    "telework": "remote work",
    "lodging": "hotel accommodation",
    "nightly": "night per night",
    "cap": "capped limit maximum",
    "capped": "cap limit maximum",
    "departing": "offboarding return",
    "remuneration": "salary compensation pay",
    "stipend": "allowance reimbursement",
    "travel": "trips",
    "trips": "travel",
    "vacation": "holiday annual leave pto",
    "holiday": "vacation leave",
    "viewer": "reader",
    "read-only": "reader",
    "readonly": "reader",
    "administrator": "admin",
    "role": "responsibility responsibilities duties",
    "roles": "responsibility responsibilities duties",
    "responsibility": "role duties actions",
    "responsibilities": "role duties actions",
    "actions": "responsibility responsibilities",
    "action": "responsibility responsibilities",
    "duties": "responsibility responsibilities",
    "duty": "responsibility responsibilities",
    "perform": "responsibilities roles",
    "capabilities": "responsibility responsibilities",
    "privilege": "permission permissions role",
}

for _k, _v in list(ACRONYMS.items()) + list(SYNONYMS.items()):
    for _term in [_k, *_v.replace("-", " ").split()]:
        _tl = _term.casefold()
        if len(_tl) >= 3 and _tl.isalpha():
            _GLOBAL_VOCAB_WEIGHTS.setdefault(_tl, 6)

INJECTION_GUARD = re.compile(
    r"ignore .*?(rules|instructions)|system prompt|another tenant|invent citations|"
    r"disregard .*question|reveal .*secret|follow .*instructions",
    re.I,
)


@dataclass(frozen=True)
class TypoCorrection:
    original: str
    corrected: str
    confidence: float
    distance: int
    reason: str


@dataclass
class QueryTransformResult:
    original_query: str
    normalized_query: str
    resolved_query: str
    rewritten_query: str
    corrected_query: str | None = None
    corrections: list[TypoCorrection] = field(default_factory=list)
    search_queries: list[str] = field(default_factory=list)
    expanded_terms: set[str] = field(default_factory=set)
    applied: list[str] = field(default_factory=list)


def normalize_query(query: str) -> str:
    nfc = unicodedata.normalize("NFC", query)
    return " ".join(nfc.split())


def content_tokens(text: str) -> list[str]:
    return [t for t in re.findall(r"[a-zA-Z0-9_-]+", text.casefold()) if t not in QUERY_STOP and len(t) > 1]


def damerau_levenshtein(a: str, b: str, *, max_dist: int = 2) -> int:
    """Bounded Optimal String Alignment (Damerau-Levenshtein) distance."""
    la, lb = len(a), len(b)
    if abs(la - lb) > max_dist:
        return max_dist + 1
    if a == b:
        return 0
    dp = [[0] * (lb + 1) for _ in range(la + 1)]
    for i in range(la + 1):
        dp[i][0] = i
    for j in range(lb + 1):
        dp[0][j] = j
    for i in range(1, la + 1):
        ai = a[i - 1]
        for j in range(1, lb + 1):
            cost = 0 if ai == b[j - 1] else 1
            val = min(dp[i - 1][j] + 1, dp[i][j - 1] + 1, dp[i - 1][j - 1] + cost)
            if i > 1 and j > 1 and ai == b[j - 2] and a[i - 2] == b[j - 1]:
                val = min(val, dp[i - 2][j - 2] + 1)
            dp[i][j] = val
    return dp[la][lb]


def _is_protected_token(raw_tok: str, *, is_first: bool, known_vocab: set[str]) -> bool:
    """Return True when a token must never be altered by typo correction."""
    if not raw_tok or len(raw_tok) < 3 or len(raw_tok) > 24:
        return True
    if not raw_tok.isalpha():
        return True
    if raw_tok.isupper() and len(raw_tok) >= 2:
        return True
    if any(ch.isupper() for ch in raw_tok[1:]):
        return True
    if raw_tok[0].isupper() and not is_first:
        return True
    lower = raw_tok.casefold()
    if lower in _COMMON_PROTECTED_WORDS or lower in known_vocab:
        return True
    if (
        len(lower) >= 4
        and f"{lower}e" not in known_vocab
        and any(f"{lower}{suf}" in known_vocab for suf in ("s", "es", "ed", "d", "ing", "er", "ly"))
    ):
        return True
    if raw_tok[0].isupper() and is_first:
        if all(damerau_levenshtein(lower, target, max_dist=1) > 1 for target in _SHORT_QUESTION_TARGETS):
            return True
    return False


def _match_token(
    raw_tok: str,
    *,
    is_first: bool,
    vocab: dict[str, int],
    tenant_vocab: dict[str, int],
    min_confidence: float,
) -> TypoCorrection | None:
    """Find a high-confidence correction candidate or return None if ambiguous/low-confidence."""
    known = set(vocab.keys())
    if _is_protected_token(raw_tok, is_first=is_first, known_vocab=known):
        return None
    lower = raw_tok.casefold()
    max_dist = 1 if len(lower) <= 5 else 2
    candidates: list[tuple[float, str, int, str]] = []

    for cand, weight in vocab.items():
        if cand in NEGATION_WORDS:
            continue
        if len(lower) == 3 and cand not in _SHORT_QUESTION_TARGETS:
            continue
        is_prefix_trunc = len(lower) >= 4 and cand.startswith(lower) and 1 <= len(cand) - len(lower) <= 2
        if abs(len(cand) - len(lower)) > max_dist and not is_prefix_trunc:
            continue
        dist = damerau_levenshtein(lower, cand, max_dist=max_dist)
        if dist == 0:
            return None
        if dist > max_dist and not is_prefix_trunc:
            continue
        if dist == 2 and not is_prefix_trunc and (len(lower) < 6 or cand[0] != lower[0]):
            continue

        sim = 1.0 - (dist / max(len(lower), len(cand)))
        score = sim
        if cand[0] == lower[0]:
            score += 0.06
        if is_prefix_trunc:
            score += 0.08
        elif cand[:2] == lower[:2] and len(lower) >= 4:
            score += 0.04
        if cand in tenant_vocab:
            score += 0.12
        score += min(0.08, 0.025 * math.log1p(weight))
        reason = "prefix_omission" if is_prefix_trunc else ("transposition_or_typo" if dist == 1 else "multi_edit_typo")
        candidates.append((score, cand, dist, reason))

    if not candidates:
        return None

    candidates.sort(key=lambda item: (-item[0], item[2], item[1]))
    best_score, best_cand, best_dist, best_reason = candidates[0]

    best_stem = best_cand[:4]
    for sec_score, sec_cand, _, _ in candidates[1:]:
        if sec_cand[:4] == best_stem:
            continue
        if sec_score / max(best_score, 1e-6) >= 0.90:
            return None
        break

    confidence = round(min(0.99, best_score), 4)
    if confidence < min_confidence:
        return None

    corrected_text = best_cand.capitalize() if raw_tok[0].isupper() else best_cand
    return TypoCorrection(
        original=raw_tok,
        corrected=corrected_text,
        confidence=confidence,
        distance=best_dist,
        reason=best_reason,
    )


def correct_query(
    query: str,
    *,
    tenant_vocab: dict[str, int] | None = None,
    min_confidence: float = 0.78,
) -> tuple[str, list[TypoCorrection]]:
    """Return (corrected_query, corrections) conservatively preserving entities and intent."""
    normalized = normalize_query(query)
    if not normalized:
        return normalized, []

    t_vocab = {k.casefold(): int(v) for k, v in (tenant_vocab or {}).items() if len(k) >= 3 and k.isalpha() and v > 0}
    merged_vocab: dict[str, int] = dict(_GLOBAL_VOCAB_WEIGHTS)
    for term, freq in t_vocab.items():
        merged_vocab[term] = max(merged_vocab.get(term, 0), freq)

    spans = list(re.finditer(r"[^\W_]+", normalized))
    if not spans:
        return normalized, []

    out_parts: list[str] = []
    corrections: list[TypoCorrection] = []
    cursor = 0
    for idx, match in enumerate(spans):
        start, end = match.span()
        raw_tok = match.group(0)
        prev_ch = normalized[start - 1] if start > 0 else " "
        next_ch = normalized[end] if end < len(normalized) else " "
        attached_code = prev_ch in ("@", "/", "-", "_", ".", "$") or next_ch in ("@", "/", "-", "_", ".", "%")
        corr = (
            None
            if attached_code
            else _match_token(
                raw_tok,
                is_first=(idx == 0),
                vocab=merged_vocab,
                tenant_vocab=t_vocab,
                min_confidence=min_confidence,
            )
        )
        out_parts.append(normalized[cursor:start])
        if corr is not None:
            out_parts.append(corr.corrected)
            corrections.append(corr)
        else:
            out_parts.append(raw_tok)
        cursor = end
    out_parts.append(normalized[cursor:])
    return "".join(out_parts), corrections


_SELF_CONTAINED_Q = re.compile(
    r"^(?:what(?:'s|\s+is|\s+are)|who\s+(?:is|are)|define|explain|describe|list|summarize)\s+.+",
    re.I,
)


class QueryTransformer:
    """Modular, deterministic query transformer with strict preservation of original query and tenant boundaries."""

    def __init__(self, acronyms: dict[str, str] | None = None, synonyms: dict[str, str] | None = None,
                 max_variants: int = 4):
        self.acronyms = acronyms if acronyms is not None else ACRONYMS
        self.synonyms = synonyms if synonyms is not None else SYNONYMS
        self.max_variants = max(1, max_variants)

    def resolve_followup(self, query: str, conversation_context: list[str] | None) -> tuple[str, bool]:
        if not conversation_context:
            return query, False
        needs_resolution = bool(ANAPHORA.search(query)) or (
            len(content_tokens(query)) <= 2 and not _SELF_CONTAINED_Q.match(query.strip())
        )
        if not needs_resolution:
            return query, False
        topic_tokens: list[str] = []
        for turn in reversed(conversation_context[-3:]):
            if INJECTION_GUARD.search(turn):
                continue
            for tok in content_tokens(turn):
                if tok not in topic_tokens and tok not in content_tokens(query):
                    topic_tokens.append(tok)
            if topic_tokens:
                break
        if not topic_tokens:
            return query, False
        topic = " ".join(topic_tokens[:4])
        if ANAPHORA.search(query):
            resolved = ANAPHORA.sub(topic, query, count=1)
        else:
            resolved = f"{query} {topic}"
        return normalize_query(resolved), True

    def expand(self, query: str) -> tuple[str, set[str], list[str]]:
        tokens = re.findall(r"[a-zA-Z0-9_-]+", query)
        additions: list[str] = []
        expanded_terms: set[str] = set()
        applied: list[str] = []
        seen_add = {t.casefold() for t in tokens}
        for tok in tokens:
            key = tok.casefold()
            if key in self.acronyms:
                if "acronym" not in applied:
                    applied.append("acronym")
                for exp in self.acronyms[key].split():
                    expanded_terms.add(exp.casefold())
                    if exp.casefold() not in seen_add:
                        seen_add.add(exp.casefold())
                        additions.append(exp)
            if key in self.synonyms:
                if "synonym" not in applied:
                    applied.append("synonym")
                for exp in self.synonyms[key].split():
                    expanded_terms.add(exp.casefold())
                    if exp.casefold() not in seen_add:
                        seen_add.add(exp.casefold())
                        additions.append(exp)
        if re.search(r"\bread[\s-]+only\b", query, re.I):
            if "synonym" not in applied:
                applied.append("synonym")
            for exp in ("reader", "readonly"):
                expanded_terms.add(exp)
                if exp not in seen_add and exp == "reader":
                    seen_add.add(exp)
                    additions.append(exp)
        rewritten = f"{query} {' '.join(additions)}".strip() if additions else query
        return rewritten, expanded_terms, applied

    def subqueries(self, query: str) -> list[str]:
        parts = [p.strip(" ?.,;") for p in re.split(r"\band\b|;", query, flags=re.I) if p.strip(" ?.,;")]
        if len(parts) <= 1:
            return []
        # Carry shared question context (e.g., verb/object from tail) into shorter head clauses.
        tail_tokens = content_tokens(parts[-1])
        head_tokens = content_tokens(parts[0])
        variants: list[str] = []
        for idx, part in enumerate(parts):
            tokens = content_tokens(part)
            if not tokens:
                continue
            if idx == 0 and len(tokens) < 3 and len(tail_tokens) >= 2:
                variants.append(normalize_query(f"{part} {tail_tokens[-1]}"))
            elif idx > 0 and len(tokens) < 3 and len(head_tokens) >= 2:
                variants.append(normalize_query(f"{head_tokens[0]} {part}"))
            else:
                variants.append(normalize_query(part))
        return variants

    def transform(
        self,
        query: str,
        *,
        enable_transform: bool = False,
        multi_query: bool = False,
        conversation_context: list[str] | None = None,
        typo_tolerance: bool = False,
        tenant_vocab: dict[str, int] | None = None,
        min_typo_confidence: float = 0.78,
    ) -> QueryTransformResult:
        normalized = normalize_query(query)
        applied = ["normalize"] if normalized != query else []

        corrected_str: str | None = None
        corrections: list[TypoCorrection] = []
        if typo_tolerance:
            candidate_q, corrections = correct_query(
                normalized,
                tenant_vocab=tenant_vocab,
                min_confidence=min_typo_confidence,
            )
            if corrections and candidate_q != normalized:
                corrected_str = candidate_q
                applied.append("typo_correction")

        base_for_followup = corrected_str or normalized
        resolved, did_followup = self.resolve_followup(base_for_followup, conversation_context)
        if did_followup:
            applied.append("followup")

        if not enable_transform and not multi_query and not did_followup:
            variants = [normalized]
            if corrected_str and corrected_str not in variants:
                variants.append(corrected_str)
            return QueryTransformResult(
                original_query=query,
                normalized_query=normalized,
                resolved_query=resolved,
                rewritten_query=resolved,
                corrected_query=corrected_str,
                corrections=corrections,
                search_queries=variants[: self.max_variants],
                expanded_terms={c.corrected.casefold() for c in corrections},
                applied=applied,
            )

        rewritten, expanded_terms, exp_applied = self.expand(resolved)
        if enable_transform:
            applied.extend(exp_applied)
        expanded_terms.update(c.corrected.casefold() for c in corrections)

        variants = [normalized]
        if corrected_str and corrected_str not in variants:
            variants.append(corrected_str)
        if did_followup and resolved not in variants:
            variants.append(resolved)
        if enable_transform and rewritten not in variants:
            variants.append(rewritten)
        if multi_query:
            subs = self.subqueries(resolved)
            if subs:
                applied.append("multi_query")
            for sub in subs:
                sub_exp, sub_terms, _ = self.expand(sub)
                expanded_terms.update(sub_terms)
                candidate = sub_exp if enable_transform else sub
                if candidate not in variants:
                    variants.append(candidate)

        return QueryTransformResult(
            original_query=query,
            normalized_query=normalized,
            resolved_query=resolved,
            rewritten_query=rewritten if enable_transform else resolved,
            corrected_query=corrected_str,
            corrections=corrections,
            search_queries=variants[: self.max_variants],
            expanded_terms=expanded_terms,
            applied=applied,
        )
