# Multi-Tenant Document Q&A System

An enterprise multi-tenant Retrieval-Augmented Generation (RAG) and Document Intelligence platform engineered with **FastAPI**, **PostgreSQL 16 + pgvector (Forced Row-Level Security & HNSW cosine index)**, **SQLAlchemy 2.x**, **Alembic**, **Redis 7**, a durable database-backed background worker, **Ollama (`nomic-embed-text` & `qwen2.5:3b`)** / OpenAI-compatible inference, and a **Next.js 16 + React 19 + TypeScript** console.

---

## Table of Contents

- [Project Introduction](#project-introduction)
- [Key Features](#key-features)
- [Architecture](#architecture)
- [Technology Stack](#technology-stack)
- [Project Structure](#project-structure)
- [Prerequisites](#prerequisites)
- [Installation and Local Setup](#installation-and-local-setup)
- [Environment Variables](#environment-variables)
- [API Documentation](#api-documentation)
- [Retrieval and RAG Design](#retrieval-and-rag-design)
- [Multi-Tenancy and Security](#multi-tenancy-and-security)
- [Testing and Evaluation](#testing-and-evaluation)
- [CI/CD and Quality Checks](#cicd-and-quality-checks)
- [Screenshots and Demo](#screenshots-and-demo)
- [Known Limitations](#known-limitations)
- [Roadmap](#roadmap)
- [License and Contribution](#license-and-contribution)

---

## Project Introduction

### Problem Statement
Organizations deploying internal document assistants across multiple business units or external customer workspaces face three recurring failure modes:

1. **Cross-Tenant Data Leakage:** Client-supplied tenant IDs, shared vector stores without database-level isolation, or shared response caches can leak private documents across tenants.
2. **Unverified & Fabricated Answers:** Naive RAG pipelines often trust raw LLM outputs without validating whether cited chunk IDs exist or whether generated claims are supported by retrieved context.
3. **Brittle Ingestion & Retrieval:** Real enterprise corpora span PDF, DOCX, PPTX, CSV, and TXT files and include noisy user queries (typos, acronyms, compound identifiers) where pure dense search or pure keyword search alone drops recall.

### Solution Overview
This platform implements strict server-derived tenant scoping from the HTTP boundary down to PostgreSQL **Forced Row-Level Security (RLS)**, pairs a hybrid **Dense + BM25 + Reciprocal Rank Fusion (RRF)** retrieval pipeline with typo-tolerant query resolution and cross-encoder reranking, and enforces post-generation schema, citation, groundedness, numerical, and confidence validation before returning an answer.

### Intended Users and Use Cases
- **Platform Owners (`system_owner`):** SaaS administrators managing tenant onboarding, suspension, deletion, Company Admin replacement, platform audit trails, and system health from an isolated governance console (`/platform`).
- **Company Admins (`company_admin`):** Tenant administrators managing users, roles, email-less invite links, password resets, tenant API keys (when enabled), LLM usage telemetry, and documents.
- **Members (`member`):** Knowledge workers uploading multi-format policy, handbook, presentation, and tabular documents, monitoring background ingestion jobs, searching passages, and asking cited questions.
- **Readers (`reader`):** Read-only workspace consumers querying documents and inspecting verified source citations without write or delete privileges.

---

## Key Features

- **Multi-Tenant Document Management:** Server-side tenant isolation on sync uploads (`POST /documents/upload`, `POST /v1/uploads`), async queued uploads (`POST /v1/jobs`), direct text ingestion (`POST /v1/documents`), listing, full reconstruction, metadata inspection, and atomic cascading deletion.
- **Five Validated Document Formats:** Strict extension, MIME, size (`4 MB` default), character-cap (`500,000` default), magic-byte, UTF-8, OOXML zip-bomb (`_MAX_ARCHIVE_ENTRIES = 2000`, `_MAX_ARCHIVE_UNCOMPRESSED_BYTES = 50 MB`), and RFC 4180 CSV structural validation for **TXT**, **PDF**, **DOCX**, **PPTX**, and **CSV**.
- **Page-Aware Recursive Chunking:** `RecursiveChunker` splits extracted page text cleanly along paragraph, sentence, and whitespace boundaries (`chunk_size = 1000`, `overlap = 120` defaults) with deterministic `uuid5` chunk IDs and tracked page numbers/character offsets.
- **Dense Vector & BM25 Keyword Retrieval:** Active **Ollama `nomic-embed-text` (768-d)** embeddings (`OllamaEncoder`) stored in **PostgreSQL `pgvector`** (`vector(768)`) with an **HNSW cosine index** (`passages_vector_hnsw_cosine_idx`, `<=>` distance), paired with PostgreSQL normalized term postings (`BM25`).
- **Hybrid Retrieval with Reciprocal Rank Fusion (RRF):** Combines dense and BM25 ranked lists (with optional multi-query, typo-correction, and contextual indexing expansions) via configurable weighted RRF (`rrf_k = 60`).
- **Query Transformation & Reranking:** Grounded typo tolerance (`QA_TYPO_TOLERANCE`, preserving technical IDs and acronyms), synonym/acronym expansion, neighbor chunk expansion, deterministic `LexicalCrossEncoderReranker`, and optional isolated subprocess HuggingFace reranking (`app/pair_score.py`).
- **Grounded LLM Generation & Citations:** Uses strict JSON schema prompts (`StructuredOutputValidator`), validates every chunk ID against tenant-scoped retrieved passages (`CitationValidator`), checks clause-level support (`GroundednessEvaluator`), and returns verbatim chunk excerpts and page numbers.
- **Confidence & Conflict Abstention:** Computes calibrated confidence across dense, BM25, RRF, reranker, and query-coverage signals (`app/confidence.py`), detects cross-chunk numeric contradictions (`detect_conflict`), and abstains (`insufficient_evidence` / `conflicting`) when evidence is missing, ambiguous, or below `QA_CONFIDENCE_THRESHOLD`.
- **RBAC & Strict Tenant Isolation:** Argon2id password hashing, SHA-256 hashed bearer tokens, `HttpOnly` Next.js BFF cookies with CSRF origin checks, PostgreSQL `FORCE ROW LEVEL SECURITY` (`qa_runtime_role`), and parameterized tenant filters.
- **Atomic Document Deletion & Cache Invalidation:** `DELETE /documents/{document_id}` and `DELETE /v1/documents/{document_id}` remove `jobs`, `postings`, `passages`, `ingestion`, `chunks`, and `documents`, increment `tenants.corpus_version`, and purge tenant `AskCache` entries cleanly.
- **Durable Background Processing:** Database-backed worker (`python -m app.jobs`) with `300s` leases, `FOR UPDATE SKIP LOCKED` claiming on PostgreSQL (`qa_claim_job`), up to `3` retry attempts, Redis heartbeat reporting, and graceful `SIGINT`/`SIGTERM` shutdown.
- **Usage Accounting & Observability:** Per-tenant/per-model token and cost logging (`llm_usage`, `GET /v1/usage/llm`), request correlation IDs (`X-Request-Id`), structured JSON event logging (`app/events.py`), and OpenTelemetry spans/counters (`app/telemetry.py`).

---

## Architecture

### System Responsibilities

- **Next.js Frontend & BFF (`frontend/`):** Renders the authenticated tenant workspace (`/dashboard`, `/documents`, `/ask`, `/users`, `/usage`, `/health`, `/login`, `/activate`, `/reset-password`) and Platform Console (`/platform`, `/platform/login`). Browser clients never hold raw backend bearer tokens; Next.js Route Handlers store tokens in `HttpOnly` `SameSite=Lax` cookies (`qa_session`, `qa_platform_session`), enforce same-origin CSRF checks, validate path segments, and forward requests over `QA_API_URL`.
- **FastAPI Backend (`app/`):** Enforces bearer auth, RBAC, `TrustedHostMiddleware`, optional `CORSMiddleware`, request size limits (`RequestLimits`), rate limiting, document ingestion, hybrid search, RAG orchestration, usage accounting, and platform governance.
- **Database Layer (`app/db.py`, `app/models.py`, `app/postgres.py`, `migrations/`):** Requires PostgreSQL 16 + `pgvector` (`QA_DATABASE_URL`) via SQLAlchemy 2.x ORM models and connection pooling, Alembic migrations (`0001`–`0011`), `SECURITY DEFINER` auth/claim helpers, and `FORCE ROW LEVEL SECURITY`. (Legacy SQLite runtime fallback and `LocalEncoder` have been permanently removed.)
- **Background Worker (`app/jobs.py`) & Redis (`app/infrastructure.py`):** Processes asynchronous `/v1/jobs` uploads out-of-band and uses Redis (when configured) for rate limits, worker heartbeat freshness (`qa:worker:heartbeat`), and distributed `AskCache` synchronization.

### System Architecture

```mermaid
flowchart LR
    User["Browser User"] -->|"HTTPS / HTTP :3000"| NextUI["Next.js 16 App + BFF Proxy"]
    DirectClient["API / CLI Client"] -->|"Authorization: Bearer token"| FastAPI["FastAPI Backend :8000"]
    NextUI -->|"HttpOnly Cookie -> Bearer Token"| FastAPI

    FastAPI --> Auth["Auth & RBAC Middleware"]
    FastAPI --> API["Ingestion, Search, Ask & Usage APIs"]
    FastAPI --> Platform["Platform Owner Governance API"]

    API --> Worker["Background Worker (python -m app.jobs)"]
    API --> RAG["RAG Orchestrator (Hybrid Search + Rerank + LLM)"]
    RAG --> LLM["LLM Provider (Mock / Ollama / OpenAI-compatible)"]
    API --> Embed["Embedding Provider (Ollama nomic-embed-text 768-d)"]
    Worker --> Embed

    FastAPI --> DB[("PostgreSQL 16 + pgvector HNSW (Forced RLS)")]
    Worker --> DB
    FastAPI --> Redis[("Redis 7 Cache, Rate Limits, Heartbeat")]
    Worker --> Redis
```

### Document Ingestion Pipeline

```mermaid
flowchart TD
    Upload["Upload Request (Sync /v1/uploads, /documents/upload or Async /v1/jobs)"] --> Validate["Validate Filename, Extension, MIME & Size (max 4 MB)"]
    Validate -->|"SHA-256 fingerprint exists"| Dup["409 DUPLICATE_DOCUMENT / Completed Job"]
    Validate -->|"New content"| Dispatch{"Sync or Async?"}
    Dispatch -->|"Async (/v1/jobs)"| Queue["Persist pending job in jobs table (202 Accepted)"]
    Queue --> Claim["Worker claims job (300s lease, max 3 attempts)"]
    Dispatch -->|"Sync"| Extract
    Claim --> Extract["Format Extraction (TXT, Isolated PDF subprocess, DOCX, PPTX, CSV)"]
    Extract --> Normalize["Normalize Text + Enforce QA_MAX_CHARS (500k)"]
    Normalize --> Chunk["RecursiveChunker (page-aware spans + optional contextual header)"]
    Chunk --> Embed["embed_batches -> Ollama nomic-embed-text 768-d L2-normalized vectors"]
    Embed --> Persist["Atomic DB Transaction: documents, chunks, ingestion, passages, postings + bump corpus_version"]
    Persist --> Invalidate["Invalidate tenant AskCache"]
```

### RAG Query Pipeline

```mermaid
flowchart TD
    Q["POST /v1/ask or POST /query"] --> Clean["QueryProcessor (1-1000 chars)"]
    Clean --> CacheCheck{"AskCache enabled & hit?"}
    CacheCheck -->|"Hit"| Cached["Return cached AskResponse"]
    CacheCheck -->|"Miss"| Transform["QueryTransformer (Typo correction, acronyms, synonyms, multi-query)"]
    Transform --> Search["Hybrid Retrieval: Dense Cosine + BM25 -> Weighted RRF (k=60)"]
    Search --> Rerank["Reranking (LexicalCrossEncoderReranker or isolated HF subprocess)"]
    Rerank --> Context["ContextBuilder (token budget, near-dup filter, max per doc)"]
    Context --> Conf["assess_confidence (signals, conflict & ambiguity checks)"]
    Conf -->|"No evidence / Conflict / Below threshold"| Abstain["Abstain cleanly (insufficient_evidence / conflicting)"]
    Conf -->|"Evidence sufficient"| Route["Optional ModelRouter + Numerical Precomputation"]
    Route --> Gen["ReliableLLMExecutor -> Structured JSON Answer + CitationValidator"]
    Gen --> Ground["GroundednessEvaluator (claim & number verification)"]
    Ground --> Record["Record llm_usage + optional AskCache put -> Return Answer & Verified Citations"]
```

### Authentication and Tenant-Isolation Flow

```mermaid
sequenceDiagram
    participant B as Browser
    participant N as Next.js BFF (:3000)
    participant A as FastAPI (:8000)
    participant P as PostgreSQL 16 (qa_app / FORCE RLS)

    B->>N: POST /api/auth/login (tenant, username, password)
    N->>A: POST /v1/login
    A->>P: SELECT qa_auth_login(tenant, username) [SECURITY DEFINER]
    A->>A: Verify Argon2id password & create opaque bearer token
    A->>P: Store SHA-256 session digest in sessions
    A-->>N: { access_token, role, tenant_id }
    N-->>B: Set HttpOnly SameSite=Lax cookie (qa_session)

    B->>N: POST /api/proxy/v1/ask (cookie attached, same-origin CSRF verified)
    N->>A: POST /v1/ask + Authorization: Bearer <token>
    A->>P: SELECT qa_auth_session(sha256(token), now) -> derived tenant_id & role
    A->>P: BEGIN; SELECT set_config('app.tenant_id', tenant_id, true)
    P-->>A: RLS enforces tenant_id = current_setting('app.tenant_id', true)
    A-->>N: Grounded answer scoped strictly to tenant_id
    N-->>B: JSON response (Cache-Control: no-store)
```

---

## Technology Stack

| Layer | Technologies Used |
| :--- | :--- |
| **Backend** | Python 3.13 (`>=3.13,<3.15`), FastAPI, Pydantic v2, Uvicorn, HTTPX |
| **Frontend** | Next.js 16 (App Router, Turbopack, standalone build), React 19, TypeScript 5, Tailwind CSS v4, TanStack Query, React Hook Form + Zod, Lucide icons, Recharts |
| **Database & Migrations** | PostgreSQL 16 + `pgvector` (`vector(768)`, HNSW cosine index), SQLAlchemy 2.x (`psycopg[binary]`, Forced RLS), Alembic (`0001`–`0011`) |
| **Authentication & Security** | Argon2id (`argon2-cffi`), SHA-256 token digests, HttpOnly cookies (`qa_session`, `qa_platform_session`), CSRF origin checks, `TrustedHostMiddleware`, `CORSMiddleware` |
| **Retrieval & Parsing** | Hybrid `PgVectorIndex` + BM25 + Weighted RRF, `LexicalCrossEncoderReranker`, optional isolated HF reranker (`app/pair_score.py`), `pypdf`, `python-docx`, `python-pptx`, `lxml`, stdlib `csv` |
| **Embeddings** | Ollama `OllamaEncoder` (`nomic-embed-text`, 768-d via `/api/embed`) |
| **LLM Integration** | Provider abstraction (`MockLLMProvider`, `OpenAICompatibleProvider` for Ollama or hosted OpenAI-compatible APIs), `ModelRouter`, `CircuitBreaker`, `ConcurrencyLimiter` |
| **Background Processing & Cache** | Durable DB `jobs` worker (`python -m app.jobs`), Redis 7 (`QA_ASK_CACHE`, rate limits, worker heartbeat) |
| **Testing & Static Analysis** | Pytest, Ruff, Mypy, Pyright, Vitest, Testing Library, ESLint, `tsc`, k6 / Locust load scripts |
| **Deployment & Observability** | Docker, Docker Compose, GitHub Actions CI, OpenTelemetry SDK, structured JSON event logging |

---

## Project Structure

```text
.
├── app/                              # FastAPI application, RAG pipeline, security, CLI, worker
│   ├── __init__.py
│   ├── answering.py                  # RAGOrchestrator, LLM providers, GroundednessEvaluator, CitationValidator
│   ├── api.py                        # /v1/uploads, /documents/upload, /v1/search, /v1/ask, /query, /v1/jobs, /v1/usage
│   ├── auth.py                       # Session tokens, Argon2id hashing, RBAC, invites, password resets, tenant keys
│   ├── cli.py                        # CLI commands: bootstrap-owner, ensure-runtime-role, reindex-embeddings, verify-embeddings
│   ├── confidence.py                 # Signal calibration, conflict & ambiguity detection, abstention scoring
│   ├── db.py                         # PostgreSQL connection enforcement, schema checks, tenant corpus_version helpers
│   ├── embeddings.py                 # Tokenizer, OllamaEncoder (768-d), dimension verification, batch normalization
│   ├── events.py                     # Request correlation context & structured JSON event/timer logs
│   ├── extraction.py                 # Format validation & TXT/PDF/DOCX/PPTX/CSV extractors + RecursiveChunker
│   ├── infrastructure.py             # Redis client, sliding-window rate limiting, aggregate usage queries
│   ├── ingestion.py                  # Deduplication, contextual indexing, reembed_document, atomic persistence
│   ├── jobs.py                       # Durable worker queue, leases, retries, Redis heartbeats, signal handling
│   ├── llm_reliability.py            # CircuitBreaker, ConcurrencyLimiter, backoff, ProviderHealthRegistry
│   ├── main.py                       # FastAPI app factory, security headers, core /documents CRUD & deletion
│   ├── models.py                     # SQLAlchemy 2.x Declarative ORM models & pgvector.sqlalchemy.Vector(768)
│   ├── numerical.py                  # Deterministic sum/difference/avg/min/max/ratio calculation verifier
│   ├── pair_score.py                 # Subprocess cross-encoder scorer (optional torch + transformers)
│   ├── pdf_worker.py                 # Isolated subprocess PDF extractor (prevents parser stalls in main process)
│   ├── platform_admin.py             # System Owner login, tenant lifecycle CRUD, audit logs, platform health
│   ├── postgres.py                   # SQLAlchemy connection pool + transaction-local app.tenant_id RLS setter
│   ├── query_transform.py            # Grounded typo tolerance, acronyms/synonyms, multi-query rewriting
│   ├── refinement.py                 # Refinement request model & defaults
│   ├── reranking.py                  # LexicalCrossEncoderReranker & HF subprocess dispatcher
│   ├── retrieval.py                  # VectorStore, PgVectorIndex (HNSW), BM25, RRF ranking, neighbor expansion
│   ├── routing.py                    # Cost/latency/quality ModelRouter with circuit health awareness
│   ├── settings.py                   # Pydantic v2 Settings & strict production runtime validator
│   ├── structured_output.py          # Strict JSON parsing, markdown-fence repair, chunk-ID allowlist enforcement
│   ├── telemetry.py                  # OpenTelemetry tracer & thread-safe runtime metrics
│   └── usage_accounting.py           # Token estimation, configurable model pricing, llm_usage, AskCache
├── frontend/                         # Next.js 16 App Router console + BFF cookie authentication proxy
│   ├── src/app/                      # Pages (/login, /dashboard, /documents, /ask, /users, /usage, /health, /platform) & /api/* BFF routes
│   ├── src/components/               # Reusable dark UI primitives, document table/upload/pipeline, ask citation viewer
│   ├── src/lib/                      # API client, auth context, BFF CSRF/cookie/path guards, types
│   ├── src/test/ & src/__tests__/    # Vitest setup & 20 frontend unit/security/UI behavior tests
│   ├── Dockerfile                    # Standalone Node 20 multi-stage frontend image
│   └── package.json                  # Frontend dependencies & scripts (lint, typecheck, test, build)
├── migrations/                       # Alembic environment and PostgreSQL migrations (0001..0011 pgvector HNSW)
│   ├── env.py
│   └── versions/                     # Documents, accounts, jobs, usage, Forced RLS, invites, governance, corpus_version
├── evaluation/                       # Reproducible retrieval, typo, multi-tenant, RAG, load, and Ollama benchmarks
├── scripts/                          # Demo dataset seeder (demo_setup.py) & k6/Locust load scripts
├── tests/                            # 27 backend pytest suites (unit, API, security, Postgres RLS, Redis, packaging)
├── docs/                             # Supplementary security, assessment & operations docs (tracked in repo history; absent locally)
├── .github/workflows/ci.yml          # GitHub Actions backend (PG + Redis + pytest + evals) and frontend CI jobs
├── compose.yaml                      # Multi-container stack (db, redis, migrate, api, worker, frontend)
├── compose.redis-test.yaml           # Standalone authenticated Redis 7 service for integration testing
├── Dockerfile                        # Backend & worker Python 3.13-slim image
├── alembic.ini                       # Alembic script location & sys.path configuration
├── pyproject.toml                    # PEP 517 build metadata, dependencies, Ruff, Mypy, Pytest, Pyright config
├── requirements.txt                  # Direct Python runtime and developer dependencies
├── requirements-dev.lock             # Locked Python dependency versions
├── .env.example                      # Safe local development environment template
└── .env.production.example           # Hardened production environment template
```

- **`app/`**: FastAPI application factory, authentication/RBAC, multi-format extraction, ingestion, hybrid retrieval, reranking, grounded answer generation, usage accounting, worker, and admin CLI.
- **`evaluation/`**: Offline retrieval, typo-tolerance, multi-tenant RAG, performance/load, and live Ollama evaluation scripts plus datasets.
- **`migrations/`**: Self-contained Alembic environment and PostgreSQL migration revisions (`0001_documents.py` through `0011_pgvector_hnsw.py`, including Forced RLS, `SECURITY DEFINER` database functions, and pgvector HNSW index).
- **`scripts/`**: Synthetic multi-tenant demo seeder (`demo_setup.py`) and k6/Locust load-test scripts.
- **`tests/`**: Automated pytest test suites covering API endpoints, format parsing, security, tenant isolation, PostgreSQL Forced RLS, Redis caching/heartbeats, and packaging.
- **`frontend/`**: Next.js 16 App Router UI, reusable components, TypeScript client/types, BFF HttpOnly cookie authentication proxy, and Vitest test suite.
- **`docs/`**: Supplementary security, operations, and engineering reports tracked in repository history (currently deleted in the local working tree).

---

## Prerequisites

| Dependency | Requirement | Status |
| :--- | :--- | :--- |
| **Python** | `>=3.13,<3.15` (verified on `3.13.14`) | **Mandatory** |
| **Node.js & npm** | Node.js `20.x` (used in CI & Dockerfile) | **Mandatory** for Next.js frontend |
| **PostgreSQL** | PostgreSQL `16` + `pgvector` (or local `initdb`/`pg_ctl`/`psql` binaries) | **Mandatory** (`FORCE ROW LEVEL SECURITY`, `pgvector` HNSW) |
| **Redis** | Redis `7` (`redis-server` / `redis-cli`) | **Optional** in dev; **Mandatory in production** |
| **Ollama** | Local Ollama server (`qwen2.5:3b` / `nomic-embed-text`) | **Optional** (required only for live local LLM / Ollama embedding mode) |
| **Docker & Docker Compose** | Docker Engine + Compose v2 | **Optional** (alternative containerized setup) |
| **PyTorch / Transformers / Locust** | Optional packages for HF subprocess reranker (`app/pair_score.py`) & load tests | **Optional** (not required to start or test core API/UI) |

---

## Installation and Local Setup

### 1. Clone the Repository

```sh
git clone https://github.com/Gnanendhra28/Multi-Tenant-Document-Q-A-System.git
cd Multi-Tenant-Document-Q-A-System
```

### 2. Create and Activate the Python Virtual Environment

```sh
python3.13 -m venv .venv
source .venv/bin/activate
```

*(Alternatively with `uv`: `uv venv --python 3.13` and `source .venv/bin/activate`.)*

### 3. Install Backend Dependencies

Using `pip`:

```sh
python -m pip install --upgrade pip
pip install -r requirements.txt
pip install --no-deps -e .
```

Or using `uv` against the frozen lockfile:

```sh
uv pip sync requirements-dev.lock
uv pip install --no-deps -e .
```

### 4. Install Frontend Dependencies

```sh
cd frontend
npm install
cd ..
```

### 5. Configure Environment Variables

```sh
cp .env.example .env
```

For PostgreSQL + pgvector runtime, `.env.example` configures `QA_DATABASE_URL`, `QA_PROVIDER=ollama`, `QA_MODEL=nomic-embed-text`, `QA_DIMENSION=768`, and `QA_VECTOR_BACKEND=pgvector`. Ensure Ollama has pulled both models (`ollama pull nomic-embed-text && ollama pull qwen2.5:3b`).

### 6. Start PostgreSQL (with pgvector) & Redis

**PostgreSQL 16 + pgvector + Redis 7 via Docker Compose:**

```sh
export POSTGRES_PASSWORD="CHANGE_ME_SUPERUSER_PASSWORD"
export QA_DB_PASSWORD="CHANGE_ME_RUNTIME_DB_PASSWORD"
docker compose up -d db redis
```

Or launch standalone Redis 7 for integration tests:

```sh
docker compose -f compose.redis-test.yaml up -d --wait
```

### 7. Run Alembic Migrations (PostgreSQL + pgvector) & Role Provisioning

When targeting PostgreSQL (`QA_DATABASE_URL=postgresql+psycopg://...`):

```sh
# 1. Run Alembic migrations (including 0011_pgvector_hnsw) as the schema owner/superuser
export QA_DATABASE_URL="postgresql+psycopg://qa:${POSTGRES_PASSWORD}@127.0.0.1:5432/document_qa"
.venv/bin/alembic upgrade head

# 2. Provision the restricted non-superuser runtime role (qa_app)
.venv/bin/python -m app.cli ensure-runtime-role

# 3. Verify live Ollama embedding connectivity & 768-d model dimension
.venv/bin/python -m app.cli verify-embeddings

# 4. Switch QA_DATABASE_URL to the restricted runtime role before starting API/worker
export QA_DATABASE_URL="postgresql+psycopg://qa_app:${QA_DB_PASSWORD}@127.0.0.1:5432/document_qa"
```

Backup and rollback before destructive schema upgrades:

```sh
pg_dump -Fc -U qa -d document_qa > backup_pre_upgrade.dump
# Rollback example if needed:
# .venv/bin/alembic downgrade 0010_corpus_version
# pg_restore --clean --if-exists -U qa -d document_qa backup_pre_upgrade.dump
```

### 8. Optional Seed Data or Platform Owner Bootstrap

```sh
# Create initial System Owner for /platform/login
.venv/bin/python -m app.cli bootstrap-owner --username owner

# Or generate a standalone synthetic multi-tenant demo database under data/demo/
.venv/bin/python -m scripts.demo_setup --demo-dir data/demo
```

### 9. Start the FastAPI Server

```sh
.venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8000
```

Interactive OpenAPI docs are served at `http://127.0.0.1:8000/docs`.

### 10. Start the Background Worker

In a second terminal from the repository root:

```sh
.venv/bin/python -m app.jobs
```

### 11. Start the Next.js Frontend

In a third terminal:

```sh
cd frontend
npm run dev
```

For production standalone serving (`http://127.0.0.1:3000`):

```sh
cd frontend
npm run build
npm run start
```

### Full Stack via Docker Compose

```sh
export POSTGRES_PASSWORD="CHANGE_ME_SUPERUSER_PASSWORD"
export QA_DB_PASSWORD="CHANGE_ME_RUNTIME_DB_PASSWORD"
docker compose up --build
```

The `migrate` service executes `alembic upgrade head && python -m app.cli ensure-runtime-role` before starting `api`, `worker`, and `frontend`.

---

## Environment Variables

All runtime settings default safely via `.env.example`. Production mode (`QA_ENV=production`) invokes `validate_runtime_environment()` in `app/settings.py`, which fails closed unless PostgreSQL (`qa_app` non-superuser role), Redis, `QA_COOKIE_SECURE=1`, `QA_TRUSTED_HOSTS`, `QA_TRUSTED_PROXIES`, HTTPS/TLS confirmation, non-mock LLM provider, and `QA_CONFIDENCE_THRESHOLD > 0.0` are configured.

| Variable | Purpose | Required | Safe Example / Default |
| :--- | :--- | :--- | :--- |
| `QA_ENV` | Runtime mode (`development`, `test`, `production`) | Optional | `development` |
| `QA_DATABASE_URL` | Required PostgreSQL connection URL (`postgresql+psycopg://...`) | Required | `postgresql+psycopg://qa_app:CHANGE_ME@127.0.0.1:5432/document_qa` |
| `QA_VECTOR_BACKEND` | Active vector index backend (`pgvector` required in runtime) | Required | `pgvector` |
| `QA_DB_USER` | Restricted non-superuser PG runtime role | Prod / Compose | `qa_app` |
| `QA_DB_PASSWORD` | Password for `QA_DB_USER` (`ensure-runtime-role`) | Compose / PG | `CHANGE_ME_RUNTIME_DB_PASSWORD` |
| `POSTGRES_PASSWORD` | PG schema owner/superuser password (Compose `db`/`migrate` only) | Compose Only | `CHANGE_ME_SUPERUSER_DB_PASSWORD` |
| `QA_PROVIDER` | Embedding backend (`ollama` active; `local` for offline tests) | Optional | `ollama` |
| `QA_DIMENSION` | Embedding vector dimensionality (`8`–`4096`) | Optional | `768` |
| `QA_MODEL` | Ollama embedding model name | Optional | `nomic-embed-text` |
| `QA_OLLAMA_URL` | Ollama server base URL | Optional | `http://127.0.0.1:11434` |
| `QA_BATCH_SIZE` | Embedding batch size (`1`–`256`) | Optional | `32` |
| `QA_TIMEOUT` | Embedding HTTP timeout (seconds) | Optional | `20` |
| `QA_RETRIES` | Embedding HTTP retries (`0`–`4`) | Optional | `2` |
| `QA_CHUNK_SIZE` | Target chunk size in characters (`32`–`8000`) | Optional | `1000` |
| `QA_OVERLAP` | Chunk overlap in characters (`<= chunk_size / 2`) | Optional | `120` |
| `QA_MAX_BYTES` | Maximum upload file size in bytes | Optional | `4194304` (`4 MB`) |
| `QA_MAX_CHARS` | Maximum extracted character count per upload | Optional | `500000` |
| `QA_CONTEXTUAL_RETRIEVAL` | Prepend document/page/metadata context at index time (`1`/`0`) | Optional | `1` (`.env.example`) / `False` (`Settings`) |
| `QA_RERANK_BACKEND` | Reranker backend (`auto`, `hf`, `lexical`) | Optional | `auto` |
| `QA_RERANK_MODEL` | HuggingFace cross-encoder model ID (when `hf`) | Optional | `BAAI/bge-reranker-base` |
| `QA_RERANK_TIMEOUT` | Reranker subprocess timeout (seconds) | Optional | `15` |
| `QA_TYPO_TOLERANCE` | Enable tenant-vocabulary typo correction (`1`/`0`) | Optional | `1` |
| `QA_TYPO_CONFIDENCE_THRESHOLD` | Minimum similarity score (`0.5`–`1.0`) for typo replacement | Optional | `0.78` |
| `QA_CONFIDENCE_THRESHOLD` | Minimum evidence score (`0.0`–`1.0`) before abstaining | Prod Required (`>0`) | `0.0` (dev/mock) / `0.45` (live LLM/prod) |
| `QA_LLM_PROVIDER` | LLM backend (`mock`, `local`, `openai`) | Optional | `mock` |
| `QA_LLM_MODEL` | LLM model identifier | Optional | `qwen2.5:3b` (`local`) / `gpt-4o-mini` (`openai`) |
| `QA_LLM_BASE_URL` | OpenAI-compatible `/v1` base URL | Optional | `http://127.0.0.1:11434/v1` |
| `OPENAI_API_KEY` | Hosted API key when `QA_LLM_PROVIDER=openai` | Conditional | Set via runtime secret manager |
| `QA_LLM_API_KEY` | Alternative API key override for OpenAI-compatible endpoints | Optional | Set via runtime secret manager |
| `QA_LLM_TEMPERATURE` | Sampling temperature (`0`–`2`) | Optional | `0` |
| `QA_LLM_MAX_OUTPUT_TOKENS` | Max generated tokens per request | Optional | `500` |
| `QA_LLM_TIMEOUT` | Hosted LLM request timeout (seconds) | Optional | `20` |
| `QA_LLM_LOCAL_TIMEOUT` | Local LLM request timeout (seconds) | Optional | `120` |
| `QA_LLM_CONNECT_TIMEOUT` | LLM TCP connect timeout (seconds) | Optional | `5` |
| `QA_LLM_RETRIES` | Retry count on transient LLM errors | Optional | `2` |
| `QA_LLM_REPAIR_RETRIES` | JSON format repair retry attempts (`0`–`1`) | Optional | `0` (or `1` for `local`) |
| `QA_LLM_STREAM` | Stream OpenAI-compatible completions for TTFT (`1`/`0`) | Optional | `0` |
| `QA_CONTEXT_TOKENS` | Prompt context token budget (positive integer) | Optional | `3000` |
| `QA_ROUTING_ENABLED` | Enable task/policy `ModelRouter` (`1`/`0`) | Optional | `0` |
| `QA_ROUTING_POLICY` | Routing policy (`balanced`, `cost_first`, `latency_first`, `quality_first`) | Optional | `balanced` |
| `QA_ROUTING_MODELS_JSON` | Custom JSON catalog override for `ModelRouter` | Optional | Unset (uses `DEFAULT_MODELS`) |
| `QA_TENANT_MODEL_OVERRIDES_JSON` | JSON map `{ "<tenant_id>": "<model>" }` | Optional | Unset |
| `QA_MODEL_PRICING_JSON` | JSON pricing map per 1k input/output tokens | Optional | Unset (uses `DEFAULT_PRICING`) |
| `QA_REDIS_URL` | Redis URL (`redis://...` or `rediss://...`) | Prod Required | `redis://127.0.0.1:6379/0` |
| `QA_ASK_CACHE` | Enable tenant-versioned Q&A caching (`1`/`0`) | Optional | `0` |
| `QA_CACHE_TTL` | Cache TTL in seconds (positive integer) | Optional | `60` |
| `QA_RATE_LIMIT` | Requests allowed per window per tenant/actor | Optional | `600` |
| `QA_AUTH_RATE_LIMIT` | Failed/auth requests allowed per window per IP digest | Optional | `20` |
| `QA_WORKER_POLL_SECONDS` | Worker DB poll interval in seconds | Optional | `0.2` |
| `QA_WORKER_HEARTBEAT_STALE_SECONDS` | Threshold flagging stale worker Redis heartbeat | Optional | `30` |
| `QA_ALLOW_TENANT_KEY_RECOVERY` | Allow root tenant key exchange auth (`1`/`0`) | Optional | `0` |
| `QA_COOKIE_SECURE` | Require HTTPS `Secure` flag on BFF cookies (`1`/`0`) | Prod Required (`1`) | `0` (dev) / `1` (prod) |
| `QA_TLS_TERMINATED` | Confirm upstream TLS termination (`1`/`0`) | Prod Conditional | `0` (dev) / `1` (prod) |
| `QA_TRUST_PROXY_HEADERS` | Honor `X-Forwarded-*` from `QA_TRUSTED_PROXIES` (`1`/`0`) | Optional | `0` |
| `QA_TRUSTED_HOSTS` | Comma-separated allowed `Host` headers | Prod Required | `localhost,127.0.0.1` |
| `QA_TRUSTED_PROXIES` | Comma-separated trusted proxy IPs | Prod Required | `127.0.0.1` |
| `QA_CORS_ORIGINS` | Allowed CORS origins (wildcard `*` rejected in prod) | Optional | `http://localhost:3000` |
| `QA_TRACE_CONSOLE` | Emit OpenTelemetry spans to stdout (`1`/`0`) | Optional | `0` |
| `QA_API_URL` | Backend URL targeted by the Next.js BFF | Frontend | `http://127.0.0.1:8000` |

---

## API Documentation

### Authentication Flow & Cookie Proxy (BFF)
- **Direct API Calls:** Pass `Authorization: Bearer <access_token>` obtained from `POST /v1/login` (tenant users) or `POST /v1/platform/login` (System Owner).
- **Browser Console (BFF Proxy):** The frontend routes login through `/api/auth/login` (or `/api/platform/auth/login`), sets `HttpOnly`, `SameSite=Lax` cookies (`qa_session` / `qa_platform_session`), verifies same-origin `Origin`/`Referer`/`Sec-Fetch-Site` headers via `verifySameOriginCsrf()`, rejects path traversal segments, and forwards tenant traffic through `/api/proxy/[...path]` and System Owner traffic through `/api/platform/proxy/[...path]`.

### Implemented Endpoints

#### Authentication, Account Security & RBAC
| Method | Route | Purpose | Auth Requirement |
| :--- | :--- | :--- | :--- |
| `GET` | `/v1/auth/capabilities` | Report whether tenant recovery key auth is enabled | Public |
| `POST` | `/v1/login` | Authenticate `(tenant, username, password)` -> bearer token | Public (rate limited) |
| `POST` | `/v1/logout` | Invalidate current bearer session digest | Bearer (Any role) |
| `GET` | `/v1/me` | Return current user ID, username, role, tenant ID/name | Bearer (Any role) |
| `POST` | `/v1/me/password` | Change own password (clears `must_change_password`) | Bearer (Any role) |
| `POST` | `/v1/auth/activate-admin` | Activate pending Company Admin via one-time activation token | Public |
| `POST` | `/v1/auth/reset-password` | Complete admin-issued password reset via token | Public |
| `POST` | `/v1/auth/tenant-key` | Exchange tenant recovery key (disabled unless `QA_ALLOW_TENANT_KEY_RECOVERY=1`) | Public |
| `POST` | `/v1/tenant-key/rotate` | Rotate tenant recovery key | `company_admin` |
| `GET` / `POST` | `/v1/users` | List tenant accounts / create account (`member` or `reader`) | `company_admin` |
| `PATCH` / `DELETE` | `/v1/users/{user_id}` | Update role/status or delete user (cannot demote/delete `company_admin`) | `company_admin` |
| `POST` | `/v1/users/{user_id}/reset-password` | Generate single-use password reset token | `company_admin` |
| `GET` / `POST` / `DELETE` | `/v1/invites`, `/v1/invites/{invite_id}` | Manage pending tenant invite tokens | `company_admin` |
| `POST` | `/v1/invites/accept` | Accept invite token and create active user session | Public |

#### Documents, Ingestion & Background Jobs
| Method | Route | Purpose | Auth Requirement |
| :--- | :--- | :--- | :--- |
| `POST` | `/documents/upload` | Upload TXT/PDF/DOCX/PPTX/CSV via `multipart/form-data` or raw bytes + `X-Filename` | `company_admin`, `member` |
| `POST` | `/v1/uploads` | Upload document via raw binary request body + `X-Filename` | `company_admin`, `member` |
| `POST` | `/v1/documents` | Direct JSON text ingestion (`{ title, text }`) | `company_admin`, `member` |
| `GET` | `/documents`, `/v1/documents` | List caller's tenant documents (`limit`, `offset`) | Any tenant role |
| `GET` | `/documents/{document_id}`, `/v1/documents/{document_id}` | Reconstruct document detail (`id`, `title`, `text`) | Any tenant role |
| `GET` | `/v1/documents/{doc}/metadata`, `/v1/documents/{doc}/status` | Return ingestion status, filename, MIME, byte/page counts, chunk count, metadata | Any tenant role |
| `POST` | `/v1/documents/{doc}/index` | Index an unindexed legacy document | `company_admin`, `member` |
| `DELETE` | `/documents/{document_id}`, `/v1/documents/{document_id}` | Atomically delete document, chunks, passages, postings, jobs, and invalidate cache | `company_admin`, `member` |
| `POST` | `/v1/jobs` | Enqueue asynchronous ingestion job (`202 Accepted`) | `company_admin`, `member` |
| `GET` | `/v1/jobs`, `/v1/jobs/{job_id}` | List tenant ingestion jobs or inspect single job status | Any tenant role |

#### Search, Q&A, Usage & Health
| Method | Route | Purpose | Auth Requirement |
| :--- | :--- | :--- | :--- |
| `POST` | `/v1/search` | Hybrid/dense/BM25 chunk search (`top-k`, default `k=3`) with score provenance | Any tenant role |
| `POST` | `/query` | Ask question; returns `answer`, `sources`, `status`, `citations`, `usage` | Any tenant role |
| `POST` | `/v1/ask` | Ask question; returns `AskResponse` (`evidence_status`, `citations`, `usage`) | Any tenant role |
| `GET` | `/v1/usage`, `/v1/usage/llm` | Tenant rate-limit counters / LLM token & cost accounting summary | `company_admin` |
| `GET` | `/health` | Check DB connectivity and Redis ping (if configured) | Public |
| `GET` | `/v1/system/health` | Tenant-scoped job queue & stale-lease health summary | `company_admin` |

#### Platform Governance (`/v1/platform/*`)
| Method | Route | Purpose | Auth Requirement |
| :--- | :--- | :--- | :--- |
| `POST` / `POST` / `GET` | `/v1/platform/login`, `/logout`, `/me` | Authenticate & inspect `system_owner` session | Public (`login`) / `system_owner` |
| `GET` / `POST` | `/v1/platform/tenants` | List companies (counts only, zero document content) / create company + pending admin | `system_owner` |
| `PATCH` / `DELETE` | `/v1/platform/tenants/{tenant_id}/status`, `/{tenant_id}` | Suspend/reactivate or delete a tenant | `system_owner` |
| `GET` / `POST` | `/v1/platform/tenants/{tenant_id}/users`, `.../company-admin/replace` | Inspect company user roster metadata or replace Company Admin | `system_owner` |
| `GET` | `/v1/platform/audit`, `/v1/platform/health`, `/v1/platform/llm/health` | Platform audit trail, worker Redis heartbeat, and LLM circuit breaker health | `system_owner` |

### Key Request and Response Examples

**1. Upload Document (`POST /documents/upload`)**

```sh
curl -X POST http://127.0.0.1:8000/documents/upload \
  -H "Authorization: Bearer <access_token>" \
  -F "file=@hr_policy.txt;type=text/plain"
```

Response (`201 Created`):

```json
{
  "document_id": "2c8b0f74-2c12-5625-9328-6b235a7e67d1",
  "status": "indexed",
  "chunks": 4
}
```

**2. Ask a Question (`POST /query` and `POST /v1/ask`)**

```sh
curl -X POST http://127.0.0.1:8000/query \
  -H "Authorization: Bearer <access_token>" \
  -H "Content-Type: application/json" \
  -d '{"question": "What is the notice period for resignation?"}'
```

`POST /query` Response (`200 OK`):

```json
{
  "answer": "The notice period for resignation is 30 calendar days.",
  "sources": [
    {
      "document_id": "2c8b0f74-2c12-5625-9328-6b235a7e67d1",
      "chunk_id": "9a1f88f2-92d4-55d8-b4d0-6f7ec77e45f1",
      "source": "hr_policy.txt",
      "page_number": 1,
      "excerpt": "Resignation notice period is 30 calendar days for all full-time staff."
    }
  ],
  "status": "answered",
  "citations": [
    {
      "document_id": "2c8b0f74-2c12-5625-9328-6b235a7e67d1",
      "document_title": "hr_policy.txt",
      "chunk_id": "9a1f88f2-92d4-55d8-b4d0-6f7ec77e45f1",
      "page_number": 1,
      "excerpt": "Resignation notice period is 30 calendar days for all full-time staff."
    }
  ],
  "insufficient_evidence": false,
  "evidence_status": "supported",
  "retrieved_chunk_count": 3,
  "model": "qwen2.5:3b",
  "usage": {
    "input_tokens": 312,
    "output_tokens": 24
  }
}
```

*(Note: `/v1/ask` returns `AskResponse`, containing `answer`, `citations`, `insufficient_evidence`, `evidence_status`, `retrieved_chunk_count`, `model`, and `usage`.)*

**3. Common Error Responses**
- `401 Unauthorized`: Missing, expired, or invalid bearer token (`Valid tenant credential required`).
- `403 Forbidden`: Insufficient RBAC role (`Write permission required` for `reader`; `Company admin role required` for admin routes) or `must_change_password` pending.
- `404 Not Found`: Document does not exist or belongs to a different tenant (indistinguishable cross-tenant response).
- `409 Conflict`: `DUPLICATE_DOCUMENT` when identical SHA-256 file bytes are already indexed for the tenant.
- `413 Payload Too Large`: Exceeds `QA_MAX_BYTES` (`4 MB`) or `QA_MAX_CHARS` (`500,000`).
- `415 Unsupported Media Type`: Disallowed extension/MIME combination (`UNSUPPORTED_FILE_TYPE`).
- `422 Unprocessable Entity`: Validation failure, blank/corrupt/encrypted/unextractable file (`EMPTY_EXTRACTION`, `INVALID_FILE_CONTENT`), non-searchable query, or invalid payload field (`extra="forbid"`).
- `429 Too Many Requests`: Sliding-window rate limit exceeded.
- `503 Service Unavailable`: Upstream LLM/embedding/storage/Redis temporarily unavailable.

---

## Retrieval and RAG Design

1. **Extraction & Chunking (`app/extraction.py`):** Validates magic bytes, UTF-8 encoding, archive compression bounds, PDF page limits (`<= 250`), PPTX slide limits (`<= 500`), and CSV delimiter/header consistency before splitting pages with `RecursiveChunker` (`chunk_size = 1000`, `overlap = 120`).
2. **Contextual Retrieval & Embeddings (`app/ingestion.py`, `app/embeddings.py`):** When `QA_CONTEXTUAL_RETRIEVAL=1`, each chunk indexes an enriched contextual prefix (`[Document: <title> | Page: <n> | <metadata>] <prev_excerpt> <content>`) while storing clean unprefixed text in `passages.content`. `embed_batches()` verifies `768`-d vectors from `OllamaEncoder` (`nomic-embed-text`) and L2-normalizes them before storage.
3. **Dense + BM25 + RRF (`app/retrieval.py`):** Runs vector cosine scoring alongside normalized BM25 postings, supports metadata filters (`title`, `filename`, `media_type`), and fuses candidate lists with weighted **Reciprocal Rank Fusion (`rrf_k = 60`)**.
4. **Query Transformation & Reranking (`app/query_transform.py`, `app/reranking.py`):** Corrects typos grounded in tenant corpus terms (`QA_TYPO_CONFIDENCE_THRESHOLD = 0.78`) without corrupting IDs/acronyms, expands domain synonyms, and re-scores top hits using `LexicalCrossEncoderReranker` (default deterministic CPU scorer) or isolated `HuggingFaceCrossEncoderReranker`.
5. **Context Assembly & Prompt Injection Defense (`app/answering.py`):** `ContextBuilder` budgets context tokens (`QA_CONTEXT_TOKENS = 3000`), deduplicates near-identical chunks, limits chunks per document, strips instruction-injection sentences matching `INSTRUCTION`, and filters records marked `metadata.status = superseded`.
6. **Structured Generation, Citation & Groundedness Verification (`app/structured_output.py`, `app/answering.py`):** Enforces JSON schema compliance (`AnswerRequest` with `evidence_chunk_ids` restricted to selected chunks), reconciles citations in PostgreSQL (`CitationValidator`), computes verified arithmetic operations when applicable (`app/numerical.py`), and checks sentence-level lexical/numeric alignment (`GroundednessEvaluator`) before deciding `supported`, `partially_supported`, `conflicting`, or `insufficient_evidence`.
7. **Confidence & Conflict Abstention (`app/confidence.py`):** Combines calibrated dense, BM25, RRF, reranker, and query-coverage scores (`assess_confidence`), flags contradictory numeric claims (`detect_conflict`) and ambiguous queries (`detect_ambiguity`), and forces abstention rather than returning speculative prose. While these guardrails substantially reduce unsupported claims, hallucinations cannot be guaranteed to be completely eliminated with open-weight or hosted generative models.

---

## Multi-Tenancy and Security

- **Server-Derived Tenant Context:** Tenant IDs in client requests (`tenant_id` fields) are rejected (`extra="forbid"`) or ignored; every tenant operation uses the `tenant_id` resolved server-side from the authenticated session digest.
- **Role-Based Access Control:** Enforces `system_owner` (isolated to `/v1/platform/*`), `company_admin`, `member`, and `reader` permissions across API dependencies and Next.js navigation/BFF routes.
- **PostgreSQL Forced Row-Level Security (`migrations/versions/0005_rls_hardening.py`, `0008_...`):** Enables `ENABLE ROW LEVEL SECURITY` and `FORCE ROW LEVEL SECURITY` across tenant-scoped tables (`documents`, `chunks`, `ingestion`, `passages`, `postings`, `accounts`, `sessions`, `jobs`, `llm_usage`, `invites`, `tenant_key_sessions`). Pooled connections run under non-superuser `qa_app` (`NOSUPERUSER NOBYPASSRLS IN ROLE qa_runtime_role`) with transaction-local `SELECT set_config('app.tenant_id', %s, true)` cleared on every transaction. Authentication lookups (`qa_auth_session`, `qa_auth_login`) and worker claims (`qa_claim_job`) run via narrowly scoped `SECURITY DEFINER` PostgreSQL functions with locked `search_path = pg_catalog, public`.
- **Query-Time Tenant Isolation & Fail-Closed Health Checks:** All repository queries execute inside transaction-scoped tenant sessions, and `GET /health?verify_embeddings=true` validates live PostgreSQL, Redis, and Ollama `nomic-embed-text` (`768`-d) readiness without silent fallback.
- **Secure Deletion:** Deleting a document removes its `jobs`, `postings`, `passages`, `ingestion`, `chunks`, and `documents` rows transactionally under tenant scoping, increments `corpus_version`, and evicts `AskCache` entries cleanly.
- **Credentials & Cookies:** Passwords use Argon2id (`PasswordHasher`) with minimum 12-character validation on account creation/activation/reset and enforced `must_change_password` gates; API keys and session secrets are never committed (`.env` is gitignored, `validate_runtime_environment` blocks weak/placeholder secrets in production).

---

## Testing and Evaluation

### Running Automated Tests

```sh
# Full deterministic backend suite (mock LLM; runs PG RLS & Redis tests when available)
QA_ENV=test QA_LLM_PROVIDER=mock QA_TEST_REDIS_URL=redis://127.0.0.1:6379/0 .venv/bin/pytest -rs -q

# Targeted suites
.venv/bin/pytest tests/test_postgres_security.py -v    # PostgreSQL Forced RLS, pooling, backup/restore
.venv/bin/pytest tests/test_remediation.py -v          # Groundedness, Redis recovery/TTL, Alembic, RBAC delete
.venv/bin/pytest tests/test_auth_security.py tests/test_answer_security.py -v
.venv/bin/pytest tests/test_remediation_p1_p6.py -v    # Corpus versioning, neighbor ranking, citations

# Live LLM smoke tests (requires running local Ollama or OpenAI endpoint)
QA_RUN_LIVE_LLM=1 QA_LLM_PROVIDER=local QA_LLM_MODEL=qwen2.5:3b QA_LLM_BASE_URL=http://127.0.0.1:11434/v1 \
  .venv/bin/pytest tests/test_live_llm.py -v

# Frontend tests (Vitest + Testing Library, mocked apiClient)
cd frontend && npm test
```

Latest observed test runs:
- **Backend `pytest -rs -q`:** `144 passed, 2 skipped` (`tests/test_live_llm.py` skipped unless `QA_RUN_LIVE_LLM=1`).
- **Frontend `vitest run`:** `20 passed (20)` in `src/__tests__/app.test.tsx`.

### Evaluation Benchmarks (`evaluation/`)

All evaluation scripts run from the repository root (`python -m evaluation.<module>`):

| Benchmark | Command | Mode / Notes | Observed Metrics |
| :--- | :--- | :--- | :--- |
| **Typo Tolerance (`evaluation/typo_eval.py`)** | `.venv/bin/python -m evaluation.typo_eval` | Offline deterministic `MockLLMProvider` (`27` cases, before vs. after) | Before: `recall@5=0.9167`, `mrr=0.8993`, `grounded_acc=0.6667`, `abstention_prec=0.2727` -> After: `recall@5=1.0`, `mrr=1.0`, `grounded_acc=1.0`, `abstention_prec=1.0`, `citation_validity=1.0` |
| **Phase 6 RAG Suite (`evaluation/phase6_eval.py`)** | `.venv/bin/python -m evaluation.phase6_eval --tracks mock` | Offline `MockLLMProvider` (`27` cases); optional `hosted_model` / `local_model` tracks | `answer_correctness=1.0`, `faithfulness=1.0`, `groundedness=1.0`, `citation_precision=0.9691`, `citation_correctness=1.0`, `citation_completeness=1.0`, `abstention_accuracy=1.0`, `recall@k=1.0`, `mrr=1.0` |
| **3-Company Multi-Format (`evaluation/three_company_eval.py`)** | `.venv/bin/python -m evaluation.three_company_eval` | `MockLLMProvider`; uses `QA_DEMO_PACK_ROOT` / local pack if present, or built-in deterministic CI fixtures (`9` docs across 3 tenants) | Local pack after: `recall@5=1.0`, `mrr=0.9667`, `grounded_acc=1.0`, `faithfulness=1.0`. Built-in CI fixtures after: `recall@5=1.0`, `mrr=0.9667`, `grounded_acc=1.0`, `faithfulness=1.0` |
| **Retrieval Modes (`evaluation/run.py`)** | `.venv/bin/python -m evaluation.run --k 3` | Dense vs. BM25 vs. Hybrid RRF | Dense `recall=1.0, mrr=1.0`; BM25 `recall=0.7917, mrr=0.8333`; Hybrid `recall=1.0, mrr=1.0` |
| **Ablation Quality (`evaluation/quality.py`)** | `.venv/bin/python -m evaluation.quality dense bm25 hybrid transform neighbors` | `MockLLMProvider` ablation across strategies | `transform`: `recall=1.0, mrr=1.0, ndcg=1.0, abstention=0.9167, correct=0.9167, citation_correctness=1.0` |
| **Live Ollama End-to-End (`evaluation/live_ollama_eval.py`)** | `.venv/bin/python -m evaluation.live_ollama_eval` | Live local LLM (e.g. `qwen2.5:3b`) across 5 formats | Requires active Ollama daemon; outputs live latency (`p50`/`p95`), correctness, faithfulness, citation precision |

> **Important Distinction:** High offline scores from `MockLLMProvider` verify retrieval ranking, deduplication, abstention gates, schema validation, and citation checking deterministically without generative variance. Live generative quality depends on the configured LLM (`qwen2.5:3b`, `gpt-4o-mini`, etc.) and confidence threshold.

---

## CI/CD and Quality Checks

GitHub Actions (`.github/workflows/ci.yml`) runs two parallel jobs on every push and pull request:

1. **`backend` (`ubuntu-latest` + Redis 7 service + PostgreSQL binaries):**
   - `python -m pip install -r requirements-dev.lock` & `python -m pip install --no-deps -e .`
   - `ruff check app/ evaluation/ tests/`
   - `mypy` & `alembic heads` (`0010_corpus_version`)
   - `pytest -rs -q`, `pytest tests/test_postgres_security.py -v`, `pytest tests/test_remediation.py -v`
   - Offline benchmarks: `evaluation.typo_eval`, `evaluation.three_company_eval`, `evaluation.phase6_eval --tracks mock`, `evaluation.run --k 3`, `evaluation.quality dense bm25 hybrid transform neighbors`
2. **`frontend` (`ubuntu-latest`, Node 20):**
   - `npm ci`, `npm run lint` (`eslint .`), `npm run typecheck` (`tsc --noEmit`), `npm test` (`vitest run`), `npm run build` (`next build`)

Local static verification commands additionally verified:

```sh
.venv/bin/python -m compileall -q app evaluation migrations scripts tests
.venv/bin/ruff check .
.venv/bin/mypy
.venv/bin/mypy --check-untyped-defs
npx --yes pyright
```

---

## Screenshots and Demo

No static image screenshots are bundled in this repository. To inspect the running application end-to-end:

1. **Seed or start services:** Start FastAPI (`127.0.0.1:8000`), the background worker (`python -m app.jobs`), and Next.js (`127.0.0.1:3000`). Run `.venv/bin/python -m scripts.demo_setup --demo-dir data/demo` (or log in with your configured tenant credentials).
2. **Sign In:** Navigate to `http://127.0.0.1:3000/login`, enter tenant name, username, and password, and verify the workspace loads `/dashboard`. (Platform governance is isolated at `http://127.0.0.1:3000/platform/login`.)
3. **Upload & Process Documents:** Open `/documents`, upload TXT, PDF, DOCX, PPTX, or CSV files via synchronous upload or async job mode, and observe status transitions (`Queued -> Processing -> Indexed`).
4. **Ask & Review Citations:** Open `/ask`, submit factual, numerical, or cross-document questions, inspect the confidence/evidence badge (`Supported`, `Partially Supported`, `Conflicting`, or `Insufficient Evidence`), and expand cited chunk previews with source document names and page numbers.
5. **Verify Tenant Isolation & Deletion:** Attempt to inspect or delete a document ID belonging to another tenant (`404 Not Found`), or delete a document from your tenant and re-query the previously grounded fact to confirm it now abstains (`insufficient_evidence`).

---

## Known Limitations

- **No OCR for Scanned PDFs:** `pypdf` extracts embedded text streams only; image-only or encrypted PDFs are rejected (`422 EMPTY_EXTRACTION` / `INVALID_FILE_CONTENT`).
- **Restricted Role Separation & RLS:** Production and local PostgreSQL deployments must run `uvicorn` and `python -m app.jobs` as the non-superuser `qa_app` role (never schema owner `qa` / `qa_migrator`) so `FORCE ROW LEVEL SECURITY` cannot be bypassed.
- **Heuristic Inline Citation Anchoring:** Inline `[1]`, `[2]` sentence markers are attached post-generation by overlap matching against verified retrieved chunks; complex multi-hop synthesis with small 3B local models (`qwen2.5:3b`) is less reliable than larger hosted models.
- **External Runtime Dependencies in Optional Paths:** Live hosted LLM verification (`OPENAI_API_KEY`), isolated HuggingFace cross-encoder scoring (`torch`/`transformers` in `app/pair_score.py`), Locust load tests, and full multi-container Docker Compose runtime depend on external credentials/services/packages not bundled in `requirements-dev.lock`.
- **Browser Testing Scope:** Automated frontend tests (`20` Vitest specs) verify UI components, forms, RBAC gating, and BFF proxy helpers using mocked API clients; live browser UI testing is performed manually.

---

## Roadmap

The following enhancements are **planned** and not yet implemented:
- **Planned:** OCR text-extraction fallback (e.g., Tesseract or Vision OCR) for scanned image-only PDFs.
- **Planned:** Server-Sent Events (SSE) token streaming from `/v1/ask` and `/query` to the Ask UI.
- **Planned:** Enterprise SSO (OIDC/SAML) tenant identity federation.
- **Planned:** End-to-end Playwright browser regression workflow in GitHub Actions against Docker Compose.

---

## License and Contribution

### License
This repository currently has **no declared license** (no `LICENSE` file is present). Unless an explicit license is added by the repository owner, all rights remain reserved by the author.

### Contributing & Reporting Issues
1. Fork or branch from `main` cleanly and verify `.env` or local `data/` files remain untracked.
2. Run static and automated checks before opening a pull request:
   - `.venv/bin/ruff check .`
   - `.venv/bin/mypy` and `npx --yes pyright`
   - `.venv/bin/pytest -rs -q`
   - `cd frontend && npm run lint && npm run typecheck && npm test`
3. Open a GitHub Issue with reproduction steps, environment variables (redacted), and relevant structured logs without exposing credentials or tenant documents.
