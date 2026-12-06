"""Enable PostgreSQL Row-Level Security, SECURITY DEFINER system lookups, and restricted runtime role."""
from alembic import op

revision = "0005_rls_hardening"
down_revision = "0004_usage"

TENANT_TABLES = (
    "documents",
    "chunks",
    "ingestion",
    "passages",
    "postings",
    "accounts",
    "sessions",
    "jobs",
    "llm_usage",
)


def upgrade():
    op.execute(
        """
        DO $$
        BEGIN
            IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'qa_runtime_role') THEN
                CREATE ROLE qa_runtime_role NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT;
            END IF;
        END
        $$;
        """
    )

    op.execute(
        """
        CREATE OR REPLACE FUNCTION qa_auth_session(p_digest TEXT, p_now BIGINT)
        RETURNS TABLE(tenant_id TEXT, role TEXT, actor TEXT)
        LANGUAGE sql
        SECURITY DEFINER
        SET search_path = pg_catalog, public
        AS $$
            SELECT a.tenant_id, a.role, a.id AS actor
            FROM sessions s
            JOIN accounts a ON a.tenant_id = s.tenant_id AND a.id = s.account_id
            WHERE s.digest = p_digest AND s.expires > p_now;
        $$;
        """
    )

    op.execute(
        """
        CREATE OR REPLACE FUNCTION qa_auth_login(p_tenant TEXT, p_username TEXT)
        RETURNS TABLE(id TEXT, tenant_id TEXT, username TEXT, password_hash TEXT, role TEXT)
        LANGUAGE sql
        SECURITY DEFINER
        SET search_path = pg_catalog, public
        AS $$
            SELECT a.id, a.tenant_id, a.username, a.password_hash, a.role
            FROM accounts a
            JOIN tenants t ON t.id = a.tenant_id
            WHERE t.name = p_tenant AND a.username = p_username;
        $$;
        """
    )

    op.execute(
        """
        CREATE OR REPLACE FUNCTION qa_claim_job(p_now BIGINT)
        RETURNS TABLE(
            id TEXT,
            tenant_id TEXT,
            filename TEXT,
            mime TEXT,
            payload BYTEA,
            fingerprint TEXT,
            status TEXT,
            attempts INTEGER,
            lease BIGINT,
            document_id TEXT,
            failure TEXT,
            correlation TEXT
        )
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = pg_catalog, public
        AS $$
        DECLARE
            claimed_id TEXT;
            claimed_tenant TEXT;
        BEGIN
            SELECT j.id, j.tenant_id INTO claimed_id, claimed_tenant
            FROM jobs j
            WHERE j.status = 'pending' OR (j.status = 'processing' AND j.lease < p_now)
            ORDER BY j.attempts, j.id
            LIMIT 1
            FOR UPDATE SKIP LOCKED;

            IF claimed_id IS NULL THEN
                RETURN;
            END IF;

            RETURN QUERY
            UPDATE jobs j
            SET status = 'processing', lease = p_now + 300, attempts = j.attempts + 1
            WHERE j.id = claimed_id AND j.tenant_id = claimed_tenant
            RETURNING
                j.id, j.tenant_id, j.filename, j.mime, j.payload, j.fingerprint,
                'processing'::TEXT AS status, (j.attempts - 1) AS attempts,
                j.lease, j.document_id, j.failure, j.correlation;
        END;
        $$;
        """
    )

    for table in TENANT_TABLES:
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        op.execute(
            f"""
            CREATE POLICY tenant_isolation ON {table}
            USING (tenant_id = NULLIF(current_setting('app.tenant_id', true), ''))
            WITH CHECK (tenant_id = NULLIF(current_setting('app.tenant_id', true), ''))
            """
        )
        op.execute(f"GRANT SELECT, INSERT, UPDATE, DELETE ON {table} TO qa_runtime_role")

    op.execute("GRANT SELECT, INSERT ON tenants TO qa_runtime_role")
    op.execute("REVOKE ALL ON alembic_version FROM PUBLIC")
    op.execute("GRANT SELECT ON alembic_version TO qa_runtime_role")
    op.execute("REVOKE ALL ON ALL FUNCTIONS IN SCHEMA public FROM PUBLIC")
    op.execute("GRANT EXECUTE ON FUNCTION qa_auth_session(TEXT, BIGINT) TO qa_runtime_role")
    op.execute("GRANT EXECUTE ON FUNCTION qa_auth_login(TEXT, TEXT) TO qa_runtime_role")
    op.execute("GRANT EXECUTE ON FUNCTION qa_claim_job(BIGINT) TO qa_runtime_role")


def downgrade():
    for table in TENANT_TABLES:
        op.execute(f"DROP POLICY IF EXISTS tenant_isolation ON {table}")
        op.execute(f"ALTER TABLE {table} NO FORCE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} DISABLE ROW LEVEL SECURITY")
    op.execute("DROP FUNCTION IF EXISTS qa_claim_job(BIGINT)")
    op.execute("DROP FUNCTION IF EXISTS qa_auth_login(TEXT, TEXT)")
    op.execute("DROP FUNCTION IF EXISTS qa_auth_session(TEXT, BIGINT)")
