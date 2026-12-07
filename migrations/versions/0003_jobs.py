"""Create tenant-scoped background ingestion jobs table."""
from alembic import op

revision = "0003_jobs"
down_revision = "0002_accounts"


def upgrade():
    op.execute(
        """
        CREATE TABLE jobs (
            id TEXT PRIMARY KEY,
            tenant_id TEXT NOT NULL REFERENCES tenants(id),
            filename TEXT NOT NULL,
            mime TEXT NOT NULL,
            payload BYTEA,
            fingerprint TEXT NOT NULL,
            status TEXT NOT NULL CHECK(status IN ('pending','processing','completed','failed')),
            attempts INTEGER NOT NULL DEFAULT 0,
            lease BIGINT NOT NULL DEFAULT 0,
            document_id TEXT,
            failure TEXT,
            correlation TEXT NOT NULL,
            UNIQUE (tenant_id, fingerprint),
            FOREIGN KEY (tenant_id, document_id) REFERENCES documents(tenant_id, id)
        )
        """
    )
    op.execute("CREATE INDEX jobs_claim ON jobs(status, lease)")


def downgrade():
    op.drop_table("jobs")
