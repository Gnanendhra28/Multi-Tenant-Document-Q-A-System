from collections import defaultdict
from contextlib import contextmanager
import os
import threading

from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, ConsoleSpanExporter

provider = TracerProvider()
if os.getenv("QA_TRACE_CONSOLE") == "1":
    provider.add_span_processor(BatchSpanProcessor(ConsoleSpanExporter()))
tracer = provider.get_tracer("document-qa")


class MetricsRegistry:
    """Thread-safe in-process observability counters and latency summaries (no secrets or prompts)."""

    def __init__(self):
        self._lock = threading.Lock()
        self._counters: dict[str, float] = defaultdict(float)
        self._gauges: dict[str, str | float] = {}
        self._latencies: dict[str, list[float]] = defaultdict(list)

    def inc(self, name: str, value: float = 1.0) -> None:
        with self._lock:
            self._counters[name] += value

    def set_gauge(self, name: str, value: str | float) -> None:
        with self._lock:
            self._gauges[name] = value

    def observe(self, name: str, ms: float) -> None:
        with self._lock:
            bucket = self._latencies[name]
            bucket.append(float(ms))
            if len(bucket) > 1000:
                del bucket[:500]

    def snapshot(self) -> dict:
        with self._lock:
            latency_summary = {}
            for name, vals in self._latencies.items():
                if vals:
                    latency_summary[name] = {
                        "count": len(vals),
                        "mean_ms": round(sum(vals) / len(vals), 3),
                        "max_ms": round(max(vals), 3),
                    }
            return {
                "counters": dict(self._counters),
                "gauges": dict(self._gauges),
                "latencies": latency_summary,
            }

    def reset(self) -> None:
        with self._lock:
            self._counters.clear()
            self._gauges.clear()
            self._latencies.clear()


metrics = MetricsRegistry()


@contextmanager
def span(name: str, **attributes):
    with tracer.start_as_current_span(name, record_exception=False, set_status_on_exception=False) as active:
        for key, value in attributes.items():
            if value is not None:
                active.set_attribute(key, value)
        yield active
