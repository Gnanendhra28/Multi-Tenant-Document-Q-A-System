"""Token accounting, configurable model pricing, persistent tenant usage records, and safe query caching."""
from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import os
import threading
import time
from uuid import uuid4

from app.db import connect, get_corpus_version
from app.events import correlation
from app.telemetry import metrics

DEFAULT_PRICING: dict[str, tuple[float, float]] = {
    "mock-evidence-v1": (0.0, 0.0),
    "gpt-4o-mini": (0.00015, 0.00060),
    "gpt-4o": (0.00250, 0.01000),
    "gpt-4.1-mini": (0.00040, 0.00160),
    "gpt-4.1": (0.00200, 0.00800),
}


def estimate_tokens(text: str) -> int:
    if not text:
        return 0
    return max(1, (len(text) + 3) // 4)


def pricing_table() -> dict[str, tuple[float, float]]:
    table = dict(DEFAULT_PRICING)
    raw = os.getenv("QA_MODEL_PRICING_JSON")
    if raw:
        try:
            loaded = json.loads(raw)
            for model, rates in loaded.items():
                if isinstance(rates, dict):
                    table[model] = (float(rates.get("input_per_1k", 0.0)), float(rates.get("output_per_1k", 0.0)))
                elif isinstance(rates, (list, tuple)) and len(rates) == 2:
                    table[model] = (float(rates[0]), float(rates[1]))
        except (ValueError, TypeError):
            pass
    return table


def estimate_cost_usd(model: str, input_tokens: int, output_tokens: int, provider: str = "") -> float:
    if provider == "mock":
        return 0.0
    in_rate, out_rate = pricing_table().get(model, (0.0, 0.0))
    cost = (max(0, input_tokens) / 1000.0) * in_rate + (max(0, output_tokens) / 1000.0) * out_rate
    return round(cost, 8)


@dataclass
class TokenBreakdown:
    system_prompt_tokens: int
    query_tokens: int
    context_tokens_raw: int
    context_tokens_compressed: int
    output_tokens: int
    total_tokens: int
    estimated_cost_usd: float


def record_usage(
    path,
    *,
    tenant_id: str,
    user_id: str | None,
    provider: str,
    model: str,
    input_tokens: int,
    output_tokens: int,
    latency_ms: float,
    success: bool,
    error_code: str | None = None,
    request_id: str | None = None,
) -> float:
    """Persist sanitized inference usage record for both successful and failed calls."""
    total_tokens = max(0, input_tokens) + max(0, output_tokens)
    cost = estimate_cost_usd(model, input_tokens, output_tokens, provider=provider)
    rid = request_id or correlation.get()
    metrics.inc("llm_tokens_input", max(0, input_tokens))
    metrics.inc("llm_tokens_output", max(0, output_tokens))
    metrics.inc("llm_estimated_cost_usd", cost)
    try:
        with connect(path, tenant_id=tenant_id) as db:
            db.execute(
                """
                INSERT INTO llm_usage (
                    id, tenant_id, user_id, provider, model, request_id,
                    input_tokens, output_tokens, total_tokens, estimated_cost_usd,
                    latency_ms, success, error_code, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(uuid4()),
                    tenant_id,
                    user_id,
                    provider,
                    model,
                    rid,
                    max(0, int(input_tokens)),
                    max(0, int(output_tokens)),
                    total_tokens,
                    cost,
                    round(float(latency_ms), 3),
                    1 if success else 0,
                    error_code,
                    datetime.now(timezone.utc).isoformat(),
                ),
            )
    except Exception as exc:
        # Never block or crash the response path if accounting storage is transiently unavailable,
        # e.g. in pure unit tests without a migrated database.
        import logging

        logging.getLogger("uvicorn.error.phase2").debug("usage_accounting_skipped type=%s", type(exc).__name__)
    return cost


def usage_summary(path, tenant_id: str, limit: int = 20) -> dict:
    """Return tenant-scoped LLM usage totals, per-model/user breakdowns, and sanitized recent logs."""
    with connect(path, tenant_id=tenant_id) as db:
        agg = db.execute(
            """
            SELECT count(*),
                   coalesce(sum(CASE WHEN success = 1 THEN 1 ELSE 0 END), 0),
                   coalesce(sum(CASE WHEN success = 0 THEN 1 ELSE 0 END), 0),
                   coalesce(sum(input_tokens), 0),
                   coalesce(sum(output_tokens), 0),
                   coalesce(sum(total_tokens), 0),
                   coalesce(sum(estimated_cost_usd), 0.0),
                   coalesce(avg(latency_ms), 0.0)
            FROM llm_usage WHERE tenant_id = ?
            """,
            (tenant_id,),
        ).fetchone()
        by_model_rows = db.execute(
            """
            SELECT model, provider, count(*) AS requests,
                   coalesce(sum(total_tokens), 0) AS total_tokens,
                   coalesce(sum(estimated_cost_usd), 0.0) AS estimated_cost_usd
            FROM llm_usage WHERE tenant_id = ?
            GROUP BY model, provider
            ORDER BY requests DESC, model
            """,
            (tenant_id,),
        ).fetchall()
        by_user_rows = db.execute(
            """
            SELECT coalesce(user_id, 'tenant_key') AS user_id, count(*) AS requests,
                   coalesce(sum(total_tokens), 0) AS total_tokens,
                   coalesce(sum(estimated_cost_usd), 0.0) AS estimated_cost_usd
            FROM llm_usage WHERE tenant_id = ?
            GROUP BY coalesce(user_id, 'tenant_key')
            ORDER BY requests DESC
            """,
            (tenant_id,),
        ).fetchall()
        recent_rows = db.execute(
            """
            SELECT id, user_id, provider, model, request_id, input_tokens, output_tokens,
                   total_tokens, estimated_cost_usd, latency_ms, success, error_code, created_at
            FROM llm_usage WHERE tenant_id = ?
            ORDER BY created_at DESC, id DESC LIMIT ?
            """,
            (tenant_id, limit),
        ).fetchall()

    return {
        "tenant_id": tenant_id,
        "total_requests": int(agg[0]),
        "successful_requests": int(agg[1]),
        "failed_requests": int(agg[2]),
        "input_tokens": int(agg[3]),
        "output_tokens": int(agg[4]),
        "total_tokens": int(agg[5]),
        "estimated_cost_usd": round(float(agg[6]), 8),
        "avg_latency_ms": round(float(agg[7]), 3),
        "by_model": [dict(r) for r in by_model_rows],
        "by_user": [dict(r) for r in by_user_rows],
        "recent": [dict(r) for r in recent_rows],
    }


class AskCache:
    """Tenant-isolated, index-versioned TTL + LRU cache with optional Redis synchronization."""

    def __init__(self, max_entries: int = 256, ttl_seconds: float | None = None, *, use_redis: bool = True):
        self.max_entries = max(1, max_entries)
        self.ttl_seconds = ttl_seconds
        self.use_redis = use_redis
        self._lock = threading.Lock()
        self._store: OrderedDict[str, tuple[float, dict]] = OrderedDict()

    def _effective_ttl(self) -> float:
        if self.ttl_seconds is not None:
            return max(0.0, float(self.ttl_seconds))
        try:
            return max(1.0, float(os.getenv("QA_CACHE_TTL", "60")))
        except ValueError:
            return 60.0

    @staticmethod
    def _version(path, tenant_id: str) -> str:
        try:
            with connect(path, tenant_id=tenant_id) as db:
                corpus_ver = get_corpus_version(db, tenant_id)
                row = db.execute(
                    """
                    SELECT (SELECT count(*) FROM documents WHERE tenant_id=?),
                           (SELECT count(*) FROM ingestion WHERE tenant_id=?),
                           (SELECT count(*) FROM passages WHERE tenant_id=?)
                    """,
                    (tenant_id, tenant_id, tenant_id),
                ).fetchone()
                return f"{corpus_ver}:{row[0]}:{row[1]}:{row[2]}"
        except Exception:
            return "0:0:0:0"

    def make_key(
        self,
        path,
        *,
        tenant_id: str,
        model: str,
        question: str,
        top_k: int,
        refinement_json: str,
        normalized_query: str = "",
        typo_enabled: bool = True,
    ) -> str:
        ver = self._version(path, tenant_id)
        norm_part = normalized_query or question
        digest = hashlib.sha256(
            f"{model}|{question}|{norm_part}|{int(typo_enabled)}|{top_k}|{refinement_json}".encode()
        ).hexdigest()
        return f"{tenant_id}:{ver}:{digest}"

    def get(self, key: str) -> dict | None:
        now = time.monotonic()
        with self._lock:
            entry = self._store.get(key)
            if entry is not None:
                expires_at, val = entry
                if now <= expires_at:
                    self._store.move_to_end(key)
                    metrics.inc("ask_cache_hits")
                    return dict(val)
                del self._store[key]
        if self.use_redis:
            try:
                from redis import RedisError
                from app.infrastructure import client as redis_client

                store = redis_client()
                if store is not None:
                    raw = store.get(f"qa:ask:{key}")
                    if raw:
                        loaded = json.loads(raw)
                        ttl = self._effective_ttl()
                        with self._lock:
                            self._store[key] = (time.monotonic() + ttl, dict(loaded))
                            self._store.move_to_end(key)
                            while len(self._store) > self.max_entries:
                                self._store.popitem(last=False)
                        metrics.inc("ask_cache_hits")
                        return dict(loaded)
            except (RedisError, ValueError, TypeError):
                pass
        metrics.inc("ask_cache_misses")
        return None

    def put(self, key: str, value: dict) -> None:
        ttl = self._effective_ttl()
        if ttl <= 0:
            return
        with self._lock:
            self._store[key] = (time.monotonic() + ttl, dict(value))
            self._store.move_to_end(key)
            while len(self._store) > self.max_entries:
                self._store.popitem(last=False)
        if self.use_redis:
            try:
                from redis import RedisError
                from app.infrastructure import client as redis_client

                store = redis_client()
                if store is not None:
                    store.setex(f"qa:ask:{key}", max(1, int(ttl)), json.dumps(value))
            except (RedisError, ValueError, TypeError):
                pass

    def invalidate_tenant(self, tenant_id: str) -> None:
        prefix = f"{tenant_id}:"
        with self._lock:
            stale = [k for k in self._store if k.startswith(prefix)]
            for k in stale:
                del self._store[k]
        if self.use_redis:
            try:
                from redis import RedisError
                from app.infrastructure import client as redis_client

                store = redis_client()
                if store is not None and hasattr(store, "scan_iter") and hasattr(store, "delete"):
                    keys = list(store.scan_iter(match=f"qa:ask:{tenant_id}:*", count=100))
                    if keys:
                        store.delete(*keys)
            except (RedisError, ValueError, TypeError):
                pass

    def clear(self) -> None:
        with self._lock:
            self._store.clear()


GLOBAL_ASK_CACHE = AskCache()


def invalidate_ask_cache(tenant_id: str) -> None:
    """Explicitly evict in-memory and Redis AskCache entries for a mutated tenant."""
    GLOBAL_ASK_CACHE.invalidate_tenant(tenant_id)
