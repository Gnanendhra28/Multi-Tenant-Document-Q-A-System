"""Create persistent tenant-scoped LLM usage accounting table."""
from alembic import op

revision = "0004_usage"
down_revision = "0003_jobs"


def upgrade():
    op.execute(
        """
        CREATE TABLE llm_usage (
            id TEXT PRIMARY KEY NOT NULL,
            tenant_id TEXT NOT NULL REFERENCES tenants(id),
            user_id TEXT,
            provider TEXT NOT NULL,
            model TEXT NOT NULL,
            request_id TEXT,
            input_tokens INTEGER NOT NULL DEFAULT 0,
            output_tokens INTEGER NOT NULL DEFAULT 0,
            total_tokens INTEGER NOT NULL DEFAULT 0,
            estimated_cost_usd DOUBLE PRECISION NOT NULL DEFAULT 0.0,
            latency_ms DOUBLE PRECISION NOT NULL DEFAULT 0.0,
            success INTEGER NOT NULL,
            error_code TEXT,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
        """
    )
    op.execute("CREATE INDEX llm_usage_tenant_created ON llm_usage(tenant_id, created_at DESC)")
    op.execute("CREATE INDEX llm_usage_tenant_user ON llm_usage(tenant_id, user_id)")
    op.execute("CREATE INDEX llm_usage_request ON llm_usage(request_id)")


def downgrade():
    op.drop_table("llm_usage")
