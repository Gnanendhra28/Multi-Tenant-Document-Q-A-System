"""Add monotonic tenant corpus_version counter and SECURITY DEFINER bump function."""
from alembic import op

revision = "0010_corpus_version"
down_revision = "0009_platform_delete_tenant"


def upgrade():
    op.execute("ALTER TABLE tenants ADD COLUMN IF NOT EXISTS corpus_version BIGINT NOT NULL DEFAULT 0")
    op.execute(
        """
        CREATE OR REPLACE FUNCTION qa_bump_corpus_version(p_tenant_id TEXT)
        RETURNS BIGINT
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = pg_catalog, public
        AS $$
        DECLARE
            v_ctx TEXT;
            v_ver BIGINT;
        BEGIN
            v_ctx := NULLIF(current_setting('app.tenant_id', true), '');
            IF v_ctx IS NULL OR v_ctx <> p_tenant_id THEN
                RAISE EXCEPTION 'Tenant authorization required' USING ERRCODE = '42501';
            END IF;
            UPDATE tenants
            SET corpus_version = corpus_version + 1
            WHERE id = p_tenant_id
            RETURNING corpus_version INTO v_ver;
            RETURN COALESCE(v_ver, 0);
        END;
        $$;
        """
    )
    op.execute("REVOKE ALL ON FUNCTION qa_bump_corpus_version(TEXT) FROM PUBLIC")
    op.execute("GRANT EXECUTE ON FUNCTION qa_bump_corpus_version(TEXT) TO qa_runtime_role")


def downgrade():
    op.execute("DROP FUNCTION IF EXISTS qa_bump_corpus_version(TEXT)")
    op.execute("ALTER TABLE tenants DROP COLUMN IF EXISTS corpus_version")
