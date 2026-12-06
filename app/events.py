from contextlib import contextmanager
from contextvars import ContextVar
import json
import logging
import time

correlation: ContextVar[str | None] = ContextVar("correlation", default=None)
logger = logging.getLogger("uvicorn.error.phase2")

SENSITIVE_KEYS = frozenset({"api_key", "authorization", "password", "secret", "token", "prompt", "evidence", "content"})


def _sanitize(fields: dict) -> dict:
    return {k: ("[redacted]" if k.casefold() in SENSITIVE_KEYS else v) for k, v in fields.items()}


def event(stage, **fields):
    from opentelemetry import trace

    trace_id = format(trace.get_current_span().get_span_context().trace_id, "032x")
    safe = _sanitize(fields)
    logger.info(json.dumps({"trace_id": trace_id, "stage": stage, "request_id": correlation.get(), **safe}))


@contextmanager
def timer(stage, **fields):
    start = time.monotonic()
    try:
        from app.telemetry import span

        with span(stage, **{k: v for k, v in _sanitize(fields).items() if isinstance(v, (str, int, float, bool))}):
            yield
    except Exception:
        event(stage, outcome="failed", **fields)
        raise
    else:
        ms = round((time.monotonic() - start) * 1000, 2)
        from app.telemetry import metrics

        metrics.observe(stage, ms)
        event(stage, outcome="ok", ms=ms, **fields)
