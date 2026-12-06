# Technical Findings — Independent Assignment Review

**Assessment Date:** 2026-12-06  
**Scope:** Read-only code, schema, test, evaluation, and configuration audit across the 5 assignment criteria.

---

## Criterion A — Document Upload and Chunking

### Expected Behavior
Accept TXT, PDF, DOCX, PPTX, and CSV; extract text cleanly; reject unsupported formats with clear messages; chunk text to fixed size with overlap; store chunks with `tenant_id`, `document_id`, `chunk_id`, `source`, and `content`.

### Actual Implementation
- **Validation & Format Registry:** `DOCUMENT_FORMAT_REGISTRY`, `validate_upload_request()` (`app/extraction.py:66-148`) enforce extension, MIME, byte limit (`Settings.max_bytes`, default `4_194_304`), non-empty body, and safe filenames. Unsupported types raise `PipelineError(415, "Unsupported filename and media type combination", code="UNSUPPORTED_FILE_TYPE")`.
- **Format Extractors:**
  - `PlainText`: UTF-16 BOM and UTF-8-SIG decoding, control-char rejection.
  - `IsolatedPdfText` / `PdfText` (`app/pdf_worker.py`): 20s timeout subprocess extraction with `pypdf`, 250-page cap, rejects encrypted PDFs.
  - `DocxText` / `PptxText`: `_validate_ooxml_archive` protects against OLE2 legacy formats, ZIP bombs (`50 MiB` uncompressed limit, `>100x` ratio check), and path traversal; preserves headings, tables (`Table Row N: col=val`), slides, and speaker notes.
  - `CsvText`: Auto-detects delimiters (`,`, `;`, `\t`, `|`), normalizes malformed columns, groups rows into ~800-char pages.
- **Chunking & Persistence:** `RecursiveChunker` (`app/extraction.py:794-821`) splits pages using `chunk_size` (`1000`) and `overlap` (`120`) on paragraph -> sentence -> whitespace -> hard boundaries. `Ingestion.persist()` (`app/ingestion.py:90-157`) stores readback `chunks` and `SQLiteIndex.write()` persists retrieval rows in `passages` (`tenant_id`, `id`, `document_id`, `position`, `page`, `start_offset`, `end_offset`, `content`, `token_count`, `vector`) + `postings` atomically with SHA-256 fingerprint deduplication.
- **Upload APIs:** Both `/v1/uploads` (raw binary) and `/documents/upload` (multipart/form-data via stdlib `email.parser` + raw binary) plus async `/v1/jobs` worker pipeline (`app/jobs.py`).

### Tests Executed & Results
- `tests/test_extraction.py`, `tests/test_document_formats.py`, `tests/test_remediation.py`, `tests/test_mandatory_cases.py`: **Verified & Passing** (`126 passed` overall).

### Findings & Limitations
1. **[Low] Storage Schema Column Naming vs Assignment Spec:** `passages` names the chunk ID `id` and stores source filename normalized in `documents.title` and `ingestion.filename` rather than literal `chunk_id` and `source` columns inside `passages` (though `POST /query` and `POST /v1/search` expose `chunk_id`, `source`/`title`).
   - *Recommendation:* Keep normalized SQL schema or document the explicit `passages` + `documents`/`ingestion` join mapping cleanly in API docs.
2. **[Low] No OCR for Image-Only PDFs:** Scanned PDFs with no text stream trigger `422 EMPTY_EXTRACTION`.
   - *Recommendation:* Document as a known limitation or add optional OCR preprocessing if scanned PDFs become in scope.
3. **[Low] Multipart Limit Handling Difference:** `RequestLimits` (`app/api.py:97-105`) adds `+65_536` bytes for multipart headers on `/documents/upload`, whereas `/v1/uploads` remains raw-binary only.

---

## Criterion B — Keyword Search and Top-3 Results

### Expected Behavior
Genuine keyword search (TF-IDF/word-matching/BM25), returning the top 3 most relevant chunks scoped to caller's tenant.

### Actual Implementation
- **BM25 Lexical Search:** `bm25()` (`app/retrieval.py:68-93`) queries tenant-scoped `postings` and `passages`, computing IDF (`log1p((total - df + 0.5) / (df + 0.5))`) and length-normalized TF (`k1=1.2`, `b=0.75`).
- **Tokenization & Typo Tolerance:** `tokens()` (`app/embeddings.py:13-14`) uses `re.findall(r"[^\W_]+", text.casefold())`. `QueryTransformer` (`app/query_transform.py`) corrects typos against bounded tenant postings vocabulary (`_load_tenant_vocab`).
- **Ranking & Top-3:** `rank()` (`app/retrieval.py:96-108`) fuses dense + BM25 via RRF (`method="hybrid"`) or returns raw BM25 scores (`method="bm25"`), breaking ties deterministically on `chunk_id`. `Search.k`, `Retrieval.search(..., k=3)`, `Ask.top_k`, `RAGOrchestrator.ask(..., top_k=3)`, and UI calls default to `3`.

### Tests Executed & Results
- `tests/test_ranking.py`, `tests/test_typo_tolerance.py`, `tests/test_mandatory_cases.py::test_3_search_exact_employee_id_finds_matching_chunk`: **Verified & Passing** (`typo_eval`: `recall_at_5=1.0`, `mrr=1.0`, `false_correction_rate=0.0`).

### Findings & Limitations
1. **[Medium] `neighbors=True` Evicts 3rd Ranked Document When `k=3`:** In `app/retrieval.py:371-372`, when `len(hits) == k` (`k=3`) and `options.neighbors=True` (default in the `/ask` UI), `hits = hits[: k - 1] + [neighbor]` overwrites the 3rd-highest-scoring relevant chunk with a `score=0.0` adjacent chunk from `hits[0]`.
   - *Recommendation:* Keep top `k` ranked hits intact or reserve neighbor expansion without evicting distinct high-scoring hits above a minimum score threshold.
2. **[Low/Medium] Punctuation-Only Queries in Hybrid Mode:** Queries like `"???"` pass `min_length=1`; `bm25()` cleanly returns `[]`, but `LocalEncoder.embed(["???"])` (`app/embeddings.py:47-48`) sets `vector[0] = 1` fallback so `method="hybrid"` returns dense fallback chunks.
   - *Recommendation:* Reject queries whose normalized token list is empty (`422`) or skip dense scoring when `tokens(query)` is empty.
3. **[Low] Underscore Token Splitting:** `re.findall(r"[^\W_]+", ...)` splits `EMP_102` into `["emp", "102"]`, losing exact compound token specificity in BM25.

---

## Criterion C — Tenant Isolation and Deletion

### Expected Behavior
Server-side tenant derivation from login token only; strict tenant scoping on all list/search/Q&A calls; deletion permanently removes documents and chunks from every retrieval path.

### Actual Implementation
- **Authentication & Spoof Prevention:** `install_auth()` (`app/auth.py:118-208`) hashes Bearer tokens (`digest`) against active `sessions` / `qa_auth_session`. Request schemas (`DocumentInput`, `Search`, `Ask`) enforce `ConfigDict(extra="forbid")` (`422` on extra `tenant_id` in body).
- **Database Enforcement:** PostgreSQL uses `FORCE ROW LEVEL SECURITY` across all 10+ tenant tables under non-superuser `qa_runtime_role` (`migrations/versions/0005_rls_hardening.py` + `0008`/`0009`) with transaction-local `set_config('app.tenant_id', ..., true)` reset per transaction (`app/postgres.py:73-79`). SQLite scopes every query with explicit `WHERE tenant_id = ?` and enforces composite foreign keys (`PRAGMA foreign_keys = ON`).
- **Deletion:** `DELETE /documents/{document_id}` and `DELETE /v1/documents/{document_id}` (`app/main.py:132-170`) block `reader` (`403`), return `404` across tenants, and atomically delete `jobs`, `postings`, `passages`, `ingestion`, `chunks`, and `documents`.

### Tests Executed & Results
- `tests/test_postgres_security.py`, `tests/test_auth_security.py`, `tests/test_remediation.py`, `tests/test_mandatory_cases.py`: **Verified & Passing**.
- `tests/test_remediation.py::test_redis_ask_cache_ttl_eviction_shutdown_and_stale_heartbeat`: **Blocked / Skipped** (`QA_TEST_REDIS_URL` not configured).

### Findings & Limitations
1. **[Medium] Count-Only Cache Versioning Collision Risk:** `AskCache._version()` (`app/usage_accounting.py:209-221`) and `usage()` (`app/infrastructure.py:116-118`) key cache entries by `(count(documents), count(ingestion), count(passages))`. Deleting a document with $N$ passages and uploading a replacement document with $N$ passages within `QA_CACHE_TTL` restores identical counts and collides on the cache key if caching is enabled (`QA_ASK_CACHE=1`).
   - *Recommendation:* Version `AskCache` and Redis `usage()` keys using a monotonic tenant epoch/sequence counter or aggregate `MAX(created_at)` + checksum / active cache invalidation on `DELETE` and `upload`.
2. **[Unverified] Live Redis & Multi-Container Docker Compose Stack:** Redis integration and `compose.yaml` end-to-end runtime were not exercised against running Redis/Postgres containers in this audit.
3. **[Low / Architectural] SQLite Dev Mode Lacks DB-Level RLS:** Local SQLite development mode enforces isolation in application SQL queries rather than DB policies (mitigated cleanly in PostgreSQL production deployments).

---

## Criterion D — Answers and Citations

### Expected Behavior
Build answers strictly from retrieved chunks; include source references such as `[1]` for each part; abstain clearly when no chunk is relevant.

### Actual Implementation
- **Orchestration & Grounding:** `RAGOrchestrator.ask()` (`app/answering.py:927-1445`) runs hybrid retrieval, `ContextBuilder`, `assess_confidence` + `detect_conflict`, deterministic numerical verification (`app/numerical.py`), `AnswerGenerator`, `CitationValidator().validate(..., db=db, tenant=tenant)`, and `GroundednessEvaluator`.
- **Inline Citations:** `_attach_inline_citations()` (`app/answering.py:846-868`) attaches `[1]`, `[2]` tags to each supported sentence/bullet based on `_best_citation_indices()`, and `POST /query` maps citations into `sources: [{document_id, chunk_id, source, page_number, excerpt}]` with `status: "answered"` (`"insufficient_evidence"` on abstention).
- **Abstention:** Unrelated or conflicting evidence triggers `insufficient_evidence=True`, `citations=[]`, and `"The available document evidence is insufficient to answer this question reliably."`.

### Tests Executed & Results
- `tests/test_answering.py`, `tests/test_answer_security.py`, `tests/test_mandatory_cases.py`: **Verified & Passing**.
- `QA_RUN_LIVE_LLM=1 pytest tests/test_live_llm.py -v`: **`2 passed in 25.78s`** (`qwen2.5:3b`).
- `evaluation.phase6_eval --tracks mock`: `1.0` correctness/faithfulness/abstention; `evaluation.live_ollama_eval` (`qwen2.5:3b`, earlier session observation re-verified via `test_live_llm.py`): `0.9444` correctness (1 false abstention on `ns_pdf_role`).

### Findings & Limitations
1. **[Low/Medium] Post-Hoc Heuristic Citation Placement:** `[1]`, `[2]` markers are attached after generation by token/number overlap against `citations` (`_best_citation_indices`) rather than emitted per sentence during generation; complex multi-clause sentences blending facts from multiple chunks rely on tie-breaking heuristics.
   - *Recommendation:* Optionally have the JSON schema accept claim-to-chunk mappings `{statement, chunk_id}` so `[N]` attribution comes directly from generation + verification.
2. **[Medium] Small Local LLM False Abstention (`qwen2.5:3b`):** Local 3B quantized inference occasionally abstains on verbose multi-role handbook sections (`ns_pdf_role` in `live_ollama_eval.py`).
3. **[Unverified] Hosted OpenAI Track:** Not verified (`OPENAI_API_KEY` not configured).

---

## Criterion E — Code Quality, README and Tests

### Expected Behavior
Clean separation of concerns, consistent validation and error handling, accurate `README.md` / dependencies / `.env.example`, and behavioral test coverage.

### Actual Implementation
- Clear module boundaries across `app/`, `migrations/`, `tests/`, `evaluation/`, and `frontend/`.
- Up-to-date `README.md`, `requirements.txt`, `requirements-dev.lock`, and placeholder-only `.env.example`.

### Checks Executed & Results
- `.venv/bin/ruff check app/ evaluation/ tests/`: **Passed** (`All checks passed!`).
- `.venv/bin/mypy`: **Passed** (`7 source files`, 0 issues).
- `.venv/bin/pytest -rs -q`: **`126 passed, 3 skipped`**.
- `cd frontend && npm run lint && npm run typecheck && npm test`: **Passed** (`0` ESLint errors / 2 warnings, `tsc --noEmit` clean, `20 passed` Vitest).

### Findings & Limitations
1. **[Medium] Narrow `mypy` & `ruff` Enforcement:** `pyproject.toml:33-41` restricts `mypy` to 7 of 29 `app/*.py` modules (`api.py`, `main.py`, `auth.py`, `extraction.py`, `retrieval.py`, `answering.py`, `jobs.py`, `platform_admin.py` are unchecked), and `ruff` selects only `["E9", "F"]` with unused-import/variable ignores in many test files.
   - *Recommendation:* Expand `mypy` file list incrementally to cover `app/extraction.py`, `app/retrieval.py`, `app/answering.py`, `app/api.py`, `app/main.py`, and `app/auth.py`.
2. **[Medium] Broken Legacy Evaluation Scripts:** `evaluation/run.py:25` and `evaluation/quality.py:45` execute 3-column `INSERT INTO tenants` statements that crash with `sqlite3.OperationalError: table tenants has 5 columns but 3 values were supplied`.
   - *Recommendation:* Update both scripts to call `create_tenant(path, ...)` like `typo_eval.py` and `three_company_eval.py`.
3. **[Low] Frontend Verification Boundaries:** Vitest tests (`frontend/src/__tests__/app.test.tsx`) mock `apiClient` and no real browser E2E test was run after recent UI changes; `eslint` still flags 2 minor warnings (`documents/page.tsx:89`, `usage/page.tsx:61`), and `next start` warns about `output: "standalone"`.
