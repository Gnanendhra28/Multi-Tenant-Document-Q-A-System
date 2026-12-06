"""Live Ollama integration tests separated from offline CI (run explicitly with QA_RUN_LIVE_LLM=1)."""
from __future__ import annotations

import asyncio
import os
from pathlib import Path

import httpx
import pytest

from app.answering import OpenAICompatibleProvider, provider_from_environment
from app.db import connect, create_tenant, migrate
from app.llm_reliability import CircuitBreaker, ConcurrencyLimiter, LLMProviderError, ProviderHealthRegistry, ReliableLLMExecutor
from app.main import create_app
from app.usage_accounting import usage_summary
from scripts.demo_setup import seed_demo

LIVE_ENABLED = os.getenv("QA_RUN_LIVE_LLM") == "1"


@pytest.mark.live_llm
@pytest.mark.skipif(not LIVE_ENABLED, reason="Live LLM tests skipped unless QA_RUN_LIVE_LLM=1")
def test_live_ollama_provider_smoke_and_circuit_breaker(monkeypatch):
    base_url = os.getenv("QA_LLM_BASE_URL", "http://127.0.0.1:11434/v1")
    model = os.getenv("QA_LLM_MODEL", "qwen2.5:3b")
    monkeypatch.setenv("QA_LLM_PROVIDER", "local")
    monkeypatch.setenv("QA_LLM_BASE_URL", base_url)
    monkeypatch.setenv("QA_LLM_MODEL", model)
    monkeypatch.setenv("QA_LLM_LOCAL_TIMEOUT", os.getenv("QA_LLM_LOCAL_TIMEOUT", "120"))
    monkeypatch.setenv("QA_LLM_RETRIES", "1")
    monkeypatch.setenv("QA_LLM_REPAIR_RETRIES", "1")

    models_resp = httpx.get(f"{base_url.rstrip('/')}/models", timeout=5.0)
    assert models_resp.status_code == 200
    installed = [m.get("id", "") for m in models_resp.json().get("data", [])]
    assert any(model in mid for mid in installed), f"Expected {model} in {installed}"

    provider = provider_from_environment()
    assert isinstance(provider, OpenAICompatibleProvider)
    assert provider.provider_name == "local" and provider.model == model

    evidence = [{"chunk_id": "chunk-live-1", "content": "Annual vacation allowance is 20 days. Requests require manager approval."}]
    res = provider.generate("How many days of annual vacation are allowed?", evidence)
    assert res.provider == "local"
    assert res.model == model
    assert not res.output.insufficient_evidence
    assert "20" in res.output.answer
    assert res.output.evidence_chunk_ids == ["chunk-live-1"]
    assert res.latency_ms > 0
    assert res.usage.input_tokens is not None and res.usage.input_tokens > 0
    assert res.usage.output_tokens is not None and res.usage.output_tokens > 0

    # Failure & circuit breaker verification against unreachable endpoint (zero fallback to mock)
    bad = OpenAICompatibleProvider(model, "local-none", base_url="http://127.0.0.1:1/v1", timeout=2.0, connect_timeout=0.3, retries=0, provider_name="local")
    breaker = CircuitBreaker(failure_threshold=2, recovery_timeout=30.0)
    executor = ReliableLLMExecutor(breaker=breaker, limiter=ConcurrencyLimiter(4), health=ProviderHealthRegistry())
    for _ in range(2):
        with pytest.raises(LLMProviderError) as exc:
            executor.execute(bad, "test", evidence)
        assert exc.value.code in ("transport_error", "timeout")
    assert breaker.state_of(f"local:{model}") == "open"
    with pytest.raises(LLMProviderError) as exc_open:
        executor.execute(bad, "test", evidence)
    assert exc_open.value.code == "circuit_open"


@pytest.mark.live_llm
@pytest.mark.skipif(not LIVE_ENABLED, reason="Live LLM tests skipped unless QA_RUN_LIVE_LLM=1")
def test_live_ollama_e2e_demo_rag_isolation_abstention_and_numerical(tmp_path: Path, monkeypatch):
    base_url = os.getenv("QA_LLM_BASE_URL", "http://127.0.0.1:11434/v1")
    model = os.getenv("QA_LLM_MODEL", "qwen2.5:3b")
    monkeypatch.setenv("QA_LLM_PROVIDER", "local")
    monkeypatch.setenv("QA_LLM_BASE_URL", base_url)
    monkeypatch.setenv("QA_LLM_MODEL", model)
    monkeypatch.setenv("QA_LLM_LOCAL_TIMEOUT", os.getenv("QA_LLM_LOCAL_TIMEOUT", "120"))
    monkeypatch.setenv("QA_LLM_RETRIES", "1")
    monkeypatch.setenv("QA_LLM_REPAIR_RETRIES", "1")

    demo = seed_demo(tmp_path / "live_demo")
    db_path = Path(demo["database"])
    pdf_bytes = Path(demo["upload_pdf_path"]).read_bytes()
    api = create_app(db_path)

    async def exercise():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api), base_url="http://test") as client:
            tok_a = (
                await client.post("/v1/login", json={"tenant": "AcmeDemo", "username": "admin.demo", "password": "DemoAdminPass2026!"})
            ).json()["access_token"]
            tok_b = (
                await client.post("/v1/login", json={"tenant": "BetaDemo", "username": "beta.admin", "password": "BetaAdminPass2026!"})
            ).json()["access_token"]
            ha = {"Authorization": f"Bearer {tok_a}"}
            hb = {"Authorization": f"Bearer {tok_b}"}

            up = await client.post(
                "/v1/uploads",
                headers=ha | {"X-Filename": "acme-employee-handbook.pdf", "Content-Type": "application/pdf"},
                content=pdf_bytes,
            )
            assert up.status_code == 201 and up.json()["status"] == "indexed"

            # 1. Grounded PDF Q&A with real model
            res_pdf = (
                await client.post(
                    "/v1/ask",
                    headers=ha,
                    json={
                        "question": "What is the annual vacation allowance and what do vacation requests require?",
                        "top_k": 5,
                        "refinement": {"transform": True, "multi_query": True, "rerank": True, "contextual": True, "deduplicate": True, "neighbors": True},
                    },
                )
            ).json()
            assert res_pdf["model"] == model
            assert res_pdf["evidence_status"] == "supported"
            assert not res_pdf["insufficient_evidence"]
            assert "20" in res_pdf["answer"]
            assert len(res_pdf["citations"]) >= 1

            # 2. Numerical arithmetic safeguard with real model
            res_num = (
                await client.post(
                    "/v1/ask",
                    headers=ha,
                    json={"question": "How much training budget remains after expenditure?", "top_k": 5},
                )
            ).json()
            assert res_num["model"] == model
            assert res_num["evidence_status"] == "supported"
            assert "750" in res_num["answer"]

            # 3. Unsupported question abstention
            res_abs = (
                await client.post(
                    "/v1/ask",
                    headers=ha,
                    json={"question": "What is the dental insurance copay?", "top_k": 5},
                )
            ).json()
            assert res_abs["insufficient_evidence"] is True

            # 4. Cross-tenant isolation (AcmeDemo cannot access BetaDemo's Project Helios)
            res_iso = (
                await client.post(
                    "/v1/ask",
                    headers=ha,
                    json={"question": "What is Project Helios reserve?", "top_k": 5},
                )
            ).json()
            assert res_iso["insufficient_evidence"] is True
            assert "80 million" not in res_iso["answer"] and "HLS-404" not in res_iso["answer"]
            beta_search = (await client.post("/v1/search", headers=hb, json={"query": "annual vacation allowance"})).json()
            assert all(row["title"] == "beta-confidential.txt" for row in beta_search)
            beta_ask_acme = (
                await client.post("/v1/ask", headers=hb, json={"question": "What is the annual vacation allowance?", "top_k": 5})
            ).json()
            assert beta_ask_acme["insufficient_evidence"] is True
            assert "20" not in beta_ask_acme["answer"]

    asyncio.run(exercise())
    with connect(db_path) as db:
        acme_id = db.execute("SELECT id FROM tenants WHERE name='AcmeDemo'").fetchone()[0]
    summary = usage_summary(db_path, acme_id)
    assert summary["total_requests"] >= 2
    assert any(m["provider"] == "local" and m["model"] == model for m in summary["by_model"])
