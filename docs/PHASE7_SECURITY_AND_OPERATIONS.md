# Phase 7 — Security Threat Model, PostgreSQL Hardening, Backup/DR & Operational Runbooks

## 1. Security Threat Model

### Assets
1. **Tenant Documents, Passages, Postings & Embeddings**: Plaintext extracted document text, bytea/blob vectors, BM25 term postings (`documents`, `chunks`, `ingestion`, `passages`, `postings`).
2. **Authentication Credentials & Sessions**: Tenant API key SHA-256 digests (`tenants.key_hash`), Argon2id user password hashes (`accounts.password_hash`), opaque 1-hour session token digests (`sessions.digest`).
3. **LLM Inference Usage & Provider Keys**: `OPENAI_API_KEY` / `QA_LLM_API_KEY` environment secrets and per-tenant `llm_usage` records.
4. **Ingestion Queue Payloads**: Raw uploaded document bytes stored temporarily in `jobs.payload` until terminal completion/failure.

### Trust Boundaries
1. **Untrusted Client -> FastAPI Ingress (`RequestLimits` + `TrustedHostMiddleware` + `CORSMiddleware` + `install_auth`)**: Enforces body size caps before reading bodies, bearer token digest lookup, Argon2id verification, RBAC (`admin`/`member`/`reader`), and Redis fixed-window rate limits.
2. **API / Worker -> PostgreSQL (`qa_app` / `qa_runtime_role`)**: Restricted non-superuser runtime role constrained by `FORCE ROW LEVEL SECURITY` (`app.tenant_id` transaction-local context via `SET LOCAL`) and narrow `SECURITY DEFINER` lookup functions (`qa_auth_session`, `qa_auth_login`, `qa_claim_job`).
3. **Untrusted Document Content -> PDF Subprocess & LLM Prompt (`IsolatedPdfText`, `OpenAICompatibleProvider`, `CitationValidator`)**: PDF parsing runs in an isolated subprocess with a 20s timeout; retrieved text is treated strictly as quoted untrusted data, filtered against instruction-injection patterns, and citations are validated against DB records before exposure.
4. **Application -> Redis**: Stores only disposable rate-limit counters and `corpus_version`-versioned aggregate count cache keys (`qa:usage:{tenant}:{corpus_ver}:{docs}:{indexes}` / `qa:ask:{tenant}:{corpus_ver}:...`), never document text, prompts, or answers.

### Attack Surfaces, Scenarios, Mitigations & Residual Risks

| Attack Surface | Threat Scenario | Existing Mitigations | Residual Risk |
| --- | --- | --- | --- |
| Document / Search / Ask API | Cross-tenant BOLA via spoofed `document_id`, `tenant_id`, or `job_id` | `extra="forbid"` schemas, bearer-derived `tenant_id`, composite FK `(tenant_id, id)`, PostgreSQL `FORCE ROW LEVEL SECURITY`, uniform `404` on foreign/missing IDs | Direct database superuser access bypasses application policy (`qa_migrator` must stay offline from runtime). |
| Account & Auth | Credential stuffing, privilege escalation (`member`/`reader` calling `/v1/users` or `/v1/usage/llm`) | Argon2id hashing, dummy hash check on unknown user, Redis login rate limiting, 1-hr opaque sessions, route RBAC | Without TLS at ingress, bearer tokens on the wire are vulnerable; production requires TLS termination. |
| PDF & Text Upload | Path traversal, zip/parser bombs, scanned PDFs, oversized payloads | `RequestLimits` streaming byte cap, MIME+extension matching, `IsolatedPdfText` 20s timeout, 250-page & 500k-char caps | On macOS/non-Linux hosts, subprocess RLIMIT address-space cap is not enforced; scanned PDFs without OCR text are rejected `422`. |
| RAG / LLM Pipeline | Prompt injection in docs/queries/history, citation fabrication, numeric hallucination | `INSTRUCTION` regex filter, `QueryTransformer` history guard, `CitationValidator` DB verification, `GroundednessEvaluator`, deterministic `app/numerical.py` | Sophisticated semantic/paraphrased prompt injections not matching explicit patterns rely on the LLM obeying system boundaries and verbatim sentence checks. |
| External LLM Provider | Retry storms, stalled sockets, leaked API keys, runaway token cost | `CircuitBreaker`, `ConcurrencyLimiter`, `401`/`400` non-retry classification, jittered backoff, log key redaction, `QA_MODEL_PRICING_JSON` accounting | Without an active external `OPENAI_API_KEY`, live provider behavior is validated only against mocked transports. |

---

## 2. OWASP API Security Top 10 & LLM Top 10 Assessment

*Note: This is an engineering assessment and automated test verification, not a formal third-party OWASP certification.*

| Category | Status | Evidence |
| --- | --- | --- |
| **API1: Broken Object Level Authorization** | Verified | `test_api_isolation`, `test_owasp_api_and_llm_security_adversarial`, PostgreSQL RLS `test_postgres_security.py` |
| **API2: Broken Authentication** | Verified | `test_accounts_worker_and_isolation` (Argon2id, 401 on wrong/tampered/expired/logged-out tokens) |
| **API3 / API5: Broken Object/Function Level Auth** | Verified | `member`/`reader` blocked (`403`) on `/v1/users`, `/v1/usage`, `/v1/usage/llm`, `/v1/llm/health`; `reader` blocked on writes |
| **API4: Unrestricted Resource Consumption** | Verified | Streamed body cap (`413`), `k <= 50`, `candidates <= 200`, `top_k <= 10`, Redis rate limiting, `ConcurrencyLimiter` |
| **API8: Security Misconfiguration** | Verified | `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, `Cache-Control: no-store`, `extra="forbid"`, Compose `cap_drop: [ALL]` |
| **API8/API10 & Injection** | Verified | Parameterized SQL (`?`/`%s`), filename traversal check (`422`), `test_owasp_api_and_llm_security_adversarial` |
| **LLM01: Prompt Injection** | Verified | Source doc, query, and conversation-history injections blocked/stripped in `test_phase5.py`, `test_phase7_security.py` |
| **LLM02 / LLM05: Insecure Output / Supply Chain** | Verified | Strict `StructuredOutputValidator`, `CitationValidator` DB check, `local_files_only=True` on HF models |
| **LLM04: Unbounded Consumption** | Verified | Context token budget (`80.17%` compression), `max_output_tokens`, `CircuitBreaker`, `ConcurrencyLimiter`, `llm_usage` |
| **LLM06: Sensitive Information Disclosure** | Verified | Secrets, passwords, prompts, and doc contents omitted/redacted from logs, errors, and `llm_usage` |
| **LLM07 / LLM08: Excessive Agency / Output Manipulation** | Verified | LLM has zero tools/SQL access; `GroundednessEvaluator` & `app/numerical.py` reject fabricated numbers |

---

## 3. PostgreSQL Security & RLS Model

1. **Row-Level Security (`0005_rls_hardening.py`)**: `ENABLE ROW LEVEL SECURITY` and `FORCE ROW LEVEL SECURITY` are enforced on all 9 tenant-owned tables (`documents`, `chunks`, `ingestion`, `passages`, `postings`, `accounts`, `sessions`, `jobs`, `llm_usage`) using:
   ```sql
   USING (tenant_id = NULLIF(current_setting('app.tenant_id', true), ''))
   WITH CHECK (tenant_id = NULLIF(current_setting('app.tenant_id', true), ''))
   ```
2. **Transaction-Local Pooling Safety (`app/postgres.py`)**: Every PostgreSQL transaction executes `SELECT set_config('app.tenant_id', %s, true)` (`is_local=true`, resetting to `''` when `tenant_id` is `None`). Commit or rollback automatically clears `app.tenant_id` before returning the connection to the SQLAlchemy pool (`pool_size=5, max_overflow=5`).
3. **Privileged vs. Runtime Role Separation**:
   - Schema migrations (`alembic upgrade head`) run under the schema owner (`qa` / `qa_migrator`).
   - API and worker processes should run under a restricted runtime login role provisioned in `qa_runtime_role` (`NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS INHERIT`):
     ```sql
     CREATE ROLE qa_app LOGIN PASSWORD '<strong-secret>'
       NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS INHERIT IN ROLE qa_runtime_role;
     ```
   - Pre-tenant auth (`qa_auth_session`, `qa_auth_login`) and worker job claiming (`qa_claim_job`) execute via narrow `SECURITY DEFINER` functions with `SET search_path = pg_catalog, public`.

---

## 4. Backup, Restore & Disaster Recovery

- **RPO / RTO Assumptions** (single-region PostgreSQL + disposable Redis):
  - **RPO**: Equal to backup interval (e.g., 15–60 minutes with scheduled WAL archiving, or 24h with daily `pg_dump`). Redis contains only disposable rate-limit windows and cache counts (0 data loss impact on restart).
  - **RTO**: Under 15 minutes for small-to-medium datasets using `pg_restore` into a clean PostgreSQL 16 instance, followed by `alembic upgrade head` (no re-embedding needed because `passages.vector` and `postings` are stored inside PostgreSQL!).
- **Verified Backup & Restore Procedure**:
  ```sh
  # 1. Create custom-format logical backup (store encrypted off-host)
  pg_dump -h <host> -U qa_migrator -Fc qa -f qa.dump

  # 2. Provision clean recovery database and restore strictly
  createdb -h <host> -U qa_migrator qa_restore
  pg_restore -h <host> -U qa_migrator -d qa_restore --exit-on-error qa.dump

  # 3. Verify Alembic revision & tenant row counts before cutting over traffic
  QA_DATABASE_URL=postgresql+psycopg://qa_migrator@<host>/qa_restore alembic current
  ```
- **Migration Rollback**: Prefer forward-fix migrations for production data; if rolling back a schema release before traffic cutover, restore from the pre-migration `pg_dump` snapshot or run `alembic downgrade <target_rev>` in a maintenance window.

---

## 5. Deployment Security Checklist

- [ ] Terminate TLS 1.2+ at reverse proxy / ingress (Nginx/Envoy/cloud ALB); never expose raw HTTP publicly.
- [ ] Configure `QA_TRUSTED_HOSTS` and explicit `QA_CORS_ORIGINS`; keep PostgreSQL and Redis on private subnets only.
- [ ] Run `migrate` service with schema owner (`POSTGRES_PASSWORD`); configure `QA_DB_USER=qa_app` (`QA_DB_PASSWORD`, member of `qa_runtime_role` via `python -m app.cli ensure-runtime-role`) for `api` and `worker` with zero superuser credentials.
- [ ] Inject `POSTGRES_PASSWORD`, `OPENAI_API_KEY`, and `QA_LLM_API_KEY` via a secret manager, never committed `.env` files.
- [ ] Keep container hardening (`no-new-privileges:true`, `cap_drop: [ALL]`, non-root user `qa`, `mem_limit`, `cpus`) enabled.
- [ ] Pin and regularly audit Python packages (`requirements-dev.lock`) via `pip-audit` / CI vulnerability scanning.

---

## 6. Operational Runbooks

### Runbook A: PostgreSQL Unavailable / Connection Pool Exhaustion
- **Symptoms**: `/health` fails (`500`/`503`), `database_transaction` errors in logs, `QueuePool limit` timeouts.
- **Triage**: Check `pg_isready`, active locks (`pg_stat_activity`), and pool sizing (`pool_size=5, max_overflow=5` per worker/API process).
- **Mitigation**: Restart unhealthy DB or scale down excess API/worker replicas so total connections remain below `max_connections`; verify `alembic current` matches `0005_rls_hardening`.

### Runbook B: Redis Unavailable
- **Symptoms**: `/health` returns `503 Redis unavailable`; protected endpoints return `503 Rate limiter unavailable` (fail-closed).
- **Triage**: Check `redis-cli ping` and memory usage (`maxmemory 128mb`).
- **Mitigation**: Restart Redis container (`redis` state is disposable; rate-limit windows reset cleanly). Usage cache repopulates lazily on read.

### Runbook C: Worker Crash or Stuck Ingestion Jobs
- **Symptoms**: `GET /v1/jobs/{id}` remains in `processing` beyond 5 minutes or `pending` queue grows.
- **Triage**: Inspect `worker` logs by `correlation` / `request_id`; check `SELECT status, count(*) FROM jobs GROUP BY status` as migrator/admin.
- **Mitigation**: Restart `worker` (`python -m app.jobs`); 5-minute lease expiry (`lease < now`) automatically reclaims crashed `processing` jobs (`attempts < 3`), and fingerprint deduplication avoids duplicate indexing.

### Runbook D: LLM Provider Outage / Open Circuit Breaker
- **Symptoms**: `/v1/ask` returns `503 Answer provider temporarily unavailable`; `GET /v1/llm/health` shows `circuit_state: "open"`.
- **Triage**: Check `GET /v1/llm/health` (`last_error_code`: `auth_error`, `rate_limited`, `timeout`, `server_error`) and `GET /v1/usage/llm`.
- **Mitigation**: For `auth_error`, rotate `OPENAI_API_KEY` and redeploy; for upstream outages, wait for `recovery_timeout` (30s) half-open recovery or enable `QA_LLM_FALLBACK_PROVIDER` / `QA_ROUTING_ENABLED=1` with a healthy local fallback model.
