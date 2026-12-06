# Remediation Test & Verification Report

**Date:** 2026-12-06  
**Verification Policy:** All counts and outcomes below reflect commands executed directly after final code edits. Unexecuted external services (`Docker Compose` container startup, hosted `OpenAI`, manual browser UI) are reported accurately as not run / blocked.

---

## 1. Independent Verification Matrix

| Check | Exact Command | Outcome | Observed Result |
|---|---|---|---|
| **Redis Daemon Health** | `redis-cli ping` | **PASSED** (`exit 0`) | `PONG` (`/opt/homebrew/bin/redis-server` & `redis-cli` running locally) |
| **Static Lint** | `.venv/bin/ruff check app/ evaluation/ tests/` | **PASSED** (`exit 0`) | `All checks passed!` (`0` errors) |
| **Static Type Check (`100%` of `app/`)** | `.venv/bin/mypy` | **PASSED** (`exit 0`) | `Success: no issues found in 29 source files` |
| **Phase 2 Hardening Suite** | `.venv/bin/pytest tests/test_phase2_hardening.py -v` | **PASSED** (`exit 0`) | **`7 passed`** (`DEF-01`, `DEF-02` PG restricted `qa_app` role, `DEF-03` CORS, `DEF-05`, `DEF-06`) |
| **Remediation & Real Redis Suite** | `QA_TEST_REDIS_URL="redis://127.0.0.1:6379/0" .venv/bin/pytest tests/test_remediation.py -v` | **PASSED** (`exit 0`) | **`10 passed`** (includes `test_real_redis_integration_roundtrip` and PG Alembic `0001 -> head -> 0008 -> head`) |
| **Full Backend Suite (with Live PG + Live Redis)** | `QA_TEST_REDIS_URL="redis://127.0.0.1:6379/0" .venv/bin/pytest -rs -q` | **PASSED** (`exit 0`) | **`142 passed, 2 skipped`** (`21.84s`; only `tests/test_live_llm.py` skipped when `QA_RUN_LIVE_LLM` unset) |
| **Live Ollama LLM Integration** | `QA_RUN_LIVE_LLM=1 .venv/bin/pytest tests/test_live_llm.py -v` | **PASSED** (`exit 0`) | **`2 passed`** (`26.00s`, model `qwen2.5:3b`) |
| **Alembic Head Verification** | `.venv/bin/alembic heads` | **PASSED** (`exit 0`) | `0010_corpus_version (head)` |
| **Docker Compose Config Validation** | `POSTGRES_PASSWORD="p1" QA_DB_PASSWORD="p2" docker compose config --quiet` | **PASSED** (`exit 0`) | `COMPOSE_OK` |
| **Evaluation: Retrieval (`run.py`)** | `.venv/bin/python -m evaluation.run --k 3` | **PASSED** (`exit 0`) | `dense` & `hybrid`: `recall=1.0`, `mrr=1.0`, `hit_rate=1.0`; `bm25`: `recall=0.7917`, `mrr=0.8333` |
| **Evaluation: Quality Modes** | `.venv/bin/python -m evaluation.quality dense bm25 hybrid transform neighbors` | **PASSED** (`exit 0`) | All `5` modes exit `0` (`transform`: `hit_rate=1.0`, `mrr=1.0`, `ndcg=0.9911`, `correct=0.9167`) |
| **Evaluation: Typo Tolerance (Deterministic)** | `.venv/bin/python -m evaluation.typo_eval` | **PASSED** (`exit 0`) | `27` cases: `before recall@5=0.9167, mrr=0.8993` → `after recall@5=1.0, mrr=1.0, ndcg@10=1.0, false_correction_rate=0.0` (identical across runs) |
| **Evaluation: 3-Company E2E** | `.venv/bin/python -m evaluation.three_company_eval` | **PASSED** (`exit 0`) | `9/9` docs indexed; `before -> after`: `mrr 0.9222 -> 0.9667`, `grounded_answer_accuracy 0.8 -> 1.0`, `faithfulness 0.9524 -> 1.0`, `false_abstention_rate 0.1333 -> 0.0` |
| **Evaluation: Phase 6 (Mock)** | `.venv/bin/python -m evaluation.phase6_eval --tracks mock` | **PASSED** (`exit 0`) | `27` cases, `0` errors: `answer_correctness=1.0`, `faithfulness=1.0`, `citation_correctness=1.0`, `citation_precision=0.9691`, `recall_at_k=1.0` |
| **Frontend Lint, TypeScript, Unit Tests & Build** | `cd frontend && npm run lint && npm run typecheck && npm test && npm run build` | **PASSED** (`exit 0`) | `0` ESLint errors/warnings, `tsc --noEmit` clean, `20 passed` Vitest (`mocked apiClient`), `25/25` routes built cleanly |
| **Live Local Daemon Health** | `curl -s -o /dev/null -w "%{http_code}"` | **PASSED** (`200`) | HTTP `200` on `127.0.0.1:8000/health` and `127.0.0.1:3000/{health,documents,ask,dashboard}` |

---

## 2. Not Executed / Blocked Boundaries

| Item | Status | Explanation |
|---|---|---|
| Full `docker compose up --build` multi-container runtime | **BLOCKED / NOT EXECUTED** | Docker Engine daemon (`unix:///Users/gnanendhrajoy/.docker/run/docker.sock`) is not running locally (`COMPOSE_CONFIG_VALID` verified via `docker compose config --quiet`). |
| Hosted OpenAI track (`evaluation.phase6_eval --tracks openai`) | **SKIPPED / BLOCKED** | `OPENAI_API_KEY` not present (no paid external LLM API required/used). |
| Manual Browser UI E2E | **NOT EXECUTED** | Browser automation prohibited by engineering policy; developer will verify browser UI manually. |
