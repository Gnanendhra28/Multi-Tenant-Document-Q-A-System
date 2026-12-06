# Assessment Scorecard — Multi-Tenant Document Q&A System

**Assessment Date:** 2026-12-06  
**Assessment Mode:** Read-only independent engineering & security audit (no browser automation)  
**Overall Score:** **8.53 / 10** (`8.5 / 10`)  
**Final Verdict:** **Good** (meets all core assignment requirements with strong multi-tenant security and automated verification; held below `9.0` by a small set of medium-severity cache-versioning, top-3 neighbor eviction, static typing coverage, and legacy evaluation script gaps).

---

## 1. Weighted Scorecard

| Criterion | Weight | Raw Score (/10) | Weighted Score | Status |
|---|---:|---:|---:|---|
| 1. Document Upload and Chunking | 20% | 9.0 | 1.800 | Verified & Passing (minor schema/OCR gaps) |
| 2. Keyword Search and Top-3 Results | 20% | 8.5 | 1.700 | Verified & Passing (neighbor replacement & punctuation edge cases) |
| 3. Tenant Isolation and Deletion | 25% | 8.5 | 2.125 | Verified & Passing (cache count collision risk; live Redis unverified) |
| 4. Answers and Citations | 20% | 8.5 | 1.700 | Verified & Passing (heuristic `[1]` placement; 1/18 live small-LLM miss) |
| 5. Code Quality, README and Tests | 15% | 8.0 | 1.200 | Verified & Passing (partial `mypy` scope; 2 broken legacy eval scripts) |
| **Total** | **100%** | — | **8.525 (`8.5 / 10`)** | **Good** |

### Weighted Formula Verification

$$\text{Overall Score} = (9.0 \times 0.20) + (8.5 \times 0.20) + (8.5 \times 0.25) + (8.5 \times 0.20) + (8.0 \times 0.15) = 1.80 + 1.70 + 2.125 + 1.70 + 1.20 = 8.525$$

---

## 2. Evidence Summary & Deductions

### 1. Document Upload and Chunking — `9.0 / 10` (`-1.0`)
- **Supporting Evidence:**
  - Single authoritative format registry `DOCUMENT_FORMAT_REGISTRY` supporting `.txt`, `.pdf`, `.docx`, `.pptx`, and `.csv` (`app/extraction.py`).
  - Unsupported formats and invalid MIME/signatures fail cleanly with HTTP `415` (`UNSUPPORTED_FILE_TYPE`) or `422` (`INVALID_FILE_CONTENT`), plus OOXML archive zip-bomb / path-traversal checks and isolated PDF subprocess execution (`app/pdf_worker.py`).
  - `RecursiveChunker` splits pages with configurable `chunk_size` (default `1000`) and `overlap` (default `120`), preserving paragraph/sentence/word bounds and page offsets.
  - Supports both synchronous upload (`POST /v1/uploads`, `POST /documents/upload` with stdlib `multipart/form-data` + raw binary) and durable DB-backed worker (`POST /v1/jobs`, `app/jobs.py`), with SHA-256 deduplication and atomic rollback.
- **Deductions:**
  - `-0.5`: Storage schema uses normalized `passages.id` + `documents.title` / `ingestion.filename` instead of literal `chunk_id` and `source` columns inside `passages` (mapped at the API response layer).
  - `-0.25`: Image-only/scanned PDFs return `422 Empty extraction` (no OCR support).
  - `-0.25`: `RequestLimits` allows a +64 KB multipart overhead on `POST /documents/upload` while `POST /v1/uploads` remains raw-binary only.

### 2. Keyword Search and Top-3 Results — `8.5 / 10` (`-1.5`)
- **Supporting Evidence:**
  - Genuine BM25 implementation (`bm25()` in `app/retrieval.py`) over tenant-scoped inverted `postings` (`idf`, term frequency, and `token_count` length normalization with `k1=1.2`, `b=0.75`).
  - Tenant filtering (`WHERE t.tenant_id = ?` and Postgres RLS) happens inside SQL before candidate ranking.
  - Deterministic ranking and tie-breaking by `(-score, chunk_id)`.
  - Default `k=3` / `top_k=3` across `Search.k`, `Retrieval.search`, `Ask.top_k`, `RAGOrchestrator.ask`, and frontend search/ask callers; verified by `test_3_search_exact_employee_id_finds_matching_chunk`.
  - Typo-tolerant query transformation improves `evaluation.typo_eval` `recall_at_5` from `0.875` to `1.0` with `false_correction_rate = 0.0`.
- **Deductions:**
  - `-0.75`: When `refinement.neighbors=True` and `k=3`, `Retrieval.search` replaces the 3rd-ranked hit with a `score=0.0` neighbor chunk of hit 1 (`hits[:k-1] + [neighbor]`).
  - `-0.50`: Punctuation-only queries (e.g., `"???"`) return `[]` in `method="bm25"`, but produce a unit vector `[1.0, 0.0, ...]` in `LocalEncoder` causing `method="hybrid"` to return arbitrary dense hits.
  - `-0.25`: Tokenizer `re.findall(r"[^\W_]+", ...)` splits underscore tokens (`EMP_102` -> `emp`, `102`) without indexing the intact identifier.

### 3. Tenant Isolation and Deletion — `8.5 / 10` (`-1.5`)
- **Supporting Evidence:**
  - Tenant identity derives strictly from authenticated bearer tokens / `HttpOnly` BFF proxy sessions (`app/auth.py::install_auth`); `ConfigDict(extra="forbid")` rejects spoofed `tenant_id` fields (`422`).
  - PostgreSQL `FORCE ROW LEVEL SECURITY` (`qa_runtime_role`, non-superuser) and transaction-local `app.tenant_id` (`app/postgres.py`, `migrations/versions/0005_rls_hardening.py`) verified passing in `tests/test_postgres_security.py`.
  - `DELETE /documents/{document_id}` and `DELETE /v1/documents/{document_id}` enforce `reader` `403`, cross-tenant `404`, and atomically remove `jobs`, `postings`, `passages`, `ingestion`, `chunks`, and `documents`.
- **Deductions:**
  - `-0.75`: **Count-only cache key versioning (`AskCache._version` and `infrastructure.usage`)**: Using `(count(documents), count(ingestion), count(passages))` can collide after deleting a document and indexing a replacement document with matching row/passage counts within TTL (`60s`).
  - `-0.75`: Real Redis cache/rate-limiting (`tests/test_remediation.py::test_redis_...` skipped) and live Docker Compose Postgres+Redis runtime were blocked/not verified in this environment; SQLite mode lacks DB-native RLS.

### 4. Answers and Citations — `8.5 / 10` (`-1.5`)
- **Supporting Evidence:**
  - `GroundednessEvaluator`, `CitationValidator`, deterministic numerical calculation checks, conflict detection, and abstention (`insufficient_evidence`) verified across offline and live Ollama suites.
  - Inline `[1]`, `[2]` source tags are attached to supported claims and mapped 1-to-1 to verified `citations` / `sources`.
  - Live Ollama (`qwen2.5:3b`) `tests/test_live_llm.py` (`2/2` passed) and `evaluation.live_ollama_eval` (`17/18` correct, `1.0` `faithfulness`, `1.0` `citation_precision`, `1.0` `recall_at_5`).
- **Deductions:**
  - `-0.75`: Post-hoc inline `[1]` tag attachment uses lexical/numeric overlap heuristics per sentence/bullet rather than LLM-emitted per-clause provenance.
  - `-0.50`: Live Ollama `qwen2.5:3b` still exhibited `1` false abstention out of `18` queries (`ns_pdf_role` in `live_ollama_eval.py`) despite rank-1 retrieval.
  - `-0.25`: OpenAI hosted-model track unverified (`OPENAI_API_KEY` unavailable).

### 5. Code Quality, README and Tests — `8.0 / 10` (`-2.0`)
- **Supporting Evidence:**
  - Clean modular layout, `ruff check` (`0` errors), `126 passed` backend `pytest` (+ `2/2` live Ollama pytest passing), `20 passed` Vitest (`tsc --noEmit` clean, `0` ESLint errors).
  - Accurate `README.md`, `requirements.txt`, and sanitized `.env.example` validated against `Settings`.
- **Deductions:**
  - `-0.75`: `mypy` in `pyproject.toml` checks only `7` of `29` modules in `app/`; major core modules (`main.py`, `api.py`, `auth.py`, `extraction.py`, `retrieval.py`, `answering.py`, `jobs.py`) are excluded from type checking.
  - `-0.75`: Legacy evaluation scripts `evaluation/run.py` and `evaluation/quality.py` fail with `sqlite3.OperationalError: table tenants has 5 columns but 3 values were supplied`.
  - `-0.50`: Frontend Vitest suite mocks `apiClient` and no real browser E2E or production-compose test ran in this session; `usage/page.tsx` and `documents/page.tsx` retain 2 ESLint warnings.
