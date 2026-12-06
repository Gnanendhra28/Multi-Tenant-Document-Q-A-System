# Remediation Implementation Report

**Date:** 2026-12-06  
**Scope:** Full Phase 1 audit defect remediation (**DEF-01** through **DEF-07**) plus prior **P1–P5** & **Phase 6A–6C** fixes across security, deployment, CI/CD, API contracts, static typing, evaluation determinism, and Git hygiene.

---

## Defect-by-Defect Implementation Details

### 1. `DEF-01` (`P1` — High): Git Hygiene & Sensitive/Artifact Exclusions
- **Root Cause:** `.gitignore` excluded only `5` patterns (`.venv/`, `__pycache__/`, `.pytest_cache/`, `data/`, `.env`), leaving `.mypy_cache/` (`24 MB`), `.ruff_cache/`, `frontend/node_modules/`, `frontend/.next/`, `frontend/tsconfig.tsbuildinfo`, `.coverage`, `.DS_Store`, `*.sqlite*`, and extra `.env.*` files unignored.
- **Files Changed:** [.gitignore](file:///Users/gnanendhrajoy/Desktop/Multi-Tenant%20Document%20Q&A%20System/.gitignore)
- **Implementation Details:** Added exclusions for Python caches/coverage (`.mypy_cache/`, `.ruff_cache/`, `*.py[cod]`, `.coverage`, `coverage.xml`, `htmlcov/`), Node/Next.js build artifacts (`frontend/node_modules/`, `frontend/.next/`, `frontend/out/`, `frontend/tsconfig.tsbuildinfo`), OS/temp/DB files (`.DS_Store`, `*.sqlite`, `*.sqlite3`, `*.db`, `*.log`, `*.tmp`), and `.env.*` while preserving `!.env.example` and `!.env.production.example`. Verified zero tracked/committed API keys or private keys in repository source.
- **Tests & Outcome:** Verified via `test_gitignore_excludes_caches_artifacts_and_preserves_templates` (`PASSED`) in [test_phase2_hardening.py](file:///Users/gnanendhrajoy/Desktop/Multi-Tenant%20Document%20Q&A%20System/tests/test_phase2_hardening.py).
- **Remaining Limitations:** Git repository initialization (`git init`) is deferred cleanly to Phase 3 per instructions.

### 2. `DEF-02` (`P1` — High): Docker Compose Non-Superuser PostgreSQL Runtime Role
- **Root Cause:** `compose.yaml` defaulted `QA_DB_USER` to `qa` (the `POSTGRES_USER` superuser), which bypasses PostgreSQL `FORCE ROW LEVEL SECURITY` unconditionally, and omitted non-superuser provisioning in `migrate`. `QA_CONTEXTUAL_RETRIEVAL` also defaulted to `0` rather than `1`.
- **Files Changed:** [compose.yaml](file:///Users/gnanendhrajoy/Desktop/Multi-Tenant%20Document%20Q&A%20System/compose.yaml), [app/cli.py](file:///Users/gnanendhrajoy/Desktop/Multi-Tenant%20Document%20Q&A%20System/app/cli.py), [.env.example](file:///Users/gnanendhrajoy/Desktop/Multi-Tenant%20Document%20Q&A%20System/.env.example), [.env.production.example](file:///Users/gnanendhrajoy/Desktop/Multi-Tenant%20Document%20Q&A%20System/.env.production.example), [README.md](file:///Users/gnanendhrajoy/Desktop/Multi-Tenant%20Document%20Q&A%20System/README.md), [PHASE7_SECURITY_AND_OPERATIONS.md](file:///Users/gnanendhrajoy/Desktop/Multi-Tenant%20Document%20Q&A%20System/docs/PHASE7_SECURITY_AND_OPERATIONS.md)
- **Implementation Details:**
  - Added `ensure_pg_runtime_role()` and `python -m app.cli ensure-runtime-role` in [app/cli.py](file:///Users/gnanendhrajoy/Desktop/Multi-Tenant%20Document%20Q&A%20System/app/cli.py), idempotently creating/updating a `NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS INHERIT` login role (`qa_app` default) inheriting `qa_runtime_role` via `psycopg.sql` safe identifier quoting, rejecting privileged names (`qa`, `postgres`, `root`, `superuser`, `qa_migrator`, `qa_runtime_role`).
  - Updated `compose.yaml` so `migrate` runs `alembic upgrade head && python -m app.cli ensure-runtime-role` using `POSTGRES_PASSWORD`, while `x-app` (`api`, `worker`) connects strictly as `${QA_DB_USER:-qa_app}` with separate `${QA_DB_PASSWORD}` and never receives `POSTGRES_PASSWORD`. Aligned `QA_CONTEXTUAL_RETRIEVAL: ${QA_CONTEXTUAL_RETRIEVAL:-1}`.
- **Tests & Outcome:**
  - `test_compose_uses_restricted_runtime_role_and_separates_superuser_password`: `PASSED`
  - `test_ensure_pg_runtime_role_rejects_privileged_or_invalid_roles`: `PASSED`
  - `test_postgres_compose_runtime_role_provisioning_and_rls_enforcement`: `PASSED` (verified `rolsuper=False`, `rolbypassrls=False`, non-ownership of tenant tables, fail-closed unset context, cross-tenant `InsufficientPrivilege`, transaction reset, API & worker execution under `qa_app`).
  - `docker compose config --quiet` (with test env vars): `COMPOSE_OK` (`exit 0`).
- **Remaining Limitations:** Live multi-container `docker compose up --build` remains unexecuted because Docker Engine daemon (`docker.sock`) is not running locally.

### 3. `DEF-03` (`P2` — Medium): CORS Allowed Methods & Preflight Hardening
- **Root Cause:** `CORSMiddleware` in [app/main.py](file:///Users/gnanendhrajoy/Desktop/Multi-Tenant%20Document%20Q&A%20System/app/main.py) restricted `allow_methods` to `["GET", "POST"]`, blocking cross-origin preflight requests for `DELETE`, `PATCH`, and `OPTIONS`.
- **Files Changed:** [app/main.py](file:///Users/gnanendhrajoy/Desktop/Multi-Tenant%20Document%20Q&A%20System/app/main.py)
- **Implementation Details:** Updated `CORSMiddleware` to strip configured `QA_CORS_ORIGINS`, keep explicit origin allowlisting with `allow_credentials=False`, and allow `["GET", "POST", "PATCH", "DELETE", "OPTIONS"]` with headers `["Authorization", "Content-Type", "X-Filename"]`.
- **Tests & Outcome:** `test_cors_supports_required_methods_and_blocks_untrusted_origins` (`PASSED`): verified `200` preflight and actual headers for `POST`/`PATCH`/`DELETE` on trusted origins and `400` preflight rejection / omitted CORS headers on untrusted origins.
- **Remaining Limitations:** Wildcard `*` remains rejected when `QA_ENV=production` (`app/settings.py:91-92`).

### 4. `DEF-04` (`P2` — Medium): Reproducible CI With PostgreSQL & Redis Services
- **Root Cause:** `.github/workflows/ci.yml` installed unpinned packages and lacked PostgreSQL binaries (`initdb`, `pg_ctl`, `psql`) and Redis service containers, silently skipping RLS, Alembic rollback, and Redis integration suites in CI.
- **Files Changed:** [.github/workflows/ci.yml](file:///Users/gnanendhrajoy/Desktop/Multi-Tenant%20Document%20Q&A%20System/.github/workflows/ci.yml)
- **Implementation Details:** Configured `requirements-dev.lock` dependency installation (`pip install -r requirements-dev.lock && pip install --no-deps -e .`), installed PostgreSQL server + `redis-tools` with PostgreSQL binary dir appended to `$GITHUB_PATH`, added a Redis 7 health-checked service container, set `QA_TEST_REDIS_URL=redis://127.0.0.1:6379/0`, and configured `ruff`, `mypy`, `alembic heads`, full `pytest`, explicit `test_postgres_security.py` + `test_remediation.py`, all `5` offline evaluations, and frontend checks + build.
- **Tests & Outcome:** Validated locally by executing the identical backend commands (`ruff`, `mypy`, `alembic heads`, `pytest` with `QA_TEST_REDIS_URL=redis://127.0.0.1:6379/0`, `5` eval scripts) and frontend commands (`lint`, `typecheck`, `test`, `build`) — all exited `0`.
- **Remaining Limitations:** GitHub Actions runner itself executes only when pushed to GitHub.

### 5. `DEF-05` (`P3` — Low): Deterministic Evaluation Identifiers (`typo_eval.py`)
- **Root Cause:** [evaluation/typo_eval.py](file:///Users/gnanendhrajoy/Desktop/Multi-Tenant%20Document%20Q&A%20System/evaluation/typo_eval.py) used `uuid4()` for tenant and document IDs, causing occasional tie-break variance (`0.9583` vs `1.0`) when zero-overlap baseline queries tied at `0.0`.
- **Files Changed:** [evaluation/typo_eval.py](file:///Users/gnanendhrajoy/Desktop/Multi-Tenant%20Document%20Q&A%20System/evaluation/typo_eval.py)
- **Implementation Details:** Replaced `uuid4()` with deterministic `uuid5(NAMESPACE_URL, ...)` identifiers for the evaluation tenant and documents, yielding reproducible `passage.id` values without altering BM25, embeddings, or ranking logic.
- **Tests & Outcome:** `test_typo_eval_produces_identical_metrics_across_runs` (`PASSED`) + CLI comparison confirmed identical metrics across repeated runs (`before recall@5=0.9167` → `after recall@5=1.0`, `mrr=1.0`).
- **Remaining Limitations:** Latency (`*_ms`) naturally varies per run.

### 6. `DEF-06` (`P3` — Low): Canonical Ingestion on Legacy `POST /v1/documents`
- **Root Cause:** Legacy `POST /v1/documents` in [app/main.py](file:///Users/gnanendhrajoy/Desktop/Multi-Tenant%20Document%20Q&A%20System/app/main.py) inserted directly into `documents` and `chunks` without indexing into `passages` or `postings`, leaving uploaded documents unsearchable unless `/v1/documents/{doc}/index` was called separately.
- **Files Changed:** [app/api.py](file:///Users/gnanendhrajoy/Desktop/Multi-Tenant%20Document%20Q&A%20System/app/api.py), [app/main.py](file:///Users/gnanendhrajoy/Desktop/Multi-Tenant%20Document%20Q&A%20System/app/main.py)
- **Implementation Details:** Returned `ingest` service from `install()` ([app/api.py](file:///Users/gnanendhrajoy/Desktop/Multi-Tenant%20Document%20Q&A%20System/app/api.py)) and routed `POST /v1/documents` through `ingest_service.persist(...)` using deterministic SHA-256 `uuid5(UUID(tenant_id), fingerprint)` while preserving the `{"id", "title"}` response schema, `201` status, and existing `POST /v1/documents/{doc}/index` endpoint. Duplicate submissions return `409 DUPLICATE_DOCUMENT` and failed embeddings roll back atomically before DB writes.
- **Tests & Outcome:** `test_post_v1_documents_indexes_passages_prevents_duplicates_and_rolls_back` (`PASSED`), plus `tests/test_phase1.py`, `tests/test_operations.py`, `tests/test_auth_security.py` (`21 passed`).
- **Remaining Limitations:** Duplicate `POST /v1/documents` text in the same tenant now enforces `409` deduplication consistently with `/v1/uploads`.

### 7. `DEF-07` (`P3` — Low) + Configuration Reconciliation & Prior P1–P6 Fixes
- **Root Cause:** `pyproject.toml` `[tool.mypy].files` checked `18` of `29` `app/*.py` modules; `app/events.py` lacked a type annotation on `correlation`; `.env*`, `README.md`, and `docs/PHASE7_SECURITY_AND_OPERATIONS.md` needed explicit documentation of `Settings()` `0.0` default vs `.env`/production `0.45` calibrated `QA_CONFIDENCE_THRESHOLD` and separate `QA_DB_PASSWORD`.
- **Files Changed:** [pyproject.toml](file:///Users/gnanendhrajoy/Desktop/Multi-Tenant%20Document%20Q&A%20System/pyproject.toml), [app/events.py](file:///Users/gnanendhrajoy/Desktop/Multi-Tenant%20Document%20Q&A%20System/app/events.py), [.env.example](file:///Users/gnanendhrajoy/Desktop/Multi-Tenant%20Document%20Q&A%20System/.env.example), [.env.production.example](file:///Users/gnanendhrajoy/Desktop/Multi-Tenant%20Document%20Q&A%20System/.env.production.example), [README.md](file:///Users/gnanendhrajoy/Desktop/Multi-Tenant%20Document%20Q&A%20System/README.md), [PHASE7_SECURITY_AND_OPERATIONS.md](file:///Users/gnanendhrajoy/Desktop/Multi-Tenant%20Document%20Q&A%20System/docs/PHASE7_SECURITY_AND_OPERATIONS.md).
- **Previously Implemented & Re-Verified Fixes Retained:** P1 monotonic `corpus_version` ([010_corpus_version.sql](file:///Users/gnanendhrajoy/Desktop/Multi-Tenant%20Document%20Q&A%20System/app/migrations/010_corpus_version.sql), [0010_corpus_version.py](file:///Users/gnanendhrajoy/Desktop/Multi-Tenant%20Document%20Q&A%20System/migrations/versions/0010_corpus_version.py), [app/db.py](file:///Users/gnanendhrajoy/Desktop/Multi-Tenant%20Document%20Q&A%20System/app/db.py), [app/usage_accounting.py](file:///Users/gnanendhrajoy/Desktop/Multi-Tenant%20Document%20Q&A%20System/app/usage_accounting.py), [app/infrastructure.py](file:///Users/gnanendhrajoy/Desktop/Multi-Tenant%20Document%20Q&A%20System/app/infrastructure.py)), P2 `fetch_neighbors()` (`last_neighbor_hits`), P3 `has_searchable_tokens()` query validation, P4 legacy eval fixes (`evaluation/run.py`, `evaluation/quality.py`), P6A compound ID tokenization, P6B `_best_citation_indices()`, and P6C frontend ESLint + standalone start script fixes.
- **Tests & Outcome:** `.venv/bin/mypy` now checks **`29/29`** (`100%`) modules in `app/` with `Success: no issues found in 29 source files`.
