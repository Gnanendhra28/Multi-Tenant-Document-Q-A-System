"""Create the tenant-scoped document and retrieval schema."""
from alembic import op

revision = "0001_documents"
down_revision = None


def upgrade():
    op.execute(
        """
        CREATE TABLE tenants (
            id TEXT PRIMARY KEY NOT NULL,
            name TEXT UNIQUE NOT NULL CHECK(length(trim(name)) > 0),
            key_hash TEXT UNIQUE NOT NULL
        )
        """
    )
    op.execute(
        """
        CREATE TABLE documents (
            id TEXT PRIMARY KEY NOT NULL,
            tenant_id TEXT NOT NULL REFERENCES tenants(id),
            title TEXT NOT NULL,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            UNIQUE (tenant_id, id)
        )
        """
    )
    op.execute(
        """
        CREATE TABLE chunks (
            tenant_id TEXT NOT NULL,
            document_id TEXT NOT NULL,
            position INTEGER NOT NULL CHECK(position >= 0),
            content TEXT NOT NULL,
            PRIMARY KEY (tenant_id, document_id, position),
            FOREIGN KEY (tenant_id, document_id) REFERENCES documents(tenant_id, id)
                ON DELETE CASCADE
        )
        """
    )
    op.execute(
        """
        CREATE TABLE ingestion (
            tenant_id TEXT NOT NULL,
            document_id TEXT NOT NULL,
            fingerprint TEXT NOT NULL,
            filename TEXT NOT NULL,
            media_type TEXT NOT NULL,
            byte_count INTEGER NOT NULL,
            page_count INTEGER NOT NULL,
            metadata TEXT NOT NULL,
            model TEXT NOT NULL,
            PRIMARY KEY (tenant_id, document_id),
            UNIQUE (tenant_id, fingerprint),
            FOREIGN KEY (tenant_id, document_id) REFERENCES documents(tenant_id, id) ON DELETE CASCADE
        )
        """
    )
    op.execute(
        """
        CREATE TABLE passages (
            tenant_id TEXT NOT NULL,
            id TEXT NOT NULL,
            document_id TEXT NOT NULL,
            position INTEGER NOT NULL,
            page INTEGER NOT NULL,
            start_offset INTEGER NOT NULL,
            end_offset INTEGER NOT NULL,
            content TEXT NOT NULL,
            token_count INTEGER NOT NULL,
            vector BYTEA NOT NULL,
            PRIMARY KEY (tenant_id, id),
            UNIQUE (tenant_id, document_id, position),
            FOREIGN KEY (tenant_id, document_id) REFERENCES ingestion(tenant_id, document_id) ON DELETE CASCADE
        )
        """
    )
    op.execute(
        """
        CREATE TABLE postings (
            tenant_id TEXT NOT NULL,
            term TEXT NOT NULL,
            passage_id TEXT NOT NULL,
            frequency INTEGER NOT NULL CHECK(frequency > 0),
            PRIMARY KEY (tenant_id, term, passage_id),
            FOREIGN KEY (tenant_id, passage_id) REFERENCES passages(tenant_id, id) ON DELETE CASCADE
        )
        """
    )
    op.execute("CREATE INDEX postings_passage ON postings(tenant_id, passage_id)")
    op.execute("CREATE INDEX documents_listing ON documents(tenant_id, created_at DESC, id)")


def downgrade():
    for table in ("postings", "passages", "ingestion", "chunks", "documents", "tenants"):
        op.drop_table(table)
