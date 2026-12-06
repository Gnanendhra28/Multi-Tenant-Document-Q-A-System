from email import policy as email_policy
from email.parser import BytesParser
import sqlite3
from typing import Literal
from urllib.parse import unquote
from uuid import UUID, uuid4

from fastapi import Depends, Header, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.embeddings import LocalEncoder, OllamaEncoder, has_searchable_tokens
from app.answering import AskResponse, Citation, RAGOrchestrator, Usage, provider_from_environment
from app.events import correlation, event
from app.extraction import (
    SUPPORTED_EXTENSIONS,
    SUPPORTED_FORMATS_BY_EXT,
    SUPPORTED_UPLOAD_MIMES,
    PipelineError,
)
from app.ingestion import Ingestion
from app.retrieval import Retrieval, SQLiteIndex
from app.settings import Settings


class Status(BaseModel):
    document_id: UUID
    status: Literal["indexed", "unindexed"]
    chunks: int


class Metadata(Status):
    title: str
    created_at: str
    filename: str | None
    media_type: str | None
    byte_count: int | None
    page_count: int | None
    metadata: dict[str, str]
    model: str | None


from app.refinement import Refinement


class Search(BaseModel):
    refinement: Refinement | None = None
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    query: str = Field(min_length=1, max_length=1000)
    method: Literal["dense", "bm25", "hybrid"] = "hybrid"
    k: int = Field(3, ge=1, le=50)
    candidates: int = Field(50, ge=1, le=200)
    rrf_k: int = Field(60, ge=1, le=1000)

    @model_validator(mode="after")
    def candidate_limit(self):
        if not has_searchable_tokens(self.query):
            raise ValueError("query must contain searchable characters")
        if self.candidates < self.k:
            raise ValueError("candidates must be at least k")
        return self


class Contribution(BaseModel):
    rank: int
    raw_score: float
    contribution: float


class Hit(BaseModel):
    chunk_id: UUID
    document_id: UUID
    title: str
    position: int
    page: int
    start_offset: int
    end_offset: int
    content: str
    score: float
    provenance: dict[str, Contribution]


class RequestLimits:
    """Count actual body bytes, including chunked requests without Content-Length."""
    def __init__(self, app, settings):
        self.app, self.settings = app, settings

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        request_id = str(uuid4())
        token = correlation.set(request_id)
        async def correlated(message):
            if message["type"] == "http.response.start":
                message["headers"] = list(message["headers"]) + [(b"x-request-id", request_id.encode())]
            await send(message)
        try:
            if scope["method"] == "POST":
                path = scope["path"]
                hdrs = {k.lower(): v for k, v in scope.get("headers", [])}
                raw_ct = hdrs.get(b"content-type", b"").decode("latin-1").lower()
                is_multipart = raw_ct.startswith("multipart/form-data")
                limit = (
                    (self.settings.max_bytes + (65_536 if is_multipart else 0))
                    if path in {"/v1/uploads", "/v1/jobs", "/documents/upload"}
                    else 12_100_000 if path == "/v1/documents" else 32_768
                )
                buf = bytearray()
                while True:
                    msg = await receive()
                    if msg["type"] == "http.disconnect":
                        return
                    part = msg.get("body", b"")
                    if len(buf) + len(part) > limit:
                        event("validate", outcome="oversize")
                        return await JSONResponse({"detail": "Request exceeds limit"}, 413)(
                            scope, receive, correlated)
                    buf.extend(part)
                    if not msg.get("more_body"):
                        break
                cached_body: bytes | None = bytes(buf)

                async def replay():
                    nonlocal cached_body
                    if cached_body is None:
                        return await receive()
                    data, cached_body = cached_body, None
                    return {"type": "http.request", "body": data, "more_body": False}
                return await self.app(scope, replay, correlated)
            return await self.app(scope, receive, correlated)
        finally:
            correlation.reset(token)


def install(api, path, tenant, settings=None, provider=None, index=None):
    settings = settings or Settings.environment()
    provider = provider or (LocalEncoder(settings) if settings.provider == "local" else OllamaEncoder(settings))
    index = index or SQLiteIndex()
    ingest = Ingestion(path, provider, settings, index)
    retrieval = Retrieval(path, provider, settings, index)
    rag = RAGOrchestrator(retrieval, provider_from_environment())
    api.add_middleware(RequestLimits, settings=settings)

    @api.exception_handler(PipelineError)
    async def pipeline_error(request, exc):
        event("failure", status=exc.status, code=exc.code, failure_stage=exc.stage)
        payload = {"detail": str(exc), "code": exc.code, "stage": exc.stage}
        if exc.extra:
            payload.update(exc.extra)
        return JSONResponse(payload, status_code=exc.status)

    @api.exception_handler(sqlite3.OperationalError)
    async def storage_error(request, exc):
        busy = getattr(exc, "sqlite_errorcode", None) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
        event("storage_failure", retryable=busy)
        return JSONResponse({"detail": "Storage temporarily unavailable" if busy else "Storage error"},
                            status_code=503 if busy else 500)

    class QuerySource(BaseModel):
        document_id: str
        chunk_id: str
        source: str
        page_number: int | None = None
        excerpt: str

    class QueryResponse(BaseModel):
        answer: str
        sources: list[QuerySource]
        status: Literal["answered", "partially_supported", "conflicting", "insufficient_evidence"]
        citations: list[Citation]
        insufficient_evidence: bool
        evidence_status: Literal["supported", "partially_supported", "conflicting", "insufficient_evidence"]
        retrieved_chunk_count: int
        model: str
        usage: Usage

    def _parse_multipart_upload(content_type: str, raw_body: bytes) -> tuple[str, str, bytes]:
        header = f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n".encode("latin-1")
        msg = BytesParser(policy=email_policy.default).parsebytes(header + raw_body)
        if not msg.is_multipart():
            raise PipelineError(422, "Invalid multipart upload payload", code="INVALID_FILE_CONTENT", stage="validation")
        for part in msg.iter_parts():
            fname = part.get_filename()
            if fname is None:
                continue
            payload = part.get_payload(decode=True)
            data = payload if isinstance(payload, bytes) else b""
            raw_part_ct = part.get("Content-Type")
            ext = "." + fname.rsplit(".", 1)[-1].lower() if "." in fname else ""
            if raw_part_ct is None or raw_part_ct.split(";", 1)[0].strip().lower() == "application/octet-stream":
                spec = SUPPORTED_FORMATS_BY_EXT.get(ext)
                mime = spec.canonical_mime if spec else "application/octet-stream"
            else:
                mime = raw_part_ct.split(";", 1)[0].strip().lower()
            return fname, mime, data
        raise PipelineError(422, "Missing file in multipart upload", code="INVALID_FILE_CONTENT", stage="validation")

    @api.post("/documents/upload", status_code=201, response_model=Status)
    async def documents_upload(
        request: Request,
        x_filename: str | None = Header(default=None, min_length=1, max_length=765),
        tenant_id: str = Depends(tenant),
    ):
        raw_ct = request.headers.get("content-type", "")
        raw_body = await request.body()
        if raw_ct.lower().startswith("multipart/form-data"):
            filename, mime, payload = _parse_multipart_upload(raw_ct, raw_body)
        else:
            if not x_filename:
                raise PipelineError(422, "Missing X-Filename header or multipart file field", code="INVALID_FILE_CONTENT", stage="validation")
            filename = unquote(x_filename)
            mime = raw_ct.partition(";")[0].strip().lower()
            payload = raw_body
        if "/" in filename or "\\" in filename or not 1 <= len(filename) <= 255:
            raise PipelineError(422, "Invalid filename", code="INVALID_FILE_CONTENT", stage="validation")
        return await run_in_threadpool(ingest.upload, tenant_id, filename, mime, payload)

    @api.post("/v1/uploads", status_code=201, response_model=Status,
              openapi_extra={"requestBody": {"required": True, "content": {
                  mime: {"schema": {"type": "string", "format": "binary"}}
                  for mime in SUPPORTED_UPLOAD_MIMES}}})
    async def upload(request: Request, x_filename: str = Header(min_length=1, max_length=765),
                     tenant_id: str = Depends(tenant)):
        filename = unquote(x_filename)
        if not 1 <= len(filename) <= 255:
            raise PipelineError(422, "Invalid filename length")
        mime = request.headers.get("content-type", "").partition(";")[0].strip().lower()
        return await run_in_threadpool(ingest.upload, tenant_id, filename, mime, await request.body())

    @api.get("/v1/documents/{doc}/metadata", response_model=Metadata)
    def metadata(doc: UUID, tenant_id: str = Depends(tenant)):
        return ingest.metadata(tenant_id, str(doc))

    @api.get("/v1/documents/{doc}/status", response_model=Status)
    def status(doc: UUID, tenant_id: str = Depends(tenant)):
        return ingest.metadata(tenant_id, str(doc))

    @api.post("/v1/documents/{doc}/index", response_model=Status)
    def index_existing(doc: UUID, tenant_id: str = Depends(tenant)):
        return ingest.index_existing(tenant_id, str(doc))

    @api.post("/v1/search", response_model=list[Hit])
    def search(body: Search, tenant_id: str = Depends(tenant)):
        return retrieval.search(tenant_id, **body.model_dump(exclude={"refinement"}), refinement=body.refinement)

    class Ask(BaseModel):
        refinement: Refinement | None = None
        model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
        question: str = Field(min_length=1, max_length=1000)
        top_k: int = Field(default=3, ge=1, le=10)

    @api.post("/v1/ask", response_model=AskResponse)
    def ask(body: Ask, request: Request, tenant_id: str = Depends(tenant)):
        actor_id = getattr(request.state, "actor_id", None)
        try:
            return rag.ask(tenant_id, body.question, body.top_k, refinement=body.refinement, user_id=actor_id)
        except RuntimeError as exc:
            event("llm_failure", error_code=getattr(exc, "code", "provider_error"))
            return JSONResponse({"detail": "Answer provider temporarily unavailable"}, status_code=503)
        except ValueError as exc:
            raise PipelineError(422, str(exc)) from exc

    @api.post("/query", response_model=QueryResponse)
    def query(body: Ask, request: Request, tenant_id: str = Depends(tenant)):
        actor_id = getattr(request.state, "actor_id", None)
        try:
            res = rag.ask(tenant_id, body.question, body.top_k, refinement=body.refinement, user_id=actor_id)
        except RuntimeError as exc:
            event("llm_failure", error_code=getattr(exc, "code", "provider_error"))
            return JSONResponse({"detail": "Answer provider temporarily unavailable"}, status_code=503)
        except ValueError as exc:
            raise PipelineError(422, str(exc)) from exc
        mapped_status: Literal["answered", "partially_supported", "conflicting", "insufficient_evidence"] = (
            "answered" if res.evidence_status == "supported" else res.evidence_status
        )
        return QueryResponse(
            answer=res.answer,
            sources=[
                QuerySource(
                    document_id=c.document_id,
                    chunk_id=c.chunk_id,
                    source=c.document_title,
                    page_number=c.page_number,
                    excerpt=c.excerpt,
                )
                for c in res.citations
            ],
            status=mapped_status,
            citations=res.citations,
            insufficient_evidence=res.insufficient_evidence,
            evidence_status=res.evidence_status,
            retrieved_chunk_count=res.retrieved_chunk_count,
            model=res.model,
            usage=res.usage,
        )

    @api.post("/v1/jobs", status_code=202)
    async def enqueue(request: Request, x_filename: str = Header(min_length=1, max_length=765), tenant_id: str = Depends(tenant)):
        from app.jobs import submit
        filename = unquote(x_filename)
        if not 1 <= len(filename) <= 255:
            raise PipelineError(422, "Invalid filename length")
        mime = request.headers.get("content-type", "").partition(";")[0].strip().lower()
        return await run_in_threadpool(
            submit,
            path,
            tenant_id,
            filename,
            mime,
            await request.body(),
            max_bytes=settings.max_bytes,
            skip_if_indexed=True,
        )

    @api.get("/v1/jobs")
    def list_jobs(limit: int = 50, tenant_id: str = Depends(tenant)):
        from app.db import connect
        safe_limit = max(1, min(limit, 100))
        with connect(path, tenant_id=tenant_id) as db:
            rows = db.execute(
                "SELECT id,filename,mime,status,attempts,document_id,failure,correlation FROM jobs WHERE tenant_id=? "
                "ORDER BY CASE WHEN status='processing' THEN 0 WHEN status='pending' THEN 1 ELSE 2 END, id DESC LIMIT ?",
                (tenant_id, safe_limit),
            ).fetchall()
        return [dict(r) for r in rows]

    @api.get("/v1/jobs/{job_id}")
    def job_status(job_id: UUID, tenant_id: str = Depends(tenant)):
        from app.db import connect
        with connect(path, tenant_id=tenant_id) as db:
            row = db.execute("SELECT id,filename,mime,status,attempts,document_id,failure,correlation FROM jobs WHERE tenant_id=? AND id=?",(tenant_id,str(job_id))).fetchone()
        if not row:
            raise PipelineError(404,"Job not found")
        return dict(row)

    @api.get("/v1/usage")
    def tenant_usage(tenant_id: str = Depends(tenant)):
        from app.infrastructure import usage
        return usage(path,tenant_id)

    @api.get("/v1/usage/llm")
    def tenant_llm_usage(tenant_id: str = Depends(tenant)):
        from app.usage_accounting import usage_summary
        return usage_summary(path, tenant_id)

    @api.get("/v1/system/health")
    def system_health(tenant_id: str = Depends(tenant)):
        import time as _time
        from app.db import connect

        db_status = "healthy"
        jobs_summary = {"pending": 0, "processing": 0, "completed": 0, "failed": 0}
        stale_processing = 0
        try:
            with connect(path, tenant_id=tenant_id) as db:
                db.execute("SELECT 1").fetchone()
                for r in db.execute("SELECT status, count(*) AS cnt FROM jobs WHERE tenant_id=? GROUP BY status", (tenant_id,)).fetchall():
                    jobs_summary[r["status"]] = int(r["cnt"])
                stale_processing = int(
                    db.execute("SELECT count(*) FROM jobs WHERE tenant_id=? AND status='processing' AND lease<?", (tenant_id, int(_time.time()))).fetchone()[0]
                )
        except Exception:
            db_status = "unavailable"

        worker_status = "degraded" if stale_processing > 0 else "healthy"
        overall = "unavailable" if db_status == "unavailable" else (
            "degraded" if worker_status == "degraded" else "healthy"
        )
        return {
            "status": overall,
            "api": "healthy",
            "database": db_status,
            "tenant_id": tenant_id,
            "stale_jobs": stale_processing,
            "supported_formats": list(SUPPORTED_EXTENSIONS),
            "jobs": jobs_summary,
        }

    return ingest
