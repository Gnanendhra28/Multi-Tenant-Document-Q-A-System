"""Production LLM inference reliability: normalized errors, circuit breakers, concurrency gates, and health tracking."""
from __future__ import annotations

from dataclasses import dataclass
import random
import threading
import time
from typing import Literal

from app.events import event
from app.telemetry import metrics, span


class LLMProviderError(RuntimeError):
    """Normalized provider failure carrying retry classification without leaking credentials."""

    def __init__(self, message: str, *, code: str = "provider_error", retryable: bool = False, status_code: int | None = None):
        super().__init__(message)
        self.code = code
        self.retryable = retryable
        self.status_code = status_code


def compute_backoff_delay(attempt: int, base: float = 0.25, cap: float = 2.0, jitter_ratio: float = 0.25) -> float:
    raw = min(base * (2 ** attempt), cap)
    spread = raw * jitter_ratio
    return max(0.0, raw + random.uniform(-spread, spread))


@dataclass
class CircuitState:
    state: Literal["closed", "open", "half_open"] = "closed"
    failures: int = 0
    opened_at: float = 0.0
    half_open_inflight: int = 0


class CircuitBreaker:
    """Thread-safe per-model circuit breaker preventing retry storms on degraded providers."""

    def __init__(self, failure_threshold: int = 3, recovery_timeout: float = 30.0, half_open_max_calls: int = 1):
        self.failure_threshold = max(1, failure_threshold)
        self.recovery_timeout = max(0.01, recovery_timeout)
        self.half_open_max_calls = max(1, half_open_max_calls)
        self._lock = threading.Lock()
        self._states: dict[str, CircuitState] = {}

    def _entry(self, key: str) -> CircuitState:
        return self._states.setdefault(key, CircuitState())

    def state_of(self, key: str) -> str:
        with self._lock:
            entry = self._entry(key)
            if entry.state == "open" and (time.monotonic() - entry.opened_at) >= self.recovery_timeout:
                entry.state = "half_open"
                entry.half_open_inflight = 0
            return entry.state

    def allow(self, key: str) -> bool:
        with self._lock:
            entry = self._entry(key)
            now = time.monotonic()
            if entry.state == "open":
                if (now - entry.opened_at) >= self.recovery_timeout:
                    entry.state = "half_open"
                    entry.half_open_inflight = 0
                else:
                    metrics.inc("circuit_open_rejections")
                    metrics.set_gauge(f"circuit_state:{key}", "open")
                    return False
            if entry.state == "half_open":
                if entry.half_open_inflight >= self.half_open_max_calls:
                    metrics.inc("circuit_open_rejections")
                    return False
                entry.half_open_inflight += 1
            metrics.set_gauge(f"circuit_state:{key}", entry.state)
            return True

    def record_success(self, key: str) -> None:
        with self._lock:
            entry = self._entry(key)
            entry.state = "closed"
            entry.failures = 0
            entry.half_open_inflight = 0
            metrics.set_gauge(f"circuit_state:{key}", "closed")

    def record_failure(self, key: str, *, trip: bool = True) -> None:
        with self._lock:
            entry = self._entry(key)
            entry.half_open_inflight = max(0, entry.half_open_inflight - 1)
            if not trip:
                return
            entry.failures += 1
            if entry.state == "half_open" or entry.failures >= self.failure_threshold:
                entry.state = "open"
                entry.opened_at = time.monotonic()
            metrics.set_gauge(f"circuit_state:{key}", entry.state)

    def reset(self) -> None:
        with self._lock:
            self._states.clear()


class ConcurrencyLimiter:
    """Bounded concurrency guard for outbound LLM requests."""

    def __init__(self, max_concurrency: int = 16, acquire_timeout: float = 2.0):
        self.max_concurrency = max(1, max_concurrency)
        self.acquire_timeout = max(0.01, acquire_timeout)
        self._sem = threading.Semaphore(self.max_concurrency)

    def acquire(self) -> bool:
        return self._sem.acquire(timeout=self.acquire_timeout)

    def release(self) -> None:
        self._sem.release()


@dataclass
class ProviderHealth:
    calls: int = 0
    successes: int = 0
    failures: int = 0
    retries: int = 0
    total_latency_ms: float = 0.0
    last_error_code: str | None = None

    def to_dict(self, circuit_state: str) -> dict:
        return {
            "calls": self.calls,
            "successes": self.successes,
            "failures": self.failures,
            "retries": self.retries,
            "avg_latency_ms": round(self.total_latency_ms / self.calls, 3) if self.calls else 0.0,
            "error_rate": round(self.failures / self.calls, 4) if self.calls else 0.0,
            "last_error_code": self.last_error_code,
            "circuit_state": circuit_state,
        }


class ProviderHealthRegistry:
    def __init__(self):
        self._lock = threading.Lock()
        self._stats: dict[str, ProviderHealth] = {}

    def record(self, key: str, *, success: bool, latency_ms: float, retries: int = 0, error_code: str | None = None):
        with self._lock:
            stat = self._stats.setdefault(key, ProviderHealth())
            stat.calls += 1
            if success:
                stat.successes += 1
            else:
                stat.failures += 1
                stat.last_error_code = error_code
            stat.retries += retries
            stat.total_latency_ms += latency_ms

    def snapshot(self, breaker: CircuitBreaker | None = None) -> dict[str, dict]:
        with self._lock:
            return {
                key: stat.to_dict(breaker.state_of(key) if breaker else "closed")
                for key, stat in self._stats.items()
            }

    def reset(self) -> None:
        with self._lock:
            self._stats.clear()


DEFAULT_BREAKER = CircuitBreaker()
DEFAULT_LIMITER = ConcurrencyLimiter()
DEFAULT_HEALTH = ProviderHealthRegistry()


class ReliableLLMExecutor:
    """Executes provider inference with cancellation, concurrency bounds, circuit breaking, and optional fallback."""

    def __init__(
        self,
        breaker: CircuitBreaker | None = None,
        limiter: ConcurrencyLimiter | None = None,
        health: ProviderHealthRegistry | None = None,
    ):
        self.breaker = breaker or DEFAULT_BREAKER
        self.limiter = limiter or DEFAULT_LIMITER
        self.health = health or DEFAULT_HEALTH

    @staticmethod
    def key_for(provider) -> str:
        pname = getattr(provider, "provider_name", provider.__class__.__name__.lower())
        return f"{pname}:{provider.model}"

    def execute(
        self,
        provider,
        question: str,
        evidence: list[dict],
        *,
        fallback_provider=None,
        cancel_event: threading.Event | None = None,
    ):
        if cancel_event is not None and cancel_event.is_set():
            raise LLMProviderError("Request cancelled before inference", code="cancelled", retryable=False)

        key = self.key_for(provider)
        if not self.breaker.allow(key):
            if fallback_provider is not None:
                return self.execute(fallback_provider, question, evidence, fallback_provider=None, cancel_event=cancel_event)
            raise LLMProviderError("Provider circuit open", code="circuit_open", retryable=True)

        if not self.limiter.acquire():
            metrics.inc("llm_concurrency_rejections")
            raise LLMProviderError("LLM concurrency limit exceeded", code="concurrency_limit", retryable=True)

        started = time.perf_counter()
        try:
            with span("llm_inference", provider=getattr(provider, "provider_name", "unknown"), model=provider.model):
                result = provider.generate(question, evidence)
            if cancel_event is not None and cancel_event.is_set():
                raise LLMProviderError("Request cancelled during inference", code="cancelled", retryable=False)
            retries_used = getattr(result, "retries_used", 0)
            self.breaker.record_success(key)
            self.health.record(key, success=True, latency_ms=result.latency_ms, retries=retries_used)
            metrics.inc("llm_calls_ok")
            if retries_used:
                metrics.inc("llm_retries", retries_used)
            metrics.observe("llm_inference_ms", result.latency_ms)
            event(
                "llm_inference",
                outcome="ok",
                provider=getattr(provider, "provider_name", "unknown"),
                model=result.model,
                latency_ms=round(result.latency_ms, 2),
                ttft_ms=getattr(result, "ttft_ms", None),
                retries=retries_used,
                circuit_state=self.breaker.state_of(key),
            )
            return result
        except Exception as exc:
            elapsed_ms = (time.perf_counter() - started) * 1000
            code = getattr(exc, "code", "provider_error")
            retryable = getattr(exc, "retryable", True)
            # Only trip circuit breaker on transient/availability failures, not auth/400 config errors.
            trip = retryable and code != "cancelled"
            self.breaker.record_failure(key, trip=trip)
            self.health.record(key, success=False, latency_ms=elapsed_ms, error_code=code)
            metrics.inc("llm_calls_failed")
            event(
                "llm_inference",
                outcome="failed",
                provider=getattr(provider, "provider_name", "unknown"),
                model=provider.model,
                latency_ms=round(elapsed_ms, 2),
                error_code=code,
                circuit_state=self.breaker.state_of(key),
            )
            if fallback_provider is not None and code != "cancelled":
                return self.execute(fallback_provider, question, evidence, fallback_provider=None, cancel_event=cancel_event)
            if isinstance(exc, LLMProviderError):
                raise
            raise LLMProviderError(str(exc), code=code, retryable=retryable) from None
        finally:
            self.limiter.release()
