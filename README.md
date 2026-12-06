# Multi-Tenant Document Q&A System

An enterprise multi-tenant Retrieval-Augmented Generation (RAG) platform built with **FastAPI**, **PostgreSQL (Forced RLS)** / **SQLite**, **Redis**, a durable database-backed background worker, **Ollama** (`qwen2.5:3b`) / OpenAI-compatible inference, and a **Next.js 16 + React 19 + TypeScript** console.

---

## Core Capabilities

- **Strict Multi-Tenant Isolation**
  - Tenant identity is derived exclusively from authenticated server-side sessions (`HttpOnly` BFF cookies in the Next.js proxy or bearer tokens on direct API calls).
  - PostgreSQL enforces `FORCE ROW LEVEL SECURITY` (`qa_runtime_role`) across tenant-owned tables (`documents`, `chunks`, `ingestion`, `passages`, `postings`, `jobs`, `accounts`, `sessions`, `invites`, `llm_usage`), with transaction-local `app.tenant_id`.
  - Cross-tenant document lookups, deletions, and queries uniformly return `404` / no evidence.

- **Role-Based Access Control & Platform Governance**
  - **Platform Owner (`system_owner`)**: Separate console (`/platform`, `/v1/platform/*`) to provision/suspend/delete companies, replace a company's designated admin, view platform audit history, and monitor global infrastructure health without accessing tenant documents.
  - **Company Admin (`company_admin`)**: Manages workspace users, roles, invites, password resets, tenant usage metrics, and documents.
  - **Member (`member`)**: Uploads, inspects, deletes, searches, and asks questions over company documents.
  - **Reader (`reader`)**: Read-only access to search, inspect, and ask questions (`403` on writes and deletions).

- **Multi-Format Ingestion Pipeline (Sync & Async)**
  - Supports **PDF**, **TXT**, **DOCX**, **PPTX**, and **CSV** (up to 4 MB / 500,000 characters by default).
  - **Immediate mode (`POST /v1/uploads`)**: Extracts, chunks, embeds, and indexes synchronously.
  - **Async queue mode (`POST /v1/jobs`)**: Persists jobs in `jobs` with durable leasing and retries processed by `python -m app.jobs` (`Uploaded → Queued → Processing → Indexed`).
  - **Normalized Chunk Storage & Monotonic Versioning**: Chunks are stored normalized (`passages.id`, `documents.title` / `ingestion.filename`, `content`) and projected to `chunk_id` and `source` in API responses; `tenants.corpus_version` increments transactionally on every upload, index update, or deletion.
  - **Atomic Deletion (`DELETE /v1/documents/{document_id}`)**: Removes `jobs`, `postings`, `passages`, `ingestion`, `chunks`, and `documents` for the tenant, bumps `corpus_version`, invalidates `AskCache` and usage cache keys, and allows clean re-upload.

- **Typo-Tolerant Hybrid RAG & Grounded Abstention**
  - **Typo-Tolerant Query Understanding**: Tenant-vocabulary-grounded query correction (handling omissions such as `admi -> admin`, substitutions, transpositions, and extra characters) while preserving technical IDs, codes, and acronyms.
  - **Hybrid Retrieval**: Combines **Dense Vector** similarity and **BM25** lexical scoring via **Reciprocal Rank Fusion (RRF)**, optional contextual retrieval, and cross-encoder reranking.
  - **Grounded Generation & Abstention**: Evaluates evidence confidence, runs deterministic numerical checks, returns database-verified page-level citations, and abstains (`insufficient_evidence`) when evidence is missing or conflicting.

- **Enterprise Console (`frontend/`)**
  - Structured dark UI across **Overview**, **Documents**, **Ask**, **Users & Access**, **Usage**, and **Platform Console**.
  - Equal-height side-by-side layout panels, fixed-column tables with 10-row list pagination, live ingestion pipeline badges, **Inspect** (`Eye`) and **Delete** (`Trash2`) row actions with confirmation modals, and inline verified citation preview.

---

## Tech Stack

| Layer | Technology |
| --- | --- |
| **Backend API** | Python 3.13, FastAPI, Pydantic v2, Uvicorn, OpenTelemetry |
| **Database & Migrations** | SQLAlchemy 2, PostgreSQL 16 (`psycopg[binary]`, Forced RLS), Alembic, SQLite (local/dev) |
| **Cache & Queue** | Redis 7 (`QA_ASK_CACHE`, rate limiting, worker heartbeat) + DB-backed durable job worker |
| **LLM & Embeddings** | Ollama (`qwen2.5:3b` / `nomic-embed-text`), OpenAI-compatible HTTP endpoints, offline `local` encoder / `mock` provider |
| **Frontend** | Next.js 16.5 (Turbopack), React 19, TypeScript, Tailwind CSS v4, TanStack Query, React Hook Form + Zod, Recharts, Vitest |

---

## Project Structure

```text
.
├── app/                     # FastAPI app, RAG pipeline, auth, DB, worker, settings
│   ├── main.py              # App factory, CORS/TrustedHost, core /v1/documents routes
│   ├── api.py               # Uploads, metadata/status, hybrid search, /v1/ask, jobs, usage
│   ├── auth.py              # Sessions, Argon2id hashing, RBAC, invites, password resets
│   ├── platform_admin.py    # System owner governance endpoints & audit logging
│   ├── extraction.py        # PDF, TXT, DOCX, PPTX, CSV loaders & recursive chunker
│   ├── ingestion.py         # Embedding batching & atomic document persistence
│   ├── jobs.py              # Durable DB-backed background worker
│   ├── query_transform.py   # Typo tolerance, multi-query expansion & technical preservation
│   ├── retrieval.py         # Dense vector + BM25 + RRF search
│   ├── reranking.py         # Cross-encoder / pairwise reranking
│   ├── answering.py         # Grounded orchestration, citation verification & abstention
│   ├── confidence.py        # Confidence & conflict scoring
│   └── cli.py               # Admin CLI (bootstrap-owner, migration-check, ensure-runtime-role, create-tenant)
├── frontend/                # Next.js 16 App Router UI + BFF cookie auth proxy
│   ├── src/app/             # /dashboard, /documents, /ask, /users, /usage, /platform, /login
│   ├── src/components/      # Shared design-system, table, pagination, upload & ask components
│   └── src/lib/             # API client, auth context, BFF security helpers
├── migrations/              # Alembic migrations (0001..0010, PostgreSQL RLS & functions)
├── evaluation/              # Offline, multi-tenant, typo-tolerance & live Ollama benchmarks
├── scripts/                 # Demo environment seeder & k6/Locust load test scripts
├── tests/                   # Backend pytest suite (unit, E2E, security, Postgres RLS)
├── docs/                    # Phase 7 security & operations documentation
├── compose.yaml             # Production-like multi-service stack (Postgres, Redis, API, Worker, UI)
├── .env.example             # Local environment variable template
├── requirements.txt         # Direct Python runtime, extraction, and dev requirements
├── requirements-dev.lock    # Frozen Python package lockfile
└── pyproject.toml           # Python dependencies, ruff, mypy, and pytest configuration
```

---

## Quick Start (Local Development)

### 1. Python Environment

Install all Python dependencies listed in `requirements.txt` (Python 3.13 required):

```sh
python3.13 -m venv .venv
source .venv/bin/activate
pip install --upgrade pip
pip install -r requirements.txt
```

Or using `uv` with the frozen lockfile (`requirements-dev.lock`):

```sh
uv venv --python 3.13
uv pip sync requirements-dev.lock
```

### 2. Configure Environment

Copy the example environment file and adjust as needed (for live local inference with Ollama, set `QA_LLM_PROVIDER=local`, `QA_LLM_MODEL=qwen2.5:3b`, and `QA_LLM_BASE_URL=http://127.0.0.1:11434/v1`):

```sh
cp .env.example .env
```

Bootstrap a Platform Owner account (optional, for `/platform/login`) or seed a full synthetic multi-tenant demo dataset:

```sh
# Option A: Bootstrap the Platform Owner interactively
.venv/bin/python -m app.cli bootstrap-owner --username owner

# Option B: Generate isolated demo database & credentials under ./data/demo
.venv/bin/python -m scripts.demo_setup --demo-dir data/demo
```

### 3. Run Backend API, Worker & Ollama (Optional)

In separate terminals from the repository root:

```sh
# 1. (Optional, for local LLM inference) Start Ollama with qwen2.5:3b
ollama pull qwen2.5:3b
ollama serve

# 2. Start the FastAPI backend on http://127.0.0.1:8000
.venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8000

# 3. Start the durable background ingestion worker (for /v1/jobs async uploads)
.venv/bin/python -m app.jobs
```

### 4. Run Frontend (`http://localhost:3000`)

```sh
cd frontend
npm install
npm run dev
```

For production serving (standalone Next.js server / port `3000`):

```sh
cd frontend
npm run build
npm run start
```

Open `http://localhost:3000/login` for tenant login or `http://localhost:3000/platform/login` for the Platform Control Console. Interactive FastAPI OpenAPI docs are available at `http://127.0.0.1:8000/docs`.

---

## Docker Compose (PostgreSQL + Redis + API + Worker + Frontend)

For a full multi-container deployment with PostgreSQL Forced RLS, Alembic auto-migration, Redis cache/rate-limiting, worker, and frontend:

```sh
export POSTGRES_PASSWORD="change-me-superuser-db-password"
export QA_DB_PASSWORD="change-me-runtime-db-password"
docker compose up --build
```

The compose stack runs `migrate` (`alembic upgrade head && python -m app.cli ensure-runtime-role`) as the schema owner, provisions the restricted non-superuser `qa_app` role (`NOSUPERUSER NOBYPASSRLS IN ROLE qa_runtime_role`), and then launches `api` (`127.0.0.1:8000`), `worker` (`python -m app.jobs`), and `frontend` (`127.0.0.1:3000`) without superuser credentials.

---

## Environment Variables

Key settings in `.env.example`:

| Variable | Default | Description |
| --- | --- | --- |
| `QA_ENV` | `development` | `development`, `test`, or `production` |
| `QA_DATABASE` | `data/qa.sqlite3` | SQLite database path when `QA_DATABASE_URL` is unset |
| `QA_DATABASE_URL` | — | PostgreSQL SQLAlchemy URL (`postgresql+psycopg://...`) |
| `QA_REDIS_URL` | — | Optional Redis URL (`redis://redis:6379/0`) for cache & rate limits |
| `QA_PROVIDER` | `local` | Embedding provider: `local` (offline hash + vocabulary) or `ollama` |
| `QA_LLM_PROVIDER` | `mock` | Answer generator: `mock`, `local` (Ollama OpenAI-compatible), or `openai` |
| `QA_LLM_MODEL` | provider default | e.g. `qwen2.5:3b` (Ollama) or `gpt-4o-mini` (OpenAI) |
| `QA_OLLAMA_URL` | `http://127.0.0.1:11434` | Ollama server base URL |
| `QA_CONFIDENCE_THRESHOLD` | `0.0` (class/example default; `.env` & production use `0.45`) | Minimum evidence score before abstaining (`> 0.0` required in `production`; `0.45` calibrated for live LLMs) |
| `QA_ASK_CACHE` | `0` | Enable/disable Ask response caching (`1` / `0`) |
| `QA_API_URL` | `http://127.0.0.1:8000` | Backend base URL used by the Next.js BFF proxy |
| `QA_COOKIE_SECURE` | `0` | Set to `1` over HTTPS in production |

---

## Core API Endpoints

All `/v1/*` tenant endpoints enforce tenant-scoped auth; `/v1/platform/*` endpoints require a `system_owner` session.

- **System Health:** `GET /health`, `GET /v1/system/health`
- **Auth & Users:** `POST /v1/login`, `POST /v1/logout`, `GET /v1/me`, `POST /v1/me/password`, `GET /v1/users`, `POST /v1/users`, `PATCH /v1/users/{user_id}`, `DELETE /v1/users/{user_id}`, `POST /v1/users/{user_id}/reset-password`
- **Invites & Activation:** `POST /v1/auth/activate-admin`, `POST /v1/auth/reset-password`, `GET /v1/invites`, `POST /v1/invites`, `DELETE /v1/invites/{invite_id}`, `POST /v1/invites/accept`
- **Documents & Ingestion:** `POST /documents/upload` (multipart or raw binary), `GET /documents`, `GET /documents/{document_id}`, `DELETE /documents/{document_id}` (and versioned `/v1/uploads`, `/v1/documents`, `/v1/documents/{document_id}`, `/v1/documents/{doc}/metadata`, `/v1/documents/{doc}/status`)
- **Background Jobs:** `POST /v1/jobs`, `GET /v1/jobs`, `GET /v1/jobs/{job_id}`
- **Search, Q&A & Usage:** `POST /query`, `POST /v1/search`, `POST /v1/ask`, `GET /v1/usage`, `GET /v1/usage/llm`
- **Platform Governance:** `POST /v1/platform/login`, `GET /v1/platform/tenants`, `POST /v1/platform/tenants`, `PATCH /v1/platform/tenants/{tenant_id}/status`, `DELETE /v1/platform/tenants/{tenant_id}`, `POST /v1/platform/tenants/{tenant_id}/company-admin/replace`, `GET /v1/platform/audit`, `GET /v1/platform/health`

---

## Testing & Evaluation

### Backend Checks

```sh
.venv/bin/ruff check app/ evaluation/ tests/
.venv/bin/mypy
.venv/bin/pytest tests/test_mandatory_cases.py -v
.venv/bin/pytest -rs -q
```

### Frontend Checks

```sh
cd frontend
npm run lint
npm run typecheck
npm test
npm run build
```

### RAG & Retrieval Benchmarks

Run the active evaluation suites from the repository root:

```sh
# Typo-tolerant query understanding & hybrid retrieval (27 cases)
.venv/bin/python -m evaluation.typo_eval

# 3-company multi-format benchmark (PDF, TXT, CSV across 3 isolated tenants)
.venv/bin/python -m evaluation.three_company_eval

# Phase 6 evaluation suite (mock track)
.venv/bin/python -m evaluation.phase6_eval --tracks mock

# Live Ollama (qwen2.5:3b) 5-format end-to-end benchmark (requires Ollama running)
.venv/bin/python -m evaluation.live_ollama_eval
```

---

## Known Limitations

- **Scanned / Image-Only PDFs:** Optical Character Recognition (OCR) is not included; PDFs without extractable text streams return HTTP `422` (`EMPTY_EXTRACTION`).
- **SQLite Dev Mode vs. PostgreSQL RLS:** Local SQLite development enforces tenant scoping at the parameterized query layer (`WHERE tenant_id = ?`), while DB-native `FORCE ROW LEVEL SECURITY` requires PostgreSQL with the non-superuser `qa_app` runtime role (`qa_runtime_role`).
- **Citation Attachment & Local 3B Model Boundaries:** Inline `[1]`, `[2]` source markers are attached post-generation via sentence/clause overlap heuristics against verified citations, and small local quantized models (e.g. `qwen2.5:3b`) are less robust than larger hosted models on dense multi-clause documents.
- **Unverified / Environment-Gated Paths:** Hosted OpenAI inference (`OPENAI_API_KEY`) and full multi-container Docker Compose runtime (`docker compose up --build`) require external credentials/Docker Engine availability; browser UI end-to-end flows are tested via Vitest (`mocked apiClient`) plus manual developer testing.

For additional security hardening and operations details, see [docs/PHASE7_SECURITY_AND_OPERATIONS.md](docs/PHASE7_SECURITY_AND_OPERATIONS.md).
