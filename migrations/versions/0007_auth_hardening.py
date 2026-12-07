"""Harden account status enforcement, revocable tenant-key browser sessions, and tenant key rotation under PostgreSQL RLS."""
from alembic import op

revision = "0007_auth_hardening"
down_revision = "0006_invites"


def upgrade():
    op.execute("ALTER TABLE accounts ADD COLUMN status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active','disabled'))")
    op.execute(
        """
        CREATE TABLE tenant_key_sessions (
            digest TEXT PRIMARY KEY,
            tenant_id TEXT NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
            expires BIGINT NOT NULL
        )
        """
    )
    op.execute("CREATE INDEX tenant_key_session_expiry ON tenant_key_sessions(expires)")

    op.execute("ALTER TABLE tenant_key_sessions ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE tenant_key_sessions FORCE ROW LEVEL SECURITY")
    op.execute(
        """
        CREATE POLICY tenant_isolation ON tenant_key_sessions
        USING (tenant_id = NULLIF(current_setting('app.tenant_id', true), ''))
        WITH CHECK (tenant_id = NULLIF(current_setting('app.tenant_id', true), ''))
        """
    )
    op.execute("GRANT SELECT, INSERT, UPDATE, DELETE ON tenant_key_sessions TO qa_runtime_role")

    # Drop old signatures before changing return columns on qa_auth_login
    op.execute("DROP FUNCTION IF EXISTS qa_auth_login(TEXT, TEXT)")
    op.execute(
        """
        CREATE FUNCTION qa_auth_login(p_tenant TEXT, p_username TEXT)
        RETURNS TABLE(id TEXT, tenant_id TEXT, username TEXT, password_hash TEXT, role TEXT, status TEXT)
        LANGUAGE sql
        SECURITY DEFINER
        SET search_path = pg_catalog, public
        AS $$
            SELECT a.id, a.tenant_id, a.username, a.password_hash, a.role, a.status
            FROM accounts a
            JOIN tenants t ON t.id = a.tenant_id
            WHERE t.name = p_tenant AND a.username = p_username;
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
            WHERE s.digest = p_digest AND s.expires > p_now AND a.status = 'active'
            UNION ALL
            SELECT tks.tenant_id, 'admin'::TEXT AS role, tks.tenant_id AS actor
            FROM tenant_key_sessions tks
            WHERE tks.digest = p_digest AND tks.expires > p_now;
        $$;
        """
    )

    op.execute(
        """
        CREATE OR REPLACE FUNCTION qa_exchange_tenant_key(p_key_digest TEXT, p_session_digest TEXT, p_expires BIGINT)
        RETURNS TABLE(out_tenant_id TEXT, out_tenant_name TEXT)
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = pg_catalog, public
        AS $$
        DECLARE
            v_tid TEXT;
            v_tname TEXT;
        BEGIN
            SELECT t.id, t.name INTO v_tid, v_tname FROM tenants t WHERE t.key_hash = p_key_digest;
            IF v_tid IS NULL THEN
                RETURN;
            END IF;
            INSERT INTO tenant_key_sessions(digest, tenant_id, expires)
            VALUES (p_session_digest, v_tid, p_expires);
            RETURN QUERY SELECT v_tid, v_tname;
        END;
        $$;
        """
    )

    op.execute(
        """
        CREATE OR REPLACE FUNCTION qa_rotate_tenant_key(p_tenant_id TEXT, p_new_key_digest TEXT)
        RETURNS BOOLEAN
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = pg_catalog, public
        AS $$
        DECLARE
            v_ctx TEXT;
        BEGIN
            v_ctx := NULLIF(current_setting('app.tenant_id', true), '');
            IF v_ctx IS NULL OR v_ctx <> p_tenant_id THEN
                RAISE EXCEPTION 'Tenant context mismatch' USING ERRCODE = '42501';
            END IF;
            UPDATE tenants SET key_hash = p_new_key_digest WHERE id = p_tenant_id;
            IF NOT FOUND THEN
                RETURN FALSE;
            END IF;
            DELETE FROM tenant_key_sessions WHERE tenant_id = p_tenant_id;
            RETURN TRUE;
        END;
        $$;
        """
    )

    op.execute("REVOKE ALL ON FUNCTION qa_auth_login(TEXT, TEXT) FROM PUBLIC")
    op.execute("REVOKE ALL ON FUNCTION qa_auth_session(TEXT, BIGINT) FROM PUBLIC")
    op.execute("REVOKE ALL ON FUNCTION qa_exchange_tenant_key(TEXT, TEXT, BIGINT) FROM PUBLIC")
    op.execute("REVOKE ALL ON FUNCTION qa_rotate_tenant_key(TEXT, TEXT) FROM PUBLIC")

    op.execute("GRANT EXECUTE ON FUNCTION qa_auth_login(TEXT, TEXT) TO qa_runtime_role")
    op.execute("GRANT EXECUTE ON FUNCTION qa_auth_session(TEXT, BIGINT) TO qa_runtime_role")
    op.execute("GRANT EXECUTE ON FUNCTION qa_exchange_tenant_key(TEXT, TEXT, BIGINT) TO qa_runtime_role")
    op.execute("GRANT EXECUTE ON FUNCTION qa_rotate_tenant_key(TEXT, TEXT) TO qa_runtime_role")


def downgrade():
    op.execute("DROP FUNCTION IF EXISTS qa_rotate_tenant_key(TEXT, TEXT)")
    op.execute("DROP FUNCTION IF EXISTS qa_exchange_tenant_key(TEXT, TEXT, BIGINT)")
    op.execute("DROP FUNCTION IF EXISTS qa_auth_login(TEXT, TEXT)")
    op.execute(
        """
        CREATE FUNCTION qa_auth_login(p_tenant TEXT, p_username TEXT)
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
    op.execute("DROP POLICY IF EXISTS tenant_isolation ON tenant_key_sessions")
    op.execute("ALTER TABLE tenant_key_sessions NO FORCE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE tenant_key_sessions DISABLE ROW LEVEL SECURITY")
    op.drop_table("tenant_key_sessions")
    op.execute("ALTER TABLE accounts DROP COLUMN IF EXISTS status")
