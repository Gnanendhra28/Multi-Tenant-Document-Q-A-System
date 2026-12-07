import asyncio
import json
from pathlib import Path
import threading
import time
from uuid import uuid4

import httpx
import pytest

from app.answering import (
    GroundednessEvaluator,
    MockLLMProvider,
    OpenAICompatibleProvider,
    RAGOrchestrator,
    Citation,
)
from app.db import connect, create_tenant, migrate
from app.embeddings import OllamaEncoder
from app.ingestion import Ingestion
from app.llm_reliability import (
    CircuitBreaker,
    ConcurrencyLimiter,
    LLMProviderError,
    ProviderHealthRegistry,
    ReliableLLMExecutor,
)
from app.main import create_app
from app.numerical import compute_verified_numerical
from app.refinement import Refinement
from app.retrieval import PgVectorIndex, Retrieval
from app.routing import ModelRouter, ModelSpec, classify_task
from app.settings import Settings
from app.structured_output import StructuredOutputValidator
from app.telemetry import metrics
from app.usage_accounting import AskCache, estimate_cost_usd, record_usage, usage_summary
from evaluation.phase6_eval import run_track


def _setup(pg_db):
    import secrets
    from app.db import digest
    migrate(pg_db.migrator_url)
    keys, tenants = [], []
    for n in ("AlphaCorp", "BetaCorp"):
        create_tenant(pg_db.migrator_url, n)
        tok = secrets.token_urlsafe(32)
        uid = str(uuid4())
        with connect(pg_db.migrator_url) as db:
            tid = db.execute("SELECT id FROM tenants WHERE name=?", (n,)).fetchone()[0]
            db.execute("INSERT INTO accounts(id, tenant_id, username, password_hash, role, status) VALUES (?, ?, 'owner', 'h', 'company_admin', 'active')", (uid, tid))
            db.execute("INSERT INTO sessions(digest, tenant_id, account_id, expires) VALUES (?, ?, ?, ?)", (digest(tok), tid, uid, int(time.time()) + 3600))
            tenants.append(tid)
            keys.append(tok)
    return pg_db.url, keys, tenants


def test_structured_output_validation_and_repair():
    val = StructuredOutputValidator()
    allowed = {"c1", "c2"}

    # Strict valid output
    ok = val.validate_raw('{"answer":"Leave is 20 days.","evidence_chunk_ids":["c1"],"insufficient_evidence":false}', allowed_chunk_ids=allowed)
    assert ok.valid and ok.output is not None and ok.output.evidence_chunk_ids == ["c1"]

    # Bounded markdown fence repair
    fenced = val.validate_raw('```json\n{"answer":"Leave is 20 days.","evidence_chunk_ids":["c1"],"insufficient_evidence":false}\n```', allowed_chunk_ids=allowed)
    assert fenced.valid and fenced.repaired

    # Reject malformed JSON, unexpected fields, empty non-abstaining answer, fabricated & duplicate IDs, wrong types
    for bad in (
        "not json",
        '{"answer":"ok","extra":"bad"}',
        '{"answer":"   ","evidence_chunk_ids":["c1"],"insufficient_evidence":false}',
        '{"answer":"ok","evidence_chunk_ids":["invented"],"insufficient_evidence":false}',
        '{"answer":"ok","evidence_chunk_ids":["c1","c1"],"insufficient_evidence":false}',
        '{"answer":123,"evidence_chunk_ids":[],"insufficient_evidence":false}',
    ):
        res = val.validate_raw(bad, allowed_chunk_ids=allowed)
        assert res.valid is False

    # Bounded 1-attempt provider repair retry even when network retries=0
    attempts = []

    def fake_post(url, **kwargs):
        attempts.append(1)
        body = "not-json" if len(attempts) == 1 else '{"answer":"Leave is 20 days.","evidence_chunk_ids":["c1"],"insufficient_evidence":false}'
        return httpx.Response(200, json={"choices": [{"message": {"content": body}}], "usage": {"prompt_tokens": 10, "completion_tokens": 5}}, request=httpx.Request("POST", url))

    orig_post = httpx.post
    httpx.post = fake_post
    try:
        p = OpenAICompatibleProvider("gpt-4o-mini", "k", retries=0, repair_retries=1)
        out = p.generate("q", [{"chunk_id": "c1", "content": "Leave is 20 days."}])
        assert len(attempts) == 2 and out.retries_used == 1
        assert out.output.answer == "Leave is 20 days."
    finally:
        httpx.post = orig_post


def test_local_provider_defaults_and_no_mock_routing_fallback(monkeypatch, pg_db):
    from app.answering import provider_from_environment

    monkeypatch.setenv("QA_LLM_PROVIDER", "local")
    monkeypatch.delenv("QA_LLM_MODEL", raising=False)
    monkeypatch.delenv("QA_LLM_LOCAL_TIMEOUT", raising=False)
    monkeypatch.delenv("QA_LLM_REPAIR_RETRIES", raising=False)
    monkeypatch.setenv("QA_LLM_TIMEOUT", "20")
    # Local timeout uses explicit QA_LLM_LOCAL_TIMEOUT -> QA_LLM_TIMEOUT -> 120; unset QA_LLM_TIMEOUT gives 120s
    monkeypatch.delenv("QA_LLM_TIMEOUT", raising=False)
    p = provider_from_environment()
    assert isinstance(p, OpenAICompatibleProvider)
    assert p.provider_name == "local"
    assert p.model == "qwen2.5:3b"
    assert p.timeout == 120.0
    assert p.repair_retries == 1

    # Router configured with QA_LLM_PROVIDER=local registers qwen2.5:3b and never routes to mock
    monkeypatch.setenv("QA_LLM_MODEL", "qwen2.5:3b")
    monkeypatch.setenv("QA_LLM_BASE_URL", "http://127.0.0.1:11434/v1")
    monkeypatch.setenv("QA_ROUTING_ENABLED", "1")
    router = ModelRouter.from_environment()
    decision = router.route(tenant_id="t1", task_type="simple_factual", context_tokens=200, allowed_providers={"local"})
    assert decision.selected is not None
    assert decision.selected.provider == "local" and decision.selected.model == "qwen2.5:3b"
    assert decision.fallback is None or decision.fallback.provider != "mock"

    # When local endpoint is unavailable, /v1/ask returns 503 instead of silently falling back to MockLLMProvider
    import secrets
    from app.db import digest
    migrate(pg_db.migrator_url)
    create_tenant(pg_db.migrator_url, "LocalCorp")
    key = secrets.token_urlsafe(32)
    uid = str(uuid4())
    with connect(pg_db.migrator_url) as db:
        tid = db.execute("SELECT id FROM tenants").fetchone()[0]
        db.execute("INSERT INTO accounts(id, tenant_id, username, password_hash, role, status) VALUES (?, ?, 'owner', 'h', 'company_admin', 'active')", (uid, tid))
        db.execute("INSERT INTO sessions(digest, tenant_id, account_id, expires) VALUES (?, ?, ?, ?)", (digest(key), tid, uid, int(time.time()) + 3600))
    s = Settings()
    Ingestion(pg_db.url, OllamaEncoder(s), s, PgVectorIndex(s.dimension)).upload(tid, "p.txt", "text/plain", b"Annual leave is 20 days.")
    monkeypatch.setenv("QA_LLM_BASE_URL", "http://127.0.0.1:1/v1")
    monkeypatch.setenv("QA_LLM_RETRIES", "0")
    monkeypatch.setenv("QA_LLM_CONNECT_TIMEOUT", "0.2")
    api = create_app(pg_db.url)

    async def check_503():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api), base_url="http://test") as client:
            res = await client.post("/v1/ask", headers={"Authorization": f"Bearer {key}"}, json={"question": "How many annual leave days?"})
            assert res.status_code == 503

    asyncio.run(check_503())


def test_numerical_safeguards_and_manipulation_rejection():
    # Sum
    s = compute_verified_numerical(
        "What is the combined budget of travel and training?",
        [
            {"chunk_id": "c1", "document_id": "d1", "content": "Travel budget is 200 dollars."},
            {"chunk_id": "c2", "document_id": "d2", "content": "Training budget is 150 dollars."},
        ],
    )
    assert s.status == "computed" and s.result_value == 350.0 and s.unit == "dollars"

    # Difference
    d = compute_verified_numerical(
        "How much training budget remains after expenditure?",
        [{"chunk_id": "c1", "document_id": "d1", "content": "Annual training budget is 1200 dollars. Expenditure is 450 dollars."}],
    )
    assert d.status == "computed" and d.result_value == 750.0 and "750" in d.formatted_answer

    # Percentage
    pct = compute_verified_numerical(
        "What percentage of the budget is spent?",
        [{"chunk_id": "c1", "document_id": "d1", "content": "Annual budget is 1200 dollars. Spent amount is 300 dollars."}],
    )
    assert pct.status == "computed" and pct.result_value == pytest.approx(25.0) and pct.unit == "%"

    # Ratio
    rat = compute_verified_numerical(
        "What is the ratio of senior allowance to junior allowance?",
        [{"chunk_id": "c1", "document_id": "d1", "content": "Senior allowance is 100 dollars. Junior allowance is 25 dollars."}],
    )
    assert rat.status == "computed" and rat.result_value == pytest.approx(4.0)

    # Unit mismatch rejected
    mismatch = compute_verified_numerical(
        "What is the sum of vacation and budget?",
        [
            {"chunk_id": "c1", "document_id": "d1", "content": "Vacation is 20 days."},
            {"chunk_id": "c2", "document_id": "d2", "content": "Budget is 100 dollars."},
        ],
    )
    assert mismatch.status == "unit_mismatch"

    # Missing inputs rejected
    missing = compute_verified_numerical(
        "How much budget remains?",
        [{"chunk_id": "c1", "document_id": "d1", "content": "Budget is 100 dollars."}],
    )
    assert missing.status == "missing_inputs"

    # Division by zero rejected
    zero_div = compute_verified_numerical(
        "What percentage of the budget is spent?",
        [{"chunk_id": "c1", "document_id": "d1", "content": "Spent is 50 dollars. Total budget is 0 dollars."}],
    )
    assert zero_div.status == "invalid_operation"

    # Groundedness rejects unverified manipulated calculation
    cite = Citation(document_id="d1", document_title="ledger.txt", chunk_id="c1", page_number=1, excerpt="Budget is 1200 dollars. Spent is 450 dollars.")
    abstain, status = GroundednessEvaluator().evaluate(
        "Calculated from cited sources: 999 dollars.",
        [{"chunk_id": "c1", "content": cite.excerpt}],
        [cite],
        False,
        verified_calculations={"Calculated from cited sources (1200 - 450): 750 dollars."},
    )
    assert abstain is True and status == "insufficient_evidence"


def test_circuit_breaker_concurrency_cancellation_and_fallback():
    breaker = CircuitBreaker(failure_threshold=2, recovery_timeout=0.05)
    limiter = ConcurrencyLimiter(max_concurrency=2, acquire_timeout=0.05)
    health = ProviderHealthRegistry()
    executor = ReliableLLMExecutor(breaker=breaker, limiter=limiter, health=health)

    class FlakyProvider:
        provider_name = "openai"
        model = "flaky-model"

        def generate(self, q, e):
            raise LLMProviderError("upstream timeout", code="timeout", retryable=True)

    flaky = FlakyProvider()
    for _ in range(2):
        with pytest.raises(LLMProviderError) as exc:
            executor.execute(flaky, "q", [])
        assert exc.value.code == "timeout"

    # 3rd call must be short-circuited without invoking provider
    assert breaker.state_of("openai:flaky-model") == "open"
    with pytest.raises(LLMProviderError) as exc_open:
        executor.execute(flaky, "q", [])
    assert exc_open.value.code == "circuit_open"

    # With fallback configured, routes to healthy fallback provider
    res = executor.execute(flaky, "leave", [{"chunk_id": "c1", "content": "Annual leave is 20 days."}], fallback_provider=MockLLMProvider())
    assert res.model == "mock-evidence-v1" and not res.output.insufficient_evidence

    # Wait for recovery_timeout -> half-open -> success closes circuit
    time.sleep(0.06)
    assert breaker.state_of("openai:flaky-model") == "half_open"
    executor.execute(MockLLMProvider("flaky-model"), "leave", [{"chunk_id": "c1", "content": "Annual leave is 20 days."}])

    # Cancellation handling
    ev = threading.Event()
    ev.set()
    with pytest.raises(LLMProviderError) as exc_cancel:
        executor.execute(MockLLMProvider(), "q", [], cancel_event=ev)
    assert exc_cancel.value.code == "cancelled"

    # Concurrency limit saturation
    assert limiter.acquire()
    assert limiter.acquire()
    try:
        with pytest.raises(LLMProviderError) as exc_conc:
            executor.execute(MockLLMProvider(), "q", [])
        assert exc_conc.value.code == "concurrency_limit"
    finally:
        limiter.release()
        limiter.release()


def test_streaming_ttft_and_auth_no_retry(monkeypatch):
    calls = []

    def fake_post(url, **kwargs):
        calls.append(1)
        return httpx.Response(401, json={"error": "bad key"}, request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx, "post", fake_post)
    p = OpenAICompatibleProvider("gpt-4o-mini", "secret-api-key-123", retries=3)
    with pytest.raises(LLMProviderError) as exc:
        p.generate("q", [])
    assert exc.value.code == "auth_error" and exc.value.retryable is False
    assert len(calls) == 1
    assert "secret-api-key-123" not in str(exc.value)

    # Streaming TTFT
    class FakeStream:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def raise_for_status(self):
            return None

        def iter_lines(self):
            yield 'data: {"choices":[{"delta":{"content":"{\\"answer\\":\\"20 days\\","}}]}'
            yield 'data: {"choices":[{"delta":{"content":"\\"evidence_chunk_ids\\":[\\"c1\\"],\\"insufficient_evidence\\":false}"}}],"usage":{"prompt_tokens":15,"completion_tokens":8}}'
            yield "data: [DONE]"

    monkeypatch.setattr(httpx, "stream", lambda *a, **kw: FakeStream())
    sp = OpenAICompatibleProvider("gpt-4o-mini", "secret", stream=True)
    res = sp.generate("q", [{"chunk_id": "c1", "content": "20 days"}])
    assert res.ttft_ms is not None and res.ttft_ms >= 0.0
    assert res.usage.input_tokens == 15 and res.usage.output_tokens == 8


def test_model_routing_policies_and_controlled_failure():
    breaker = CircuitBreaker(failure_threshold=1)
    catalog = [
        ModelSpec("openai", "gpt-4o-mini", capabilities=frozenset({"simple_factual", "numerical"}), cost_per_1k_input=0.00015, cost_per_1k_output=0.0006, typical_latency_ms=300, quality_tier=2, max_context_tokens=8000),
        ModelSpec("openai", "gpt-4o", capabilities=frozenset({"simple_factual", "multi_doc_synthesis", "numerical"}), cost_per_1k_input=0.0025, cost_per_1k_output=0.01, typical_latency_ms=800, quality_tier=3, max_context_tokens=16000),
    ]
    router = ModelRouter(catalog=catalog, tenant_overrides={"tenant-vip": "gpt-4o"}, breaker=breaker)

    assert classify_task("How many days?", [{"document_id": "d1"}]) == "simple_factual"
    assert classify_task("How much budget remains?", [{"document_id": "d1"}]) == "numerical"
    assert classify_task("Compare policies", [{"document_id": "d1"}, {"document_id": "d2"}]) == "multi_doc_synthesis"
    assert classify_task("Missing?", [], should_abstain=True) == "abstention"

    d1 = router.route(tenant_id="t1", task_type="simple_factual", context_tokens=200, policy="cost_first")
    assert d1.selected is not None and d1.selected.model == "gpt-4o-mini"
    d2 = router.route(tenant_id="t1", task_type="multi_doc_synthesis", context_tokens=200, policy="balanced")
    assert d2.selected is not None and d2.selected.model == "gpt-4o"
    d3 = router.route(tenant_id="tenant-vip", task_type="simple_factual", context_tokens=200)
    assert d3.selected is not None and d3.selected.model == "gpt-4o"
    assert router.route(tenant_id="t1", task_type="abstention", context_tokens=0).abstain_recommended is True

    # Controlled failure/abstention when capable model circuit is open or context exceeds budget
    breaker.record_failure("openai:gpt-4o", trip=True)
    no_model = router.route(tenant_id="t1", task_type="multi_doc_synthesis", context_tokens=200)
    assert no_model.selected is None and no_model.abstain_recommended is True


def test_usage_accounting_rbac_cross_tenant_and_failure_recording(pg_db, monkeypatch):
    path, keys, tenants = _setup(pg_db)
    monkeypatch.setenv("QA_LLM_PROVIDER", "mock")
    monkeypatch.setenv("QA_MODEL_PRICING_JSON", json.dumps({"gpt-4o-mini": {"input_per_1k": 0.001, "output_per_1k": 0.002}}))
    assert estimate_cost_usd("gpt-4o-mini", 1000, 500, provider="openai") == pytest.approx(0.002)

    api = create_app(path)

    async def exercise():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api), base_url="http://test") as client:
            admin_a = {"Authorization": f"Bearer {keys[0]}"}
            admin_b = {"Authorization": f"Bearer {keys[1]}"}

            # Create member user in Tenant A
            await client.post("/v1/users", headers=admin_a, json={"username": "alice", "password": "secure-passphrase-123", "role": "member"})
            tok = (await client.post("/v1/login", json={"tenant": "AlphaCorp", "username": "alice", "password": "secure-passphrase-123"})).json()["access_token"]
            alice_headers = {"Authorization": f"Bearer {tok}"}

            await client.post("/v1/uploads", headers=admin_a | {"X-Filename": "policy.txt", "Content-Type": "text/plain"}, content=b"Annual leave is 20 days.")
            await client.post("/v1/uploads", headers=admin_b | {"X-Filename": "secret.txt", "Content-Type": "text/plain"}, content=b"Beta secret leave is 99 days.")

            # Member Alice asks a question -> succeeds and records usage under AlphaCorp + Alice's user_id
            ask_a = await client.post("/v1/ask", headers=alice_headers, json={"question": "How many annual leave days?"})
            assert ask_a.status_code == 200

            # Member cannot access /v1/usage/llm (403); global /v1/llm/health is no longer exposed on tenant routes
            assert (await client.get("/v1/usage/llm", headers=alice_headers)).status_code == 403
            assert (await client.get("/v1/llm/health", headers=alice_headers)).status_code == 404

            # Company Admin A sees only AlphaCorp usage; Company Admin B sees 0 AlphaCorp requests
            sum_a = (await client.get("/v1/usage/llm", headers=admin_a)).json()
            sum_b = (await client.get("/v1/usage/llm", headers=admin_b)).json()
            assert sum_a["total_requests"] == 1
            assert sum_a["successful_requests"] == 1
            assert "alice" not in json.dumps(sum_b)
            assert sum_b["total_requests"] == 0
            # Verify no prompt/content leakage in stored summary
            assert "Annual leave is 20 days" not in json.dumps(sum_a)

            health_res = await client.get("/v1/system/health", headers=admin_a)
            assert health_res.status_code == 200 and "llm_providers" not in health_res.json()

    asyncio.run(exercise())

    # Verify failed provider calls are recorded safely with error_code
    record_usage(path, tenant_id=tenants[0], user_id=None, provider="openai", model="gpt-4o-mini",
                 input_tokens=100, output_tokens=0, latency_ms=250.0, success=False, error_code="timeout")
    summary = usage_summary(path, tenants[0])
    assert summary["failed_requests"] == 1
    assert summary["recent"][0]["error_code"] == "timeout"


def test_ask_cache_tenant_isolation_and_invalidation(pg_db):
    path, _, (tenant_a, tenant_b) = _setup(pg_db)
    s = Settings()
    enc, idx = OllamaEncoder(s), PgVectorIndex(s.dimension)
    ing = Ingestion(path, enc, s, idx)
    ing.upload(tenant_a, "a.txt", "text/plain", b"Annual leave is 20 days.")
    ing.upload(tenant_b, "b.txt", "text/plain", b"Annual leave is 99 days.")

    cache = AskCache()
    ret = Retrieval(path, enc, s, idx)
    rag = RAGOrchestrator(ret, MockLLMProvider(), cache=cache)

    res_a1 = rag.ask(tenant_a, "How many annual leave days?")
    res_b1 = rag.ask(tenant_b, "How many annual leave days?")
    assert "20 days" in res_a1.answer
    assert "99 days" in res_b1.answer

    # Cached hit for tenant A returns 20 days without leaking tenant B
    metrics.reset()
    res_a2 = rag.ask(tenant_a, "How many annual leave days?")
    assert "20 days" in res_a2.answer
    assert metrics.snapshot()["counters"].get("ask_cache_hits", 0) >= 1

    # Index change for tenant A invalidates key cleanly
    ing.upload(tenant_a, "a2.txt", "text/plain", b"Probation is 90 days.")
    key_after = cache.make_key(path, tenant_id=tenant_a, model="mock-evidence-v1", question="How many annual leave days?", top_k=5, refinement_json="")
    assert cache.get(key_after) is None


def test_phase6_separate_evaluation_tracks(monkeypatch):
    ds = Path(__file__).resolve().parents[1] / "evaluation" / "phase5_dataset.json"
    mock_report = run_track(ds, track="mock")
    assert mock_report["status"] == "ok"
    assert mock_report["answer_correctness"] == 1.0
    assert mock_report["numerical_reasoning"] == 1.0
    assert mock_report["tokens"]["context_token_reduction_pct"] > 50.0

    # Unconfigured hosted track must report not_configured rather than fabricating scores
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    unconf = run_track(ds, track="hosted_model")
    assert unconf["status"] == "not_configured"

    # Simulated OpenAI-compatible provider (no paid API call) runs separately on hosted_model track
    class StubOpenAI(OpenAICompatibleProvider):
        def generate(self, question, evidence):
            return MockLLMProvider(self.model).generate(question, evidence)

    hosted_stub = run_track(ds, track="hosted_model", provider=StubOpenAI("gpt-4o-mini", "dummy-local-test-key"))
    assert hosted_stub["track"] == "hosted_model"
    assert hosted_stub["answer_correctness"] == 1.0
