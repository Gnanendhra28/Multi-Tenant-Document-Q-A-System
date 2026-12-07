"""Create tenant-scoped accounts and sessions tables."""
from alembic import op

revision = "0002_accounts"
down_revision = "0001_documents"


def upgrade():
    op.execute(
        """
        CREATE TABLE accounts (
            id TEXT PRIMARY KEY,
            tenant_id TEXT NOT NULL REFERENCES tenants(id),
            username TEXT NOT NULL,
            password_hash TEXT NOT NULL,
            role TEXT NOT NULL CHECK(role IN ('admin','member','reader')),
            UNIQUE (tenant_id, username),
            UNIQUE (tenant_id, id)
        )
        """
    )
    op.execute(
        """
        CREATE TABLE sessions (
            digest TEXT PRIMARY KEY,
            tenant_id TEXT NOT NULL,
            account_id TEXT NOT NULL,
            expires BIGINT NOT NULL,
            FOREIGN KEY (tenant_id, account_id) REFERENCES accounts(tenant_id, id) ON DELETE CASCADE
        )
        """
    )
    op.execute("CREATE INDEX session_expiry ON sessions(expires)")


def downgrade():
    op.drop_table("sessions")
    op.drop_table("accounts")
