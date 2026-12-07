from collections import Counter
import json
import math
from typing import Any, Protocol

from app.db import connect
from app.embeddings import embed_batches, has_searchable_tokens, tokens
from app.events import event, timer
from app.models import format_pgvector
from app.query_transform import QueryTransformer, content_tokens
from app.refinement import Refinement
from app.reranking import rerank_hits


def scope(options, allowed_doc_ids=None):
    clauses, params = [], []
    if options and options.document_id:
        clauses.append("p.document_id=?")
        params.append(str(options.document_id))
    if options and options.page:
        clauses.append("p.page=?")
        params.append(options.page)
    if allowed_doc_ids is not None:
        marks = ",".join("?" for _ in allowed_doc_ids)
        clauses.append(f"p.document_id IN ({marks})")
        params.extend(allowed_doc_ids)
    return "".join(" AND " + clause for clause in clauses), params


class VectorStore(Protocol):
    def write(self, db: Any, tenant: str, doc: Any, passages: Any, vectors: Any) -> Any: ...
    def dense(
        self,
        db: Any,
        tenant: str,
        model: str,
        query_vector: Any,
        limit: int,
        options: Any = None,
        allowed_doc_ids: list[str] | None = None,
    ) -> list[tuple[str, float]]: ...


class PgVectorIndex:
    """PostgreSQL pgvector HNSW storage and cosine similarity retrieval backend."""

    def __init__(self, dimension: int = 768, *, ef_search: int = 64, iterative_scan: str = "relaxed_order"):
        self.dimension = int(dimension)
        self.ef_search = max(1, int(ef_search))
        self.iterative_scan = iterative_scan

    def write(self, db, tenant, doc, passages, vectors):
        for pos, (p, vector) in enumerate(zip(passages, vectors, strict=True)):
            if len(vector) != self.dimension:
                raise ValueError(f"Expected {self.dimension}-d vector for pgvector storage, got {len(vector)}")
            counts = Counter(tokens(getattr(p, "index_text", None) or p.content))
            vec_literal = format_pgvector(vector)
            db.execute(
                """
                INSERT INTO passages (
                    tenant_id, id, document_id, position, page,
                    start_offset, end_offset, content, token_count, vector
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, CAST(? AS vector))
                """,
                (tenant, p.id, doc, pos, p.page, p.start, p.end, p.content, sum(counts.values()), vec_literal),
            )
            db.executemany(
                "INSERT INTO postings (tenant_id, term, passage_id, frequency) VALUES (?, ?, ?, ?)",
                ((tenant, term, p.id, freq) for term, freq in counts.items()),
            )

    def _configure_hnsw_session(self, db: Any) -> None:
        db.execute(f"SET LOCAL hnsw.ef_search = {self.ef_search}")
        if self.iterative_scan in ("relaxed_order", "strict_order"):
            row = db.execute("SELECT current_setting('hnsw.iterative_scan', true)").fetchone()
            if row and row[0] is not None:
                db.execute(f"SET LOCAL hnsw.iterative_scan = {self.iterative_scan}")

    def dense(
        self,
        db: Any,
        tenant: str,
        model: str,
        query_vector: Any,
        limit: int,
        options: Any = None,
        allowed_doc_ids: list[str] | None = None,
    ) -> list[tuple[str, float]]:
        if len(query_vector) != self.dimension:
            raise ValueError(f"Expected {self.dimension}-d query vector for pgvector search, got {len(query_vector)}")
        if allowed_doc_ids is not None and len(allowed_doc_ids) == 0:
            return []
        self._configure_hnsw_session(db)
        where, params = scope(options, allowed_doc_ids)
        vec_literal = format_pgvector(query_vector)
        rows = db.execute(
            f"""
            SELECT p.id, (1.0 - (p.vector <=> CAST(? AS vector))) AS similarity
            FROM passages p
            JOIN ingestion i ON i.tenant_id = p.tenant_id AND i.document_id = p.document_id
            WHERE p.tenant_id = ? AND i.model = ? {where}
            ORDER BY p.vector <=> CAST(? AS vector) ASC
            LIMIT ?
            """,
            (vec_literal, tenant, model, *params, vec_literal, max(1, int(limit))),
        ).fetchall()
        hits = [(str(row["id"]), float(row["similarity"])) for row in rows]
        hits.sort(key=lambda item: (-item[1], item[0]))
        return hits


def create_vector_index(path: Any, settings: Any) -> VectorStore:
    if not (isinstance(path, str) and path.startswith("postgresql+psycopg://")):
        raise RuntimeError("pgvector storage requires a postgresql+psycopg:// QA_DATABASE_URL")
    if getattr(settings, "vector_backend", "pgvector") != "pgvector":
        raise RuntimeError("QA_VECTOR_BACKEND=pgvector is required")
    return PgVectorIndex(dimension=settings.dimension)


def bm25(db, tenant, query, limit, options=None, allowed_doc_ids=None):
    terms = sorted(set(tokens(query)))
    if not terms:
        return []
    where, params = scope(options, allowed_doc_ids)
    total, average = db.execute(
        f"SELECT count(*), avg(token_count) FROM passages p WHERE tenant_id=? {where}", (tenant, *params)
    ).fetchone()
    average = float(average or 0)
    if not average:
        return []
    marks = ",".join("?" for _ in terms)
    rows = db.execute(
        f"""
        SELECT t.passage_id, t.frequency, p.token_count,
               count(*) OVER (PARTITION BY t.term) AS df
        FROM postings t JOIN passages p ON p.tenant_id=t.tenant_id AND p.id=t.passage_id
        WHERE t.tenant_id=? AND t.term IN ({marks}) {where}
    """,
        (tenant, *terms, *params),
    )
    scores: Counter[str] = Counter()
    for pid, freq, length, df in rows:
        idf = math.log1p((total - df + 0.5) / (df + 0.5))
        scores[pid] += idf * freq * 2.2 / (freq + 1.2 * (0.25 + 0.75 * length / average))
    return sorted(scores.items(), key=lambda item: (-item[1], item[0]))[:limit]


def rank(lists, method, k, rrf_k, weights=None):
    results: dict[str, dict[str, Any]] = {}
    for name, candidates in lists.items():
        base = "dense" if name.startswith("dense") else ("bm25" if name.startswith("bm25") else name)
        list_weight = 1.0
        if weights:
            list_weight = weights.get(name, weights.get(base, 1.0))
        for position, (pid, raw) in enumerate(candidates, 1):
            hit = results.setdefault(pid, {"chunk_id": pid, "score": 0.0, "provenance": {}})
            contribution = (list_weight / (rrf_k + position)) if method == "hybrid" else raw
            hit["score"] += contribution
            hit["provenance"][name] = {"rank": position, "raw_score": raw, "contribution": contribution}
    return sorted(results.values(), key=lambda hit: (-hit["score"], hit["chunk_id"]))[:k]


def _resolve_metadata_doc_ids(db, tenant: str, metadata_filters: dict[str, str]) -> list[str]:
    rows = db.execute(
        """
        SELECT d.id, d.title, i.filename, i.media_type, i.metadata
        FROM documents d
        JOIN ingestion i ON i.tenant_id = d.tenant_id AND i.document_id = d.id
        WHERE d.tenant_id = ?
    """,
        (tenant,),
    ).fetchall()
    matched: list[str] = []
    for row in rows:
        meta = json.loads(row["metadata"] or "{}")
        ok = True
        for key, expected in metadata_filters.items():
            target = str(expected).casefold()
            if key == "title":
                actual = str(row["title"] or "").casefold()
            elif key == "filename":
                actual = str(row["filename"] or "").casefold()
            elif key == "media_type":
                actual = str(row["media_type"] or "").casefold()
            else:
                actual = str(meta.get(key, "")).casefold()
            if actual != target:
                ok = False
                break
        if ok:
            matched.append(row["id"])
    return matched


def deduplicate_hits(hits: list[dict], jaccard_threshold: float = 0.85) -> list[dict]:
    kept: list[dict] = []
    seen_exact: set[str] = set()
    kept_tokens: list[tuple[str, int, set[str]]] = []
    for hit in hits:
        norm = " ".join(hit["content"].split()).casefold()
        if norm in seen_exact:
            continue
        toks = set(tokens(hit["content"]))
        near_dup = False
        for doc_id, page, prev_toks in kept_tokens:
            if doc_id == hit["document_id"] and page == hit["page"] and toks and prev_toks:
                jaccard = len(toks & prev_toks) / len(toks | prev_toks)
                if jaccard >= jaccard_threshold:
                    near_dup = True
                    break
        if near_dup:
            continue
        seen_exact.add(norm)
        kept_tokens.append((hit["document_id"], hit["page"], toks))
        kept.append(hit)
    return kept


def _load_tenant_vocab(db, tenant: str, limit: int = 4000) -> dict[str, int]:
    """Load bounded, strictly tenant-scoped vocabulary from the tenant's own postings."""
    rows = db.execute(
        """
        SELECT term, sum(frequency) AS total_freq
        FROM postings
        WHERE tenant_id=? AND length(term) >= 3
        GROUP BY term
        ORDER BY total_freq DESC
        LIMIT ?
    """,
        (tenant, limit),
    ).fetchall()
    return {
        str(r[0]): int(r[1])
        for r in rows
        if r[0] and str(r[0]).isalpha()
    }


class Retrieval:
    def __init__(self, path, provider, settings, index):
        self.path, self.provider, self.settings, self.index = path, provider, settings, index
        self.transformer = QueryTransformer()
        self.last_rerank_ms: float = 0.0
        self.last_transform_result = None
        self.last_neighbor_hits: list[dict] = []

    def _call_dense(self, db, tenant, vector, candidates, options, allowed_doc_ids):
        if allowed_doc_ids is None:
            return self.index.dense(db, tenant, self.provider.identity, vector, candidates, options)
        try:
            return self.index.dense(
                db, tenant, self.provider.identity, vector, candidates, options, allowed_doc_ids=allowed_doc_ids
            )
        except TypeError:
            hits = self.index.dense(db, tenant, self.provider.identity, vector, candidates, options)
            allowed = set(allowed_doc_ids)
            rows = db.execute(
                "SELECT id, document_id FROM passages WHERE tenant_id=?", (tenant,)
            ).fetchall()
            pid_to_doc = {r["id"]: r["document_id"] for r in rows}
            return [(pid, score) for pid, score in hits if pid_to_doc.get(pid) in allowed]

    def fetch_neighbors(self, tenant: str, hits: list[dict], *, options: Refinement | None = None) -> list[dict]:
        """Retrieve tenant-scoped adjacent passages for context expansion without altering ranked hits."""
        if not hits:
            return []
        opt = options or Refinement()
        seed = hits[0]
        window = max(1, opt.neighbor_window)
        with connect(self.path, tenant_id=tenant) as db:
            allowed_doc_ids = None
            if opt.metadata_filters:
                allowed_doc_ids = _resolve_metadata_doc_ids(db, tenant, opt.metadata_filters)
            where, params = scope(opt, allowed_doc_ids)
            rows = db.execute(
                f"""
                SELECT p.id AS chunk_id, p.document_id, d.title, p.position, p.page,
                       p.start_offset, p.end_offset, p.content, i.metadata
                FROM passages p
                JOIN documents d ON p.tenant_id=d.tenant_id AND p.document_id=d.id
                LEFT JOIN ingestion i ON i.tenant_id=p.tenant_id AND i.document_id=p.document_id
                WHERE p.tenant_id=? AND p.document_id=? AND p.position BETWEEN ? AND ?
                      AND p.id != ? {where}
                ORDER BY abs(p.position - ?) ASC, p.position DESC
                LIMIT ?
            """,
                (
                    tenant,
                    seed["document_id"],
                    max(0, seed["position"] - window),
                    seed["position"] + window,
                    seed["chunk_id"],
                    *params,
                    seed["position"],
                    window * 2,
                ),
            ).fetchall()
        existing_ids = {h["chunk_id"] for h in hits}
        neighbors: list[dict] = []
        for row in rows:
            if row["chunk_id"] in existing_ids:
                continue
            neighbor = dict(row)
            raw_meta = neighbor.pop("metadata", None)
            neighbor["metadata"] = json.loads(raw_meta or "{}")
            neighbor.update(
                score=0.0,
                provenance={"neighbor": {"rank": 1, "raw_score": 0.0, "contribution": 0.0}},
            )
            neighbors.append(neighbor)
            break
        return neighbors

    def search(self, tenant, query, method="hybrid", k=3, candidates=20, rrf_k=60, refinement=None):
        self.last_rerank_ms = 0.0
        self.last_neighbor_hits = []
        if not has_searchable_tokens(query):
            self.last_transform_result = None
            return []
        with timer("search", method=method):
            lists = {}
            options = refinement or Refinement()
            typo_enabled = (
                options.typo_tolerance
                if options.typo_tolerance is not None
                else getattr(self.settings, "typo_tolerance", True)
            )
            min_typo_conf = getattr(self.settings, "typo_confidence_threshold", 0.78)

            with connect(self.path, tenant_id=tenant, isolation_level="REPEATABLE READ") as db:
                allowed_doc_ids = None
                if options.metadata_filters:
                    allowed_doc_ids = _resolve_metadata_doc_ids(db, tenant, options.metadata_filters)
                    if not allowed_doc_ids:
                        return []

                tenant_vocab = _load_tenant_vocab(db, tenant) if typo_enabled else None
                tf_result = self.transformer.transform(
                    query,
                    enable_transform=options.transform,
                    multi_query=options.multi_query,
                    conversation_context=options.conversation_context,
                    typo_tolerance=typo_enabled,
                    tenant_vocab=tenant_vocab,
                    min_typo_confidence=min_typo_conf,
                )
                self.last_transform_result = tf_result
                variants = tf_result.search_queries or [query]

                vectors = []
                if method in ("dense", "hybrid"):
                    with timer("query_embedding"):
                        vectors = embed_batches(self.provider, self.settings, variants)

                list_weights: dict[str, float] = {}
                typo_conf = (
                    min(c.confidence for c in tf_result.corrections)
                    if tf_result.corrections
                    else 0.0
                )
                for i, variant in enumerate(variants):
                    if variant == tf_result.corrected_query and i > 0:
                        suffix = "_typo"
                        variant_scale = round(min(0.92, 0.74 + 0.18 * typo_conf), 4)
                    else:
                        suffix = "" if i == 0 else f"_v{i}"
                        variant_scale = 1.0 if i == 0 else 0.85
                    if method in ("dense", "hybrid"):
                        name = "dense" + suffix
                        lists[name] = self._call_dense(db, tenant, vectors[i], candidates, options, allowed_doc_ids)
                        list_weights[name] = options.dense_weight * variant_scale
                    if method in ("bm25", "hybrid"):
                        name = "bm25" + suffix
                        lists[name] = bm25(db, tenant, variant, candidates, options, allowed_doc_ids=allowed_doc_ids)
                        list_weights[name] = options.bm25_weight * variant_scale

                depth = candidates if (options.rerank or options.deduplicate or options.contextual) else k
                fusion_method = "hybrid" if (len(variants) > 1 or options.dense_weight != 1.0 or options.bm25_weight != 1.0) and method == "hybrid" else ("hybrid" if len(variants) > 1 else method)
                hits = rank(lists, fusion_method, depth, rrf_k, weights=list_weights)

                for hit in hits:
                    row = db.execute(
                        """
                        SELECT p.document_id, d.title, p.position, p.page, p.start_offset,
                               p.end_offset, p.content, i.metadata
                        FROM passages p
                        JOIN documents d ON d.tenant_id=p.tenant_id AND d.id=p.document_id
                        LEFT JOIN ingestion i ON i.tenant_id=p.tenant_id AND i.document_id=p.document_id
                        WHERE p.tenant_id=? AND p.id=?
                    """,
                        (tenant, hit["chunk_id"]),
                    ).fetchone()
                    row_dict = dict(row)
                    raw_meta = row_dict.pop("metadata", None)
                    hit.update(row_dict)
                    hit["metadata"] = json.loads(raw_meta or "{}")

            event("candidates", method=method, **{key: len(value) for key, value in lists.items()})

            if options.contextual and hits:
                q_terms = set(content_tokens(tf_result.rewritten_query))
                for hit in hits:
                    meta_text = " ".join(
                        [hit.get("title", "")]
                        + [f"{mk} {mv}" for mk, mv in (hit.get("metadata") or {}).items()]
                    )
                    meta_terms = set(tokens(meta_text))
                    overlap = len(q_terms & meta_terms) / max(1, len(q_terms)) if q_terms else 0.0
                    if overlap > 0:
                        boost = 0.015 * overlap
                        hit["score"] += boost
                        hit["provenance"]["contextual"] = {"rank": 0, "raw_score": overlap, "contribution": boost}
                hits.sort(key=lambda h: (-h["score"], h["chunk_id"]))

            if options.deduplicate and hits:
                hits = deduplicate_hits(hits)

            if options.rerank:
                rerank_query = tf_result.resolved_query if tf_result.resolved_query else query
                rerank_res = rerank_hits(
                    rerank_query,
                    hits,
                    model=options.rerank_model or self.settings.rerank_model,
                    backend=options.rerank_backend or self.settings.rerank_backend,
                    timeout=self.settings.rerank_timeout,
                )
                hits = rerank_res.hits
                self.last_rerank_ms = rerank_res.latency_ms

            hits = hits[:k]
            if options.neighbors and hits and k > 1:
                self.last_neighbor_hits = self.fetch_neighbors(tenant, hits, options=options)
            return hits
