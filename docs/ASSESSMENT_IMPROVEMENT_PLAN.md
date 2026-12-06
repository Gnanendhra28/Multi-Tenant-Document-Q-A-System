# Prioritized Improvement Plan — Path to 9.5+/10

**Current Weighted Score:** `8.53 / 10` (`Good`)  
**Target Score:** `9.4+ / 10` (`Excellent`)

---

## 1. Essential Fixes (Minimum Changes Required to Reach 9+/10)

| Priority | Item & Description | Target Files / Symbols | Score Impact |
|---:|---|---|---|
| **P1** | **Replace Count-Based Cache Versioning with Content/Epoch Versioning:** Replace `count(*)` triples in `AskCache._version` and `usage()` with a monotonic tenant version counter (incremented on upload, reindex, and delete) or `COALESCE(MAX(rowid), 0)` / explicit `AskCache` & Redis cache invalidation on `delete_document()` and `Ingestion.persist()`. Eliminates post-delete cache key collisions. | `app/usage_accounting.py` (`AskCache._version`), `app/infrastructure.py` (`usage`), `app/main.py` (`delete_document`), `app/ingestion.py` (`persist`) | **+0.50** on Criterion C (`+0.125` overall) |
| **P2** | **Preserve Top-3 Ranked Chunks Under `neighbors=True`:** When `k <= 3` and `options.neighbors=True`, avoid dropping the 3rd-ranked relevant hit (`hits[: k - 1] + [neighbor]`). Either keep top `k` ranked hits and append neighbor context separately into `ContextBuilder`, or only attach a neighbor when `len(hits) < k` / duplicate-doc results dominate. | `app/retrieval.py` (`Retrieval.search` lines 327–373), `app/answering.py` (`RAGOrchestrator.ask`) | **+0.50** on Criterion B (`+0.10` overall) |
| **P3** | **Reject or Short-Circuit Punctuation-Only Queries in Hybrid Search:** Before calling `LocalEncoder.embed` in `Retrieval.search()`, verify `tokens(query)` is non-empty (or return `[]` on empty token sets) so queries like `"???"` do not match arbitrary fallback unit vectors. | `app/retrieval.py` (`Retrieval.search`), `app/embeddings.py` (`LocalEncoder.embed`) | **+0.35** on Criterion B (`+0.07` overall) |
| **P4** | **Repair Legacy Evaluation Scripts (`run.py`, `quality.py`):** Update the 3-column `INSERT INTO tenants` queries to use `create_tenant(path, ...)` so all evaluation entrypoints in `evaluation/` execute cleanly against the current schema. | `evaluation/run.py` (`evaluate`), `evaluation/quality.py` (`evaluate`) | **+0.50** on Criterion E (`+0.075` overall) |
| **P5** | **Expand `mypy` Type Checking Across Core Modules:** Add `app/extraction.py`, `app/retrieval.py`, `app/answering.py`, `app/api.py`, `app/main.py`, `app/auth.py`, and `app/jobs.py` to `[tool.mypy].files` and resolve type annotations. | `pyproject.toml`, `app/*.py` | **+0.50** on Criterion E (`+0.075` overall) |

*Applying P1–P5 raises the weighted score cleanly above **9.0 / 10** (`~9.05 / 10`).*

---

## 2. High-Value Reliability & Retrieval Enhancements (Optional / 9.5+ Target)

1. **Structured Per-Claim Citation Attribution in LLM Output (`app/structured_output.py`, `app/answering.py`):**
   - Evolve `AnswerRequest` from `{answer: str, evidence_chunk_ids: list[str]}` to structured claims `[{text: str, chunk_ids: list[str]}]` (keeping backward compatibility for simple strings), so inline `[1]`, `[2]` references reflect LLM claim provenance verified by `GroundednessEvaluator` rather than post-hoc stem heuristics.
2. **Compound Identifier Indexing in Tokenizer (`app/embeddings.py`, `app/query_transform.py`):**
   - Preserve compound codes with underscores/hyphens (`EMP_102`, `NA-0001`) alongside split subtokens during BM25 indexing and querying to further tighten exact-ID precision.
3. **Run Live Redis + Docker Compose End-to-End Smoke in CI (`.github/workflows/`, `compose.redis-test.yaml`, `compose.yaml`):**
   - Execute `tests/test_remediation.py::test_redis_ask_cache_...` with `QA_TEST_REDIS_URL` active and verify the full `compose.yaml` multi-container health + Postgres RLS workflow.
4. **Resolve Minor Frontend Lint Warnings & Production Standalone Entrypoint:**
   - Wrap `jobs` in `useMemo` in `frontend/src/app/documents/page.tsx:89`, avoid direct render-time `Date.now()` in `frontend/src/app/usage/page.tsx:61`, and align `frontend/package.json` `"start"` script / `Dockerfile` with `output: "standalone"` (`node .next/standalone/server.js`).
5. **Literal Schema Aliases / Docs Note (`app/migrations/`, `README.md`):**
   - Clarify in `README.md` that `passages.id` + `documents.title`/`ingestion.filename` map directly to API `chunk_id` and `source` fields (no DB migration required unless strict denormalized column names are desired).
