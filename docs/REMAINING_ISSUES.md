# Remaining Issues & Known Operational Boundaries

**Date:** 2026-12-06  
**Post-Phase-2 Status:** `142 passed, 2 skipped` (`tests/test_live_llm.py` passes `2/2` when run with `QA_RUN_LIVE_LLM=1`), `10/10` `tests/test_remediation.py` with live Redis (`PONG`), `7/7` `tests/test_phase2_hardening.py` (restricted `qa_app` PG role, CORS, deterministic `typo_eval`, canonical `POST /v1/documents`), `29/29` (`100%`) `app/` modules clean under `mypy`, `0` Ruff errors, `0` frontend lint errors/warnings, `20/20` Vitest passing, `next build` clean.

---

## 1. Environment-Blocked Runtime Execution (Not Run Locally)
1. **Docker Compose Multi-Container Runtime (`BLOCKED`):**
   - `compose.yaml` syntax passes `docker compose config --quiet` and restricted PG role `qa_app` + RLS was verified against local PostgreSQL 16 (`test_postgres_compose_runtime_role_provisioning_and_rls_enforcement`), while live `docker compose up --build` execution could not run because the local Docker daemon socket is stopped.
2. **Hosted OpenAI Evaluation Track (`BLOCKED`):**
   - `evaluation.phase6_eval --tracks openai` was not executed (`OPENAI_API_KEY` unset; offline mock + live local Ollama `qwen2.5:3b` verified cleanly).
3. **Manual Browser UI Verification (`PENDING DEVELOPER`):**
   - Frontend component/BFF behavior passed `20/20` Vitest (mocked `apiClient`) and live HTTP `200` checks; interactive browser testing is intentionally left to the developer.

---

## 2. Configuration & Minor Non-Blocking Notes
1. **`QA_CONFIDENCE_THRESHOLD` Behavior Across Contexts (Reconciled):**
   - `Settings.confidence_threshold` class default and `.env.example` are `0.0` (so test suites using `mock` LLMs without `.env` keep backward-compatible scoring).
   - Active `.env` and `.env.production.example` configure `QA_CONFIDENCE_THRESHOLD=0.45` (`CALIBRATED_PRODUCTION_CONFIDENCE_THRESHOLD`), and `validate_runtime_environment()` requires `> 0.0` in `QA_ENV=production`.
2. **Post-Hoc Citation Attachment Heuristic (Low):**
   - `_best_citation_indices()` (`app/answering.py`) attaches up to 2 verified `[N]` source markers per blended sentence via lexical/numeric overlap rather than LLM-emitted per-claim provenance arrays.
3. **Small Local LLM Boundary (`qwen2.5:3b`) & Untyped Body Warnings (Low):**
   - Quantized 3B models remain less capable than hosted frontier models on multi-paragraph synthesis.
   - `mypy` checks all `29/29` `app/*.py` files cleanly with repository config, emitting standard `[annotation-unchecked]` notes inside untyped FastAPI route inner functions (`--check-untyped-defs` kept optional so existing stable handlers are not invasively rewritten).
4. **No OCR for Image-Only Scanned PDFs & SQLite Dev Mode:**
   - Scanned PDFs with no extractable text return HTTP `422` (`EMPTY_EXTRACTION`). Local SQLite dev mode enforces tenant scoping in SQL (`WHERE tenant_id = ?`), while PostgreSQL enforces DB-native `FORCE ROW LEVEL SECURITY` under non-superuser `qa_app`.
5. **Git Initialization Pending Phase 3:**
   - `.gitignore` now excludes all caches, build outputs, node modules, SQLite files, and secrets (`.env`, `.env.*` keeping templates), and Git remains uninitialized per Phase 2 instructions until Phase 3 approval.
