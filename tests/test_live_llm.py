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
def test_live_ollama_e2e_demo_rag_isolation_abstention_and_numerical(pg_db, tmp_path: Path, monkeypatch):
    base_url = os.getenv("QA_LLM_BASE_URL", "http://127.0.0.1:11434/v1")
    model = os.getenv("QA_LLM_MODEL", "qwen2.5:3b")
    monkeypatch.setenv("QA_OLLAMA_URL", os.getenv("QA_OLLAMA_URL", "http://127.0.0.1:11434"))
    monkeypatch.setenv("QA_LLM_PROVIDER", "local")
    monkeypatch.setenv("QA_LLM_BASE_URL", base_url)
    monkeypatch.setenv("QA_LLM_MODEL", model)
    monkeypatch.setenv("QA_LLM_LOCAL_TIMEOUT", os.getenv("QA_LLM_LOCAL_TIMEOUT", "120"))
    monkeypatch.setenv("QA_LLM_RETRIES", "1")
    monkeypatch.setenv("QA_LLM_REPAIR_RETRIES", "1")

    demo = seed_demo(tmp_path / "live_demo", database_url=pg_db.migrator_url, runtime_url=pg_db.url)
    pdf_bytes = Path(demo["upload_pdf_path"]).read_bytes()
    api = create_app(pg_db.url)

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
    with connect(pg_db.migrator_url) as db:
        acme_id = db.execute("SELECT id FROM tenants WHERE name='AcmeDemo'").fetchone()[0]
    summary = usage_summary(pg_db.url, acme_id)
    assert summary["total_requests"] >= 2
    assert any(m["provider"] == "local" and m["model"] == model for m in summary["by_model"])


@pytest.mark.live_llm
@pytest.mark.skipif(not LIVE_ENABLED, reason="Live LLM tests skipped unless QA_RUN_LIVE_LLM=1")
def test_live_ollama_nomic_embed_retrieval_migration_and_rag(pg_db, monkeypatch):
    import math
    from sqlalchemy import select
    from app.answering import RAGOrchestrator
    from app.embeddings import OllamaEncoder, embed_batches, verify_embedding_dimension
    from app.extraction import PipelineError
    from app.ingestion import Ingestion
    from app.models import Passage
    from app.retrieval import PgVectorIndex, Retrieval
    from app.settings import Settings

    ollama_url = os.getenv("QA_OLLAMA_URL", "http://127.0.0.1:11434")
    llm_base_url = os.getenv("QA_LLM_BASE_URL", "http://127.0.0.1:11434/v1")
    llm_model = os.getenv("QA_LLM_MODEL", "qwen2.5:3b")

    tags_resp = httpx.get(f"{ollama_url.rstrip('/')}/api/tags", timeout=5.0)
    assert tags_resp.status_code == 200
    installed_names = [m.get("name", "") for m in tags_resp.json().get("models", [])]
    assert any(name.startswith("nomic-embed-text") for name in installed_names), (
        f"Expected nomic-embed-text in {installed_names}"
    )

    monkeypatch.setenv("QA_LLM_PROVIDER", "local")
    monkeypatch.setenv("QA_LLM_BASE_URL", llm_base_url)
    monkeypatch.setenv("QA_LLM_MODEL", llm_model)
    monkeypatch.setenv("QA_LLM_LOCAL_TIMEOUT", os.getenv("QA_LLM_LOCAL_TIMEOUT", "120"))
    monkeypatch.setenv("QA_LLM_RETRIES", "1")
    monkeypatch.setenv("QA_LLM_REPAIR_RETRIES", "1")

    emb_settings = Settings(
        provider="ollama",
        model="nomic-embed-text",
        ollama_url=ollama_url,
        dimension=768,
        batch_size=16,
        timeout=20.0,
        retries=1,
        contextual_retrieval=True,
        confidence_threshold=0.45,
    )
    ollama_enc = OllamaEncoder(emb_settings)
    assert ollama_enc.identity == "ollama:nomic-embed-text:768"
    assert verify_embedding_dimension(ollama_enc, emb_settings) == 768

    # 1. Live dimension + L2 normalization + semantic similarity sanity
    live_vecs = embed_batches(
        ollama_enc,
        emb_settings,
        [
            "Paid time off and annual vacation allowance policy",
            "How many holidays do employees get per year?",
            "Corporate firewall TLS certificate rotation schedule",
        ],
    )
    assert len(live_vecs) == 3
    assert all(len(v) == 768 for v in live_vecs)
    assert all(math.hypot(*v) == pytest.approx(1.0, rel=1e-5) for v in live_vecs)
    sim_related = sum(a * b for a, b in zip(live_vecs[0], live_vecs[1]))
    sim_unrelated = sum(a * b for a, b in zip(live_vecs[0], live_vecs[2]))
    assert sim_related > sim_unrelated

    # Unreachable Ollama must fail with actionable PipelineError (never silent fallback)
    bad_settings = Settings(provider="ollama", model="nomic-embed-text", ollama_url="http://127.0.0.1:1", dimension=768, timeout=1.0, retries=0)
    with pytest.raises(PipelineError) as exc_unreach:
        embed_batches(OllamaEncoder(bad_settings), bad_settings, ["probe"])
    assert exc_unreach.value.status == 503

    # 2. Seed existing docs with Ollama + pgvector and verify safe force re-embedding
    migrate(pg_db.migrator_url)
    create_tenant(pg_db.migrator_url, "AcmeLive")
    create_tenant(pg_db.migrator_url, "NorthstarLive")
    with connect(pg_db.migrator_url) as db:
        t_acme = str(db.execute("SELECT id FROM tenants WHERE name='AcmeLive'").fetchone()[0])
        t_north = str(db.execute("SELECT id FROM tenants WHERE name='NorthstarLive'").fetchone()[0])

    ollama_ing = Ingestion(pg_db.url, ollama_enc, emb_settings, PgVectorIndex(emb_settings.dimension))
    doc_hr = ollama_ing.upload(
        t_acme,
        "acme-hr-handbook.txt",
        "text/plain",
        b"Employee EMP_102 leads platform onboarding. Standard annual vacation allowance is 22 paid days.",
    )["document_id"]
    doc_temp = ollama_ing.upload(
        t_acme,
        "acme-temp-notice.txt",
        "text/plain",
        b"Temporary shuttle bus bay ZETA-999 departs at 18:00.",
    )["document_id"]
    doc_north = ollama_ing.upload(
        t_north,
        "northstar-ops.txt",
        "text/plain",
        b"Incident ticket NA-0001 requires dual-control database signoff.",
    )["document_id"]

    with connect(pg_db.url, tenant_id=t_acme) as db:
        pre_passages = db.execute(
            "SELECT tenant_id, document_id, id, page, start_offset, end_offset, content FROM passages ORDER BY tenant_id, document_id, position"
        ).fetchall()
        pre_snapshot_acme = [tuple(r) for r in pre_passages]

    for tid, did in ((t_acme, doc_hr), (t_acme, doc_temp), (t_north, doc_north)):
        assert ollama_ing.reembed_document(tid, did, force=True)["status"] == "reembedded"

    with connect(pg_db.url, tenant_id=t_acme) as db:
        post_passages = db.execute(
            "SELECT tenant_id, document_id, id, page, start_offset, end_offset, content FROM passages ORDER BY tenant_id, document_id, position"
        ).fetchall()
        assert [tuple(r) for r in post_passages] == pre_snapshot_acme
        orm_rows = db.orm.execute(select(Passage)).scalars().all()
        for r in orm_rows:
            assert len(r.vector) == 768
            assert math.hypot(*r.vector) == pytest.approx(1.0, rel=1e-4)
        assert set(r[0] for r in db.execute("SELECT DISTINCT model FROM ingestion").fetchall()) == {
            "ollama:nomic-embed-text:768"
        }

    # 3. Dense, BM25, Hybrid+RRF+Rerank, exact identifiers, tenant isolation, RAG citations & deletion
    retrieval = Retrieval(pg_db.url, ollama_enc, emb_settings, PgVectorIndex(emb_settings.dimension))
    dense_hits = retrieval.search(t_acme, "paid time off holidays per year", method="dense", k=3)
    assert any(h["document_id"] == doc_hr for h in dense_hits)
    bm25_id = retrieval.search(t_acme, "EMP_102", method="bm25", k=3)
    assert [h["document_id"] for h in bm25_id] == [doc_hr]
    hyb_id = retrieval.search(t_north, "NA-0001", method="hybrid", k=3)
    assert [h["document_id"] for h in hyb_id] == [doc_north]
    assert retrieval.search(t_acme, "NA-0001", method="bm25", k=3) == []
    assert all(h["document_id"] != doc_north for h in retrieval.search(t_acme, "NA-0001", method="hybrid", k=3))

    rag = RAGOrchestrator(retrieval, provider_from_environment())
    ans = rag.ask(t_acme, "How many paid vacation days are included in the handbook?", top_k=3)
    assert not ans.insufficient_evidence
    assert "22" in ans.answer
    assert any(c.document_id == doc_hr for c in ans.citations)

    cross_ans = rag.ask(t_acme, "What is incident ticket NA-0001?", top_k=3)
    assert cross_ans.insufficient_evidence is True
    assert "dual-control" not in cross_ans.answer

    # Deletion removes chunks & postings cleanly from retrieval
    with connect(pg_db.url, tenant_id=t_acme) as db:
        db.execute("DELETE FROM documents WHERE tenant_id=? AND id=?", (t_acme, doc_temp))
    assert retrieval.search(t_acme, "ZETA-999", method="bm25", k=3) == []
    assert all(h["document_id"] != doc_temp for h in retrieval.search(t_acme, "ZETA-999", method="hybrid", k=5))
