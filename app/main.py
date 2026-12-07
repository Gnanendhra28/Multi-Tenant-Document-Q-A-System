from contextlib import asynccontextmanager
import hashlib
import os
from uuid import UUID, uuid5

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field

from app.api import install
from app.db import bump_corpus_version, connect, database_path, load_project_dotenv, migrate
from app.embeddings import verify_embedding_dimension
from app.extraction import PipelineError, Source
from app.usage_accounting import invalidate_ask_cache


class DocumentInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    title: str = Field(min_length=1, max_length=200)
    text: str = Field(min_length=1, max_length=500_000)


class Document(BaseModel):
    id: UUID
    title: str


class DocumentDetail(Document):
    text: str


def create_app(path=None, *, settings=None, provider=None, index=None):
    load_project_dotenv()
    from app.settings import validate_runtime_environment

    settings = validate_runtime_environment(settings)
    path = path or database_path()

    @asynccontextmanager
    async def lifespan(app):
        migrate(path)
        if os.getenv("QA_VERIFY_EMBEDDINGS_AT_STARTUP", "1") == "1" and "PYTEST_CURRENT_TEST" not in os.environ:
            verify_embedding_dimension(api.state.embedding_provider, api.state.settings)
        try:
            yield
        finally:
            from app.postgres import engine
            engine(path).dispose()
            from app.infrastructure import close_redis_client
            close_redis_client()

    api = FastAPI(title="Multi-Tenant Document Q&A", version="0.2.0", lifespan=lifespan)
    from fastapi.exceptions import RequestValidationError
    from fastapi.responses import JSONResponse
    from starlette.middleware.trustedhost import TrustedHostMiddleware
    from starlette.middleware.cors import CORSMiddleware
    from app.events import timer, event

    @api.exception_handler(RequestValidationError)
    async def validation_error(request, exc):
        return JSONResponse({"detail":"Invalid request"},422)

    @api.middleware("http")
    async def timing(request, call_next):
        with timer("http_request"):
            response = await call_next(request)
            response.headers.setdefault("X-Content-Type-Options", "nosniff")
            response.headers.setdefault("X-Frame-Options", "DENY")
            response.headers.setdefault("Cache-Control", "no-store")
            event("http_result",status=response.status_code)
            return response

    if hosts := os.getenv("QA_TRUSTED_HOSTS"):
        allowed_hosts = [h.strip() for h in hosts.split(",") if h.strip()]
        if allowed_hosts:
            api.add_middleware(TrustedHostMiddleware, allowed_hosts=allowed_hosts)
    if origins := os.getenv("QA_CORS_ORIGINS"):
        allowed_origins = [o.strip() for o in origins.split(",") if o.strip()]
        if allowed_origins:
            api.add_middleware(
                CORSMiddleware,
                allow_origins=allowed_origins,
                allow_credentials=False,
                allow_methods=["GET", "POST", "PATCH", "DELETE", "OPTIONS"],
                allow_headers=["Authorization", "Content-Type", "X-Filename"],
            )
    for key, default in (("QA_RATE_LIMIT","600"),("QA_CACHE_TTL","60"),("QA_CONTEXT_TOKENS","3000")):
        if int(os.getenv(key,default)) <= 0:
            raise ValueError(f"{key} must be positive")
    from app.auth import install_auth
    from app.platform_admin import install_platform_auth
    tenant = install_auth(api, path)
    install_platform_auth(api, path)
    ingest_service = install(api, path, tenant, settings, provider, index)

    @api.get("/health")
    def health(verify_embeddings: bool = Query(default=False)):
        with connect(path) as db:
            db.execute("SELECT 1").fetchone()
        from app.infrastructure import client
        from redis import RedisError
        try:
            if store := client():
                store.ping()
        except RedisError:
            raise HTTPException(503,"Redis unavailable") from None
        if verify_embeddings:
            try:
                dim = verify_embedding_dimension(api.state.embedding_provider, api.state.settings)
            except PipelineError as exc:
                raise HTTPException(exc.status, str(exc)) from None
            return {
                "status": "ok",
                "database": "postgresql",
                "vector_backend": api.state.settings.vector_backend,
                "embedding_model": api.state.settings.model,
                "embedding_dimension": dim,
            }
        return {"status": "ok"}

    @api.post("/v1/documents", response_model=Document, status_code=201)
    def ingest(body: DocumentInput, tenant_id: str = Depends(tenant)):
        raw_bytes = body.text.encode("utf-8")
        fingerprint = hashlib.sha256(raw_bytes).hexdigest()
        document_id = str(uuid5(UUID(tenant_id), fingerprint))
        ingest_service.persist(
            tenant_id,
            document_id,
            body.title,
            "text/plain",
            len(raw_bytes),
            fingerprint,
            Source([body.text]),
            new=True,
        )
        return {"id": document_id, "title": body.title}

    @api.get("/documents", response_model=list[Document])
    @api.get("/v1/documents", response_model=list[Document])
    def documents(limit: int = Query(50, ge=1, le=100), offset: int = Query(0, ge=0),
                  tenant_id: str = Depends(tenant)):
        with connect(path, tenant_id=tenant_id) as db:
            return [dict(row) for row in db.execute(
                "SELECT id, title FROM documents WHERE tenant_id = ? "
                "ORDER BY created_at DESC, id LIMIT ? OFFSET ?", (tenant_id, limit, offset)
            )]

    @api.get("/documents/{document_id}", response_model=DocumentDetail)
    @api.get("/v1/documents/{document_id}", response_model=DocumentDetail)
    def detail(document_id: UUID, tenant_id: str = Depends(tenant)):
        with connect(path, tenant_id=tenant_id) as db:
            rows = db.execute(
                "SELECT d.title, c.content FROM documents d JOIN chunks c "
                "ON d.id = c.document_id AND d.tenant_id = c.tenant_id "
                "WHERE d.tenant_id = ? AND d.id = ? ORDER BY c.position",
                (tenant_id, str(document_id)),
            ).fetchall()
        if not rows:
            raise HTTPException(404, "Document not found")
        return {"id": document_id, "title": rows[0]["title"],
                "text": "".join(row["content"] for row in rows)}

    @api.delete("/documents/{document_id}")
    @api.delete("/v1/documents/{document_id}")
    def delete_document(document_id: UUID, request: Request, tenant_id: str = Depends(tenant)):
        doc_id = str(document_id)
        with connect(path, tenant_id=tenant_id) as db:
            row = db.execute(
                "SELECT title FROM documents WHERE tenant_id = ? AND id = ?",
                (tenant_id, doc_id),
            ).fetchone()
            if not row:
                raise HTTPException(404, "Document not found")
            db.execute(
                "DELETE FROM jobs WHERE tenant_id = ? AND document_id = ?",
                (tenant_id, doc_id),
            )
            db.execute(
                "DELETE FROM postings WHERE tenant_id = ? AND passage_id IN "
                "(SELECT id FROM passages WHERE tenant_id = ? AND document_id = ?)",
                (tenant_id, tenant_id, doc_id),
            )
            db.execute(
                "DELETE FROM passages WHERE tenant_id = ? AND document_id = ?",
                (tenant_id, doc_id),
            )
            db.execute(
                "DELETE FROM ingestion WHERE tenant_id = ? AND document_id = ?",
                (tenant_id, doc_id),
            )
            db.execute(
                "DELETE FROM chunks WHERE tenant_id = ? AND document_id = ?",
                (tenant_id, doc_id),
            )
            db.execute(
                "DELETE FROM documents WHERE tenant_id = ? AND id = ?",
                (tenant_id, doc_id),
            )
            corpus_ver = bump_corpus_version(db, tenant_id)
        invalidate_ask_cache(tenant_id)
        event(
            "document_deleted",
            tenant_id=tenant_id,
            document_id=doc_id,
            actor_id=getattr(request.state, "actor_id", tenant_id),
            corpus_version=corpus_ver,
        )
        return {"status": "deleted", "id": doc_id, "title": row["title"]}

    return api


_DEFAULT_APP: FastAPI | None = None


def __getattr__(name: str):
    global _DEFAULT_APP
    if name == "app":
        if _DEFAULT_APP is None:
            _DEFAULT_APP = create_app()
        return _DEFAULT_APP
    raise AttributeError(name)
