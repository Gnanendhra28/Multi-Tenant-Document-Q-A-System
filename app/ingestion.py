import hashlib
import json
from uuid import UUID, uuid5

from app.db import bump_corpus_version, connect
from app.embeddings import EmbeddingProvider, embed_batches
from app.events import event, timer
from app.extraction import (Chunker, DocumentLoader, Loader, Normalizer, Passage, PipelineError,
                            RecursiveChunker, Source, TextNormalizer, validate_upload_request)
from app.retrieval import VectorStore
from app.settings import Settings
from app.usage_accounting import invalidate_ask_cache


def _apply_contextual_index_texts(passages: list[Passage], filename: str, metadata: dict) -> None:
    meta_parts = [f"{k}: {v}" for k, v in sorted(metadata.items()) if v]
    meta_str = " | ".join(meta_parts)
    title_clean = filename.rsplit(".", 1)[0].replace("-", " ").replace("_", " ")
    for idx, passage in enumerate(passages):
        prev_hint = passages[idx - 1].content[:120].strip() if idx > 0 else ""
        header = f"[Document: {title_clean} | Page: {passage.page}"
        if meta_str:
            header += f" | {meta_str}"
        header += "]"
        passage.index_text = f"{header} {prev_hint} {passage.content}".strip()


class Ingestion:
    def __init__(self, path, provider: EmbeddingProvider, settings: Settings, index: VectorStore):
        self.path, self.provider, self.settings, self.index = path, provider, settings, index
        self.loader: DocumentLoader = Loader(settings)
        self.normalizer: TextNormalizer = Normalizer()
        self.chunker: Chunker = RecursiveChunker(settings)

    def upload(self, tenant, filename, media_type, data):
        validate_upload_request(filename, media_type, len(data), self.settings.max_bytes)
        fingerprint = hashlib.sha256(data).hexdigest()
        with connect(self.path, tenant_id=tenant) as db:
            self.check_duplicate(db, tenant, fingerprint, mode="sync")
        with timer("extract"):
            source = self.loader.load(filename, media_type, data)
        return self.persist(tenant, str(uuid5(UUID(tenant), fingerprint)), filename, media_type, len(data),
                            fingerprint, source, new=True)

    @staticmethod
    def check_duplicate(db, tenant, fingerprint, *, mode: str = "ingestion"):
        row = db.execute(
            """
            SELECT i.document_id,
                   (SELECT count(*) FROM passages p WHERE p.tenant_id = i.tenant_id AND p.document_id = i.document_id) AS chunks
            FROM ingestion i
            WHERE i.tenant_id = ? AND i.fingerprint = ?
            """,
            (tenant, fingerprint),
        ).fetchone()
        if row:
            doc_id = str(row["document_id"])
            chunks = int(row["chunks"] or 0)
            event("duplicate_detected", tenant_id=tenant, document_id=doc_id, chunks=chunks, mode=mode)
            raise PipelineError(
                409,
                "Document already indexed",
                code="DUPLICATE_DOCUMENT",
                stage="deduplication",
                extra={"duplicate": True, "document_id": doc_id, "chunks": chunks},
            )

    def index_existing(self, tenant, doc, *, replace: bool = False):
        with connect(self.path, tenant_id=tenant) as db:
            rows = db.execute("""
                SELECT d.title,c.content FROM documents d JOIN chunks c
                ON d.tenant_id=c.tenant_id AND d.id=c.document_id
                WHERE d.tenant_id=? AND d.id=? ORDER BY c.position
            """, (tenant, doc)).fetchall()
            if not rows:
                raise PipelineError(404, "Document not found")
            existing = db.execute(
                "SELECT document_id FROM ingestion WHERE tenant_id=? AND document_id=?",
                (tenant, doc),
            ).fetchone()
            if existing and not replace:
                chunks = int(
                    db.execute("SELECT count(*) FROM passages WHERE tenant_id=? AND document_id=?", (tenant, doc)).fetchone()[0]
                )
                raise PipelineError(
                    409,
                    "Document already indexed",
                    code="DUPLICATE_DOCUMENT",
                    stage="deduplication",
                    extra={"duplicate": True, "document_id": str(doc), "chunks": chunks},
                )
        text = "".join(r["content"] for r in rows)
        return self.persist(tenant, doc, rows[0]["title"], "text/plain", len(text.encode()),
                            "legacy:" + doc, Source([text]), new=False, replace=replace)

    def reindex(self, tenant, doc, filename, media_type, data):
        validate_upload_request(filename, media_type, len(data), self.settings.max_bytes)
        fingerprint = hashlib.sha256(data).hexdigest()
        with timer("extract"):
            source = self.loader.load(filename, media_type, data)
        return self.persist(tenant, str(doc), filename, media_type, len(data), fingerprint, source, new=False, replace=True)

    def persist(self, tenant, doc, filename, mime, size, fingerprint, source, new, *, replace: bool = False):
        with timer("normalize"):
            pages = [self.normalizer.normalize(text) for text in source.pages]
            if sum(map(len, pages)) > self.settings.max_chars:
                raise PipelineError(413, "Extracted text exceeds limit", code="FILE_TOO_LARGE", stage="extraction")
            if not any(text.strip() for text in pages):
                raise PipelineError(422, "Document contains no extractable text", code="EMPTY_EXTRACTION", stage="extraction")
        with timer("chunk"):
            try:
                passages = self.chunker.split(doc, pages)
                if len(passages) * self.settings.dimension > 2_000_000:
                    raise PipelineError(413, "Document exceeds embedding budget", code="FILE_TOO_LARGE", stage="chunking")
            except PipelineError:
                raise
            except Exception as exc:
                exc.add_note("qa_stage:chunking")
                raise
            if self.settings.contextual_retrieval:
                _apply_contextual_index_texts(passages, filename, source.metadata)
        event("chunking_completed", document_id=doc, chunks=len(passages))
        with timer("embed", chunks=len(passages)):
            try:
                vectors = embed_batches(self.provider, self.settings, [p.index_text or p.content for p in passages])
            except PipelineError as exc:
                raise PipelineError(exc.status, str(exc), code="EMBEDDING_FAILED", stage="embedding") from exc
            except Exception as exc:
                exc.add_note("qa_stage:embedding")
                raise
        event("embedding_completed", document_id=doc, chunks=len(passages), provider=self.provider.identity, dimension=self.settings.dimension)
        with timer("persist_index"), connect(self.path, tenant_id=tenant) as db:
            db.execute("SELECT pg_advisory_xact_lock(hashtextextended(?, 0))", (tenant + fingerprint,))
            if replace:
                db.execute("DELETE FROM postings WHERE tenant_id=? AND passage_id IN (SELECT id FROM passages WHERE tenant_id=? AND document_id=?)", (tenant, tenant, doc))
                db.execute("DELETE FROM passages WHERE tenant_id=? AND document_id=?", (tenant, doc))
                db.execute("DELETE FROM ingestion WHERE tenant_id=? AND document_id=?", (tenant, doc))
            else:
                self.check_duplicate(db, tenant, fingerprint, mode="persist")
            if new:
                db.execute("INSERT INTO documents(id, tenant_id, title) VALUES (?,?,?)",
                           (doc, tenant, filename))
                text = "\f".join(pages)
                db.executemany("INSERT INTO chunks VALUES (?,?,?,?)",
                               ((tenant, doc, i//1200, text[i:i+1200]) for i in range(0, len(text), 1200)))
            elif not db.execute("SELECT 1 FROM documents WHERE tenant_id=? AND id=?",
                                (tenant, doc)).fetchone():
                raise PipelineError(404, "Document not found")
            db.execute("INSERT INTO ingestion VALUES (?,?,?,?,?,?,?,?,?)",
                       (tenant, doc, fingerprint, filename, mime, size, len(pages),
                        json.dumps(source.metadata), self.provider.identity))
            try:
                self.index.write(db, tenant, doc, passages, vectors)
                corpus_ver = bump_corpus_version(db, tenant)
            except Exception as exc:
                exc.add_note("qa_stage:indexing")
                raise
        invalidate_ask_cache(tenant)
        event("index_persisted", document_id=doc, chunks=len(passages), page_count=len(pages), corpus_version=corpus_ver)
        return {"document_id": doc, "status": "indexed", "chunks": len(passages)}

    def reembed_document(self, tenant: str, doc: str, *, force: bool = False) -> dict:
        """Re-embed an existing indexed document in place while preserving chunk IDs, metadata, and isolation."""
        with connect(self.path, tenant_id=tenant) as db:
            ing = db.execute(
                """
                SELECT i.filename, i.metadata, i.model
                FROM documents d
                JOIN ingestion i ON i.tenant_id=d.tenant_id AND i.document_id=d.id
                WHERE d.tenant_id=? AND d.id=?
                """,
                (tenant, doc),
            ).fetchone()
            if not ing:
                raise PipelineError(404, "Indexed document not found")
            previous_model = str(ing["model"])
            if previous_model == self.provider.identity and not force:
                chunks = int(
                    db.execute("SELECT count(*) FROM passages WHERE tenant_id=? AND document_id=?", (tenant, doc)).fetchone()[0]
                )
                return {
                    "document_id": doc,
                    "status": "skipped",
                    "chunks": chunks,
                    "previous_model": previous_model,
                    "model": self.provider.identity,
                }
            rows = db.execute(
                """
                SELECT id, page, start_offset, end_offset, content
                FROM passages
                WHERE tenant_id=? AND document_id=?
                ORDER BY position ASC
                """,
                (tenant, doc),
            ).fetchall()
            if not rows:
                raise PipelineError(422, f"Document {doc} has no passages to re-embed")
            passages = [
                Passage(
                    id=str(r["id"]),
                    page=int(r["page"]),
                    start=int(r["start_offset"]),
                    end=int(r["end_offset"]),
                    content=str(r["content"]),
                )
                for r in rows
            ]
            filename = str(ing["filename"])
            metadata = json.loads(ing["metadata"] or "{}")

        if self.settings.contextual_retrieval:
            _apply_contextual_index_texts(passages, filename, metadata)

        with timer("embed", chunks=len(passages)):
            try:
                vectors = embed_batches(self.provider, self.settings, [p.index_text or p.content for p in passages])
            except PipelineError as exc:
                raise PipelineError(exc.status, str(exc), code="EMBEDDING_FAILED", stage="embedding") from exc
            except Exception as exc:
                exc.add_note("qa_stage:embedding")
                raise

        with timer("persist_index"), connect(self.path, tenant_id=tenant) as db:
            db.execute("SELECT pg_advisory_xact_lock(hashtextextended(?, 0))", (f"reembed:{tenant}:{doc}",))
            still_exists = db.execute(
                "SELECT 1 FROM ingestion WHERE tenant_id=? AND document_id=?",
                (tenant, doc),
            ).fetchone()
            if not still_exists:
                raise PipelineError(404, "Indexed document was removed during re-embedding")
            db.execute(
                "DELETE FROM postings WHERE tenant_id=? AND passage_id IN (SELECT id FROM passages WHERE tenant_id=? AND document_id=?)",
                (tenant, tenant, doc),
            )
            db.execute("DELETE FROM passages WHERE tenant_id=? AND document_id=?", (tenant, doc))
            self.index.write(db, tenant, doc, passages, vectors)
            db.execute(
                "UPDATE ingestion SET model=? WHERE tenant_id=? AND document_id=?",
                (self.provider.identity, tenant, doc),
            )
            corpus_ver = bump_corpus_version(db, tenant)
        invalidate_ask_cache(tenant)
        event(
            "document_reembedded",
            tenant_id=tenant,
            document_id=doc,
            previous_model=previous_model,
            model=self.provider.identity,
            chunks=len(passages),
            corpus_version=corpus_ver,
        )
        return {
            "document_id": doc,
            "status": "reembedded",
            "chunks": len(passages),
            "previous_model": previous_model,
            "model": self.provider.identity,
        }

    def metadata(self, tenant, doc):
        with connect(self.path, tenant_id=tenant) as db:
            row = db.execute("""
                SELECT d.id AS document_id,d.title,d.created_at,i.filename,i.media_type,
                       i.byte_count,i.page_count,i.metadata,i.model,
                       (SELECT count(*) FROM passages WHERE tenant_id=d.tenant_id
                        AND document_id=d.id) AS chunks
                FROM documents d LEFT JOIN ingestion i ON i.tenant_id=d.tenant_id AND i.document_id=d.id
                WHERE d.tenant_id=? AND d.id=?
            """, (tenant, doc)).fetchone()
            if not row:
                raise PipelineError(404, "Document not found")
            result = dict(row)
            result["status"] = "indexed" if result["model"] else "unindexed"
            result["metadata"] = json.loads(result["metadata"] or "{}")
            return result
