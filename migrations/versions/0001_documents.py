"""Create the tenant-scoped document and retrieval schema."""
from pathlib import Path

from alembic import op

revision = "0001_documents"
down_revision = None


def upgrade():
    root = Path(__file__).resolve().parents[2] / "app" / "migrations"
    for name in ("001_initial.sql", "002_retrieval.sql"):
        sql = (root / name).read_text().replace("vector BLOB", "vector BYTEA")
        for statement in sql.split(";"):
            if statement.strip():
                op.execute(statement)
    op.execute("CREATE INDEX documents_listing ON documents(tenant_id, created_at DESC, id)")


def downgrade():
    for table in ("postings", "passages", "ingestion", "chunks", "documents", "tenants"):
        op.drop_table(table)
