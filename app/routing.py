"""Task classification and configurable cost/latency/capability-aware model routing."""
from __future__ import annotations

from dataclasses import dataclass, field
import json
import os
from typing import Literal

from app.events import event
from app.llm_reliability import CircuitBreaker, DEFAULT_BREAKER
from app.numerical import detect_numerical_operation

TaskType = Literal["abstention", "numerical", "multi_doc_synthesis", "simple_factual"]
RoutingPolicy = Literal["balanced", "cost_first", "latency_first", "quality_first"]
_ROUTING_POLICIES: dict[str, RoutingPolicy] = {
    "balanced": "balanced",
    "cost_first": "cost_first",
    "latency_first": "latency_first",
    "quality_first": "quality_first",
}


@dataclass(frozen=True)
class ModelSpec:
    provider: str
    model: str
    capabilities: frozenset[str] = field(default_factory=lambda: frozenset({"simple_factual", "multi_doc_synthesis", "numerical", "abstention"}))
    cost_per_1k_input: float = 0.0
    cost_per_1k_output: float = 0.0
    typical_latency_ms: float = 500.0
    quality_tier: int = 2
    max_context_tokens: int = 8192
    base_url: str | None = None

    @property
    def key(self) -> str:
        return f"{self.provider}:{self.model}"

    def estimated_unit_cost(self) -> float:
        return self.cost_per_1k_input + (0.5 * self.cost_per_1k_output)


@dataclass
class RoutingDecision:
    task_type: TaskType
    policy: RoutingPolicy
    selected: ModelSpec | None
    fallback: ModelSpec | None = None
    reason: str = ""
    abstain_recommended: bool = False


DEFAULT_MODELS: list[ModelSpec] = [
    ModelSpec(
        provider="mock",
        model="mock-evidence-v1",
        capabilities=frozenset({"simple_factual", "multi_doc_synthesis", "numerical", "abstention"}),
        cost_per_1k_input=0.0,
        cost_per_1k_output=0.0,
        typical_latency_ms=0.5,
        quality_tier=1,
        max_context_tokens=16384,
    ),
    ModelSpec(
        provider="openai",
        model="gpt-4o-mini",
        capabilities=frozenset({"simple_factual", "multi_doc_synthesis", "numerical", "abstention"}),
        cost_per_1k_input=0.00015,
        cost_per_1k_output=0.00060,
        typical_latency_ms=450.0,
        quality_tier=2,
        max_context_tokens=128000,
    ),
    ModelSpec(
        provider="openai",
        model="gpt-4o",
        capabilities=frozenset({"simple_factual", "multi_doc_synthesis", "numerical", "abstention"}),
        cost_per_1k_input=0.00250,
        cost_per_1k_output=0.01000,
        typical_latency_ms=950.0,
        quality_tier=3,
        max_context_tokens=128000,
    ),
    ModelSpec(
        provider="local",
        model="qwen2.5:3b",
        capabilities=frozenset({"simple_factual", "multi_doc_synthesis", "numerical", "abstention"}),
        cost_per_1k_input=0.0,
        cost_per_1k_output=0.0,
        typical_latency_ms=1200.0,
        quality_tier=2,
        max_context_tokens=32768,
        base_url="http://127.0.0.1:11434/v1",
    ),
]


def classify_task(question: str, selected_evidence: list[dict], *, should_abstain: bool = False) -> TaskType:
    if should_abstain or not selected_evidence:
        return "abstention"
    if detect_numerical_operation(question) is not None:
        return "numerical"
    doc_ids = {str(item.get("document_id", "")) for item in selected_evidence if item.get("document_id")}
    if len(doc_ids) >= 2 or len(selected_evidence) >= 3 or " and " in question.casefold():
        return "multi_doc_synthesis"
    return "simple_factual"


class ModelRouter:
    """Selects models based on task requirements, policy, circuit health, and optional tenant overrides."""

    def __init__(
        self,
        catalog: list[ModelSpec] | None = None,
        policy: RoutingPolicy = "balanced",
        tenant_overrides: dict[str, str] | None = None,
        breaker: CircuitBreaker | None = None,
    ):
        self.catalog = catalog if catalog is not None else list(DEFAULT_MODELS)
        self.policy: RoutingPolicy = policy
        self.tenant_overrides = tenant_overrides or {}
        self.breaker = breaker or DEFAULT_BREAKER

    @classmethod
    def from_environment(cls) -> "ModelRouter":
        policy = _ROUTING_POLICIES.get(os.getenv("QA_ROUTING_POLICY", "balanced").lower(), "balanced")
        raw_catalog = os.getenv("QA_ROUTING_MODELS_JSON")
        catalog = None
        if raw_catalog:
            items = json.loads(raw_catalog)
            catalog = [
                ModelSpec(
                    provider=item["provider"],
                    model=item["model"],
                    capabilities=frozenset(item.get("capabilities", ["simple_factual", "multi_doc_synthesis", "numerical", "abstention"])),
                    cost_per_1k_input=float(item.get("cost_per_1k_input", 0.0)),
                    cost_per_1k_output=float(item.get("cost_per_1k_output", 0.0)),
                    typical_latency_ms=float(item.get("typical_latency_ms", 500.0)),
                    quality_tier=int(item.get("quality_tier", 2)),
                    max_context_tokens=int(item.get("max_context_tokens", 8192)),
                    base_url=item.get("base_url"),
                )
                for item in items
            ]
        raw_tenants = os.getenv("QA_TENANT_MODEL_OVERRIDES_JSON")
        overrides = json.loads(raw_tenants) if raw_tenants else {}
        if catalog is None:
            catalog = list(DEFAULT_MODELS)
        if os.getenv("QA_LLM_PROVIDER", "mock").lower() == "local":
            local_model = os.getenv("QA_LLM_MODEL") or "qwen2.5:3b"
            local_url = os.getenv("QA_LLM_BASE_URL") or "http://127.0.0.1:11434/v1"
            if not any(spec.provider == "local" and spec.model == local_model for spec in catalog):
                catalog.append(
                    ModelSpec(
                        provider="local",
                        model=local_model,
                        cost_per_1k_input=0.0,
                        cost_per_1k_output=0.0,
                        typical_latency_ms=1200.0,
                        quality_tier=2,
                        max_context_tokens=32768,
                        base_url=local_url,
                    )
                )
        return cls(catalog=catalog, policy=policy, tenant_overrides=overrides)

    def route(
        self,
        *,
        tenant_id: str,
        task_type: TaskType,
        context_tokens: int,
        allowed_providers: set[str] | None = None,
        policy: RoutingPolicy | None = None,
    ) -> RoutingDecision:
        eff_policy: RoutingPolicy = policy if policy is not None else self.policy
        if task_type == "abstention":
            event("llm_route", task_type=task_type, policy=eff_policy, model="none", reason="abstention_short_circuit")
            return RoutingDecision(task_type=task_type, policy=eff_policy, selected=None, reason="abstention_short_circuit", abstain_recommended=True)

        eligible = [
            spec
            for spec in self.catalog
            if (allowed_providers is None or spec.provider in allowed_providers)
            and task_type in spec.capabilities
            and spec.max_context_tokens >= context_tokens
            and self.breaker.state_of(spec.key) != "open"
        ]
        if not eligible:
            event("llm_route", task_type=task_type, policy=eff_policy, model="none", reason="no_capable_healthy_model")
            return RoutingDecision(task_type=task_type, policy=eff_policy, selected=None, reason="no_capable_healthy_model", abstain_recommended=True)

        override_model = self.tenant_overrides.get(tenant_id)
        if override_model:
            for spec in eligible:
                if spec.model == override_model or spec.key == override_model:
                    fallback = next((c for c in eligible if c.key != spec.key), None)
                    event("llm_route", task_type=task_type, policy=eff_policy, model=spec.model, reason="tenant_override")
                    return RoutingDecision(task_type=task_type, policy=eff_policy, selected=spec, fallback=fallback, reason="tenant_override")

        def sort_key(spec: ModelSpec):
            if eff_policy == "cost_first":
                return (spec.estimated_unit_cost(), spec.typical_latency_ms, -spec.quality_tier)
            if eff_policy == "latency_first":
                return (spec.typical_latency_ms, spec.estimated_unit_cost(), -spec.quality_tier)
            if eff_policy == "quality_first":
                return (-spec.quality_tier, spec.estimated_unit_cost(), spec.typical_latency_ms)
            # Balanced: prioritize higher quality tier for synthesis/numerical, cost-efficient for simple factual.
            if task_type in ("multi_doc_synthesis", "numerical"):
                return (-spec.quality_tier, spec.estimated_unit_cost(), spec.typical_latency_ms)
            return (spec.estimated_unit_cost(), spec.typical_latency_ms, -spec.quality_tier)

        ordered = sorted(eligible, key=sort_key)
        selected = ordered[0]
        fallback = ordered[1] if len(ordered) > 1 else None
        event("llm_route", task_type=task_type, policy=eff_policy, provider=selected.provider, model=selected.model, reason=f"policy_{eff_policy}")
        return RoutingDecision(task_type=task_type, policy=eff_policy, selected=selected, fallback=fallback, reason=f"policy_{eff_policy}")
