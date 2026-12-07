"""Add tenant-scoped single-use onboarding invites with PostgreSQL RLS and atomic acceptance."""
from alembic import op

revision = "0006_invites"
down_revision = "0005_rls_hardening"


def upgrade():
    op.execute(
        """
        CREATE TABLE invites (
            digest TEXT PRIMARY KEY,
            id TEXT NOT NULL UNIQUE,
            tenant_id TEXT NOT NULL REFERENCES tenants(id),
            role TEXT NOT NULL CHECK(role IN ('member','reader')),
            created_by TEXT NOT NULL,
            created_at BIGINT NOT NULL,
            expires BIGINT NOT NULL,
            used_at BIGINT,
            used_by TEXT
        )
        """
    )
    op.execute("CREATE INDEX invites_tenant ON invites(tenant_id, expires)")

    op.execute("ALTER TABLE invites ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE invites FORCE ROW LEVEL SECURITY")
    op.execute(
        """
        CREATE POLICY tenant_isolation ON invites
        USING (tenant_id = NULLIF(current_setting('app.tenant_id', true), ''))
        WITH CHECK (tenant_id = NULLIF(current_setting('app.tenant_id', true), ''))
        """
    )
    op.execute("GRANT SELECT, INSERT, UPDATE, DELETE ON invites TO qa_runtime_role")

    op.execute(
        """
        CREATE OR REPLACE FUNCTION qa_accept_invite(
            p_digest TEXT,
            p_account_id TEXT,
            p_username TEXT,
            p_password_hash TEXT,
            p_session_digest TEXT,
            p_now BIGINT,
            p_session_expires BIGINT
        )
        RETURNS TABLE(out_status TEXT, out_tenant_id TEXT, out_tenant_name TEXT, out_role TEXT, out_actor_id TEXT)
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = pg_catalog, public
        AS $$
        DECLARE
            v_id TEXT;
            v_tid TEXT;
            v_role TEXT;
            v_expires BIGINT;
            v_used_at BIGINT;
            v_inserted TEXT;
            v_tname TEXT;
        BEGIN
            SELECT i.id, i.tenant_id, i.role, i.expires, i.used_at
            INTO v_id, v_tid, v_role, v_expires, v_used_at
            FROM invites i
            WHERE i.digest = p_digest
            FOR UPDATE;

            IF v_id IS NULL OR v_used_at IS NOT NULL OR v_expires <= p_now THEN
                RETURN QUERY SELECT 'invalid'::TEXT, NULL::TEXT, NULL::TEXT, NULL::TEXT, NULL::TEXT;
                RETURN;
            END IF;

            INSERT INTO accounts(id, tenant_id, username, password_hash, role)
            VALUES (p_account_id, v_tid, p_username, p_password_hash, v_role)
            ON CONFLICT (tenant_id, username) DO NOTHING
            RETURNING accounts.id INTO v_inserted;

            IF v_inserted IS NULL THEN
                RETURN QUERY SELECT 'conflict'::TEXT, v_tid, NULL::TEXT, v_role, NULL::TEXT;
                RETURN;
            END IF;

            UPDATE invites SET used_at = p_now, used_by = p_account_id WHERE digest = p_digest;
            INSERT INTO sessions(digest, tenant_id, account_id, expires)
            VALUES (p_session_digest, v_tid, p_account_id, p_session_expires);

            SELECT t.name INTO v_tname FROM tenants t WHERE t.id = v_tid;
            RETURN QUERY SELECT 'ok'::TEXT, v_tid, COALESCE(v_tname, ''), v_role, p_account_id;
        END;
        $$;
        """
    )
    op.execute(
        "GRANT EXECUTE ON FUNCTION qa_accept_invite(TEXT, TEXT, TEXT, TEXT, TEXT, BIGINT, BIGINT) TO qa_runtime_role"
    )


def downgrade():
    op.execute("DROP FUNCTION IF EXISTS qa_accept_invite(TEXT, TEXT, TEXT, TEXT, TEXT, BIGINT, BIGINT)")
    op.execute("DROP POLICY IF EXISTS tenant_isolation ON invites")
    op.execute("ALTER TABLE invites NO FORCE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE invites DISABLE ROW LEVEL SECURITY")
    op.drop_table("invites")
