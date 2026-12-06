"""Add audited SECURITY DEFINER tenant deletion gateway and audit tenant index."""
from alembic import op

revision = "0009_platform_delete_tenant"
down_revision = "0008_platform_and_company_admin"


def upgrade():
    op.execute("CREATE INDEX IF NOT EXISTS platform_audit_tenant ON platform_audit_logs(target_tenant_id)")
    op.execute(
        """
        CREATE FUNCTION qa_platform_delete_tenant(
            p_actor_id TEXT,
            p_tenant_id TEXT,
            p_now BIGINT,
            p_audit_id TEXT
        )
        RETURNS BOOLEAN
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = pg_catalog, public
        AS $$
        DECLARE
            v_ctx TEXT;
            v_active BOOLEAN;
            v_name TEXT;
        BEGIN
            v_ctx := NULLIF(current_setting('app.platform_actor_id', true), '');
            SELECT EXISTS(SELECT 1 FROM platform_accounts pa WHERE pa.id = p_actor_id AND pa.status = 'active') INTO v_active;
            IF v_ctx IS NULL OR v_ctx <> p_actor_id OR NOT v_active THEN
                RAISE EXCEPTION 'Platform authorization required' USING ERRCODE = '42501';
            END IF;

            SELECT t.name INTO v_name FROM tenants t WHERE t.id = p_tenant_id FOR UPDATE;
            IF v_name IS NULL THEN
                RETURN FALSE;
            END IF;

            DELETE FROM postings WHERE tenant_id = p_tenant_id;
            DELETE FROM passages WHERE tenant_id = p_tenant_id;
            DELETE FROM ingestion WHERE tenant_id = p_tenant_id;
            DELETE FROM chunks WHERE tenant_id = p_tenant_id;
            DELETE FROM jobs WHERE tenant_id = p_tenant_id;
            DELETE FROM documents WHERE tenant_id = p_tenant_id;
            DELETE FROM llm_usage WHERE tenant_id = p_tenant_id;
            DELETE FROM invites WHERE tenant_id = p_tenant_id;
            DELETE FROM account_tokens WHERE tenant_id = p_tenant_id;
            DELETE FROM sessions WHERE tenant_id = p_tenant_id;
            DELETE FROM tenant_key_sessions WHERE tenant_id = p_tenant_id;
            DELETE FROM accounts WHERE tenant_id = p_tenant_id;
            DELETE FROM tenants WHERE id = p_tenant_id;

            INSERT INTO platform_audit_logs(id, actor_id, action, target_tenant_id, target_account_id, metadata, created_at)
            VALUES (
                p_audit_id,
                p_actor_id,
                'tenant_deleted',
                p_tenant_id,
                NULL,
                json_build_object('tenant_name', v_name)::TEXT,
                p_now
            );
            RETURN TRUE;
        END;
        $$;
        """
    )
    op.execute("REVOKE ALL ON FUNCTION qa_platform_delete_tenant(TEXT, TEXT, BIGINT, TEXT) FROM PUBLIC")
    op.execute("GRANT EXECUTE ON FUNCTION qa_platform_delete_tenant(TEXT, TEXT, BIGINT, TEXT) TO qa_runtime_role")


def downgrade():
    op.execute("DROP FUNCTION IF EXISTS qa_platform_delete_tenant(TEXT, TEXT, BIGINT, TEXT)")
    op.execute("DROP INDEX IF EXISTS platform_audit_tenant")
