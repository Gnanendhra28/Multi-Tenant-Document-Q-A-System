"""Introduce System Owner platform boundary, single Company Admin invariant, tenant lifecycle, and hardened RLS."""
import logging
from alembic import op
from sqlalchemy import text

revision = "0008_platform_and_company_admin"
down_revision = "0007_auth_hardening"

logger = logging.getLogger("alembic.runtime.migration")


def _check_legacy_admins(conn) -> dict:
    rows = conn.execute(
        text(
            """
            SELECT t.id AS tenant_id, t.name AS tenant_name, a.id AS admin_id, a.username, a.role, a.status
            FROM tenants t
            LEFT JOIN accounts a ON a.tenant_id = t.id AND a.role IN ('admin', 'company_admin')
            ORDER BY t.name, a.username
            """
        )
    ).mappings().all()

    grouped: dict[str, dict] = {}
    for r in rows:
        tid = r["tenant_id"]
        entry = grouped.setdefault(tid, {"tenant_id": tid, "tenant_name": r["tenant_name"], "admins": []})
        if r["admin_id"] is not None:
            entry["admins"].append({"id": r["admin_id"], "username": r["username"], "role": r["role"], "status": r["status"]})

    zero_admins = [e for e in grouped.values() if len(e["admins"]) == 0]
    single_admins = [e for e in grouped.values() if len(e["admins"]) == 1]
    multi_admins = [e for e in grouped.values() if len(e["admins"]) > 1]

    report = {
        "zero_admin_tenants": [{"tenant_id": e["tenant_id"], "tenant_name": e["tenant_name"]} for e in zero_admins],
        "single_admin_tenants": [
            {"tenant_id": e["tenant_id"], "tenant_name": e["tenant_name"], "admin_username": e["admins"][0]["username"]}
            for e in single_admins
        ],
        "multi_admin_tenants": [
            {
                "tenant_id": e["tenant_id"],
                "tenant_name": e["tenant_name"],
                "admin_count": len(e["admins"]),
                "usernames": [a["username"] for a in e["admins"]],
            }
            for e in multi_admins
        ],
    }
    logger.info(
        "Migration 0008 reconciliation report: zero_admin=%d single_admin=%d multi_admin=%d",
        len(report["zero_admin_tenants"]),
        len(report["single_admin_tenants"]),
        len(report["multi_admin_tenants"]),
    )
    if multi_admins:
        details = "; ".join(
            f"{m['tenant_name']} ({m['tenant_id']}): {m['admin_count']} admins {m['usernames']}"
            for m in report["multi_admin_tenants"]
        )
        raise RuntimeError(
            "Migration 0008 aborted: existing tenant(s) have multiple admin accounts. "
            f"Resolve manually before upgrading: {details}"
        )
    return report


def upgrade():
    conn = op.get_bind()
    _check_legacy_admins(conn)

    # 1. Dedicated Platform Identity & Audit Tables
    op.execute(
        """
        CREATE TABLE platform_accounts (
            id TEXT PRIMARY KEY NOT NULL,
            username TEXT UNIQUE NOT NULL CHECK(length(trim(username)) > 0),
            password_hash TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active', 'disabled')),
            singleton_guard INTEGER NOT NULL DEFAULT 1 CHECK(singleton_guard = 1),
            created_at BIGINT NOT NULL,
            UNIQUE (singleton_guard)
        )
        """
    )
    op.execute(
        """
        CREATE TABLE platform_sessions (
            digest TEXT PRIMARY KEY NOT NULL,
            account_id TEXT NOT NULL REFERENCES platform_accounts(id) ON DELETE CASCADE,
            expires BIGINT NOT NULL
        )
        """
    )
    op.execute("CREATE INDEX platform_session_expiry ON platform_sessions(expires)")
    op.execute(
        """
        CREATE TABLE platform_audit_logs (
            id TEXT PRIMARY KEY NOT NULL,
            actor_id TEXT REFERENCES platform_accounts(id),
            action TEXT NOT NULL,
            target_tenant_id TEXT,
            target_account_id TEXT,
            metadata TEXT NOT NULL DEFAULT '{}',
            created_at BIGINT NOT NULL
        )
        """
    )
    op.execute("CREATE INDEX platform_audit_created ON platform_audit_logs(created_at DESC, id)")

    # 2. Tenant Lifecycle Columns
    op.execute("ALTER TABLE tenants ADD COLUMN status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active', 'suspended'))")
    op.execute("ALTER TABLE tenants ADD COLUMN created_at BIGINT NOT NULL DEFAULT 0")
    op.execute("CREATE INDEX tenants_status ON tenants(status)")

    # 3. Accounts Role Rename (admin -> company_admin), Password Lifecycle & Single-Admin Invariant
    op.execute(
        """
        DO $$
        DECLARE
            c RECORD;
        BEGIN
            FOR c IN
                SELECT conname, pg_get_constraintdef(oid) AS def
                FROM pg_constraint
                WHERE conrelid = 'accounts'::regclass AND contype = 'c'
            LOOP
                IF c.def ~* '\\mrole\\M' OR c.def ~* '\\mstatus\\M' THEN
                    EXECUTE format('ALTER TABLE accounts DROP CONSTRAINT %I', c.conname);
                END IF;
            END LOOP;
        END
        $$;
        """
    )
    op.execute("UPDATE accounts SET role = 'company_admin' WHERE role = 'admin'")
    op.execute("ALTER TABLE accounts ADD CONSTRAINT accounts_role_check CHECK(role IN ('company_admin', 'member', 'reader'))")
    op.execute("ALTER TABLE accounts ADD CONSTRAINT accounts_status_check CHECK(status IN ('active', 'pending', 'disabled'))")
    op.execute("ALTER TABLE accounts ADD COLUMN must_change_password INTEGER NOT NULL DEFAULT 0 CHECK(must_change_password IN (0, 1))")
    op.execute("ALTER TABLE accounts ADD COLUMN password_changed_at BIGINT")
    op.execute("CREATE UNIQUE INDEX uniq_tenant_company_admin ON accounts(tenant_id) WHERE role = 'company_admin'")

    # 4. Single-use Hashed Account Tokens (Company Admin Activation & Password Reset) with Forced RLS
    op.execute(
        """
        CREATE TABLE account_tokens (
            digest TEXT PRIMARY KEY NOT NULL,
            id TEXT NOT NULL UNIQUE,
            tenant_id TEXT NOT NULL,
            account_id TEXT NOT NULL,
            purpose TEXT NOT NULL CHECK(purpose IN ('company_admin_activation', 'password_reset')),
            created_by TEXT NOT NULL,
            created_at BIGINT NOT NULL,
            expires BIGINT NOT NULL,
            used_at BIGINT,
            FOREIGN KEY (tenant_id, account_id) REFERENCES accounts(tenant_id, id) ON DELETE CASCADE
        )
        """
    )
    op.execute("CREATE INDEX account_tokens_lookup ON account_tokens(tenant_id, account_id, purpose, expires)")
    op.execute("ALTER TABLE account_tokens ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE account_tokens FORCE ROW LEVEL SECURITY")
    op.execute(
        """
        CREATE POLICY tenant_isolation ON account_tokens
        USING (tenant_id = NULLIF(current_setting('app.tenant_id', true), ''))
        WITH CHECK (tenant_id = NULLIF(current_setting('app.tenant_id', true), ''))
        """
    )
    op.execute("GRANT SELECT, INSERT, UPDATE, DELETE ON account_tokens TO qa_runtime_role")

    # 5. Lock Down tenants Direct Privileges & Apply Forced Self-Read RLS
    op.execute("REVOKE ALL ON tenants FROM qa_runtime_role")
    op.execute("ALTER TABLE tenants ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE tenants FORCE ROW LEVEL SECURITY")
    op.execute(
        """
        CREATE POLICY tenant_self_read ON tenants FOR SELECT
        USING (id = NULLIF(current_setting('app.tenant_id', true), ''))
        """
    )
    op.execute("GRANT SELECT ON tenants TO qa_runtime_role")

    # 6. Platform Tables Forced RLS + Strict Runtime Role Grants
    op.execute("ALTER TABLE platform_accounts ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE platform_accounts FORCE ROW LEVEL SECURITY")
    op.execute(
        """
        CREATE POLICY platform_self_access ON platform_accounts FOR SELECT
        USING (id = NULLIF(current_setting('app.platform_actor_id', true), ''))
        """
    )
    op.execute("GRANT SELECT ON platform_accounts TO qa_runtime_role")

    op.execute("ALTER TABLE platform_sessions ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE platform_sessions FORCE ROW LEVEL SECURITY")
    op.execute(
        """
        CREATE POLICY platform_session_isolation ON platform_sessions
        USING (account_id = NULLIF(current_setting('app.platform_actor_id', true), ''))
        WITH CHECK (account_id = NULLIF(current_setting('app.platform_actor_id', true), ''))
        """
    )
    op.execute("GRANT SELECT, INSERT, DELETE ON platform_sessions TO qa_runtime_role")

    op.execute("ALTER TABLE platform_audit_logs ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE platform_audit_logs FORCE ROW LEVEL SECURITY")
    op.execute(
        """
        CREATE POLICY platform_audit_isolation ON platform_audit_logs FOR SELECT
        USING (
            EXISTS (
                SELECT 1 FROM platform_accounts pa
                WHERE pa.id = NULLIF(current_setting('app.platform_actor_id', true), '')
                  AND pa.status = 'active'
            )
        )
        """
    )
    op.execute("GRANT SELECT ON platform_audit_logs TO qa_runtime_role")

    # 7. Updated Tenant Auth / Worker SECURITY DEFINER Functions (Enforce tenants.status = 'active')
    op.execute("DROP FUNCTION IF EXISTS qa_auth_login(TEXT, TEXT)")
    op.execute(
        """
        CREATE FUNCTION qa_auth_login(p_tenant TEXT, p_username TEXT)
        RETURNS TABLE(
            id TEXT,
            tenant_id TEXT,
            username TEXT,
            password_hash TEXT,
            role TEXT,
            status TEXT,
            must_change_password INTEGER
        )
        LANGUAGE sql
        SECURITY DEFINER
        SET search_path = pg_catalog, public
        AS $$
            SELECT a.id, a.tenant_id, a.username, a.password_hash, a.role, a.status, a.must_change_password
            FROM accounts a
            JOIN tenants t ON t.id = a.tenant_id
            WHERE t.name = p_tenant AND a.username = p_username AND t.status = 'active';
        $$;
        """
    )

    op.execute("DROP FUNCTION IF EXISTS qa_auth_session(TEXT, BIGINT)")
    op.execute(
        """
        CREATE FUNCTION qa_auth_session(p_digest TEXT, p_now BIGINT)
        RETURNS TABLE(tenant_id TEXT, role TEXT, actor TEXT, auth_kind TEXT, must_change_password INTEGER)
        LANGUAGE sql
        SECURITY DEFINER
        SET search_path = pg_catalog, public
        AS $$
            SELECT a.tenant_id, a.role, a.id AS actor, 'account'::TEXT AS auth_kind, a.must_change_password
            FROM sessions s
            JOIN accounts a ON a.tenant_id = s.tenant_id AND a.id = s.account_id
            JOIN tenants t ON t.id = a.tenant_id
            WHERE s.digest = p_digest AND s.expires > p_now AND a.status = 'active' AND t.status = 'active'
            UNION ALL
            SELECT tks.tenant_id, 'company_admin'::TEXT AS role, tks.tenant_id AS actor, 'tenant_key'::TEXT AS auth_kind, 0 AS must_change_password
            FROM tenant_key_sessions tks
            JOIN tenants t ON t.id = tks.tenant_id
            WHERE tks.digest = p_digest AND tks.expires > p_now AND t.status = 'active';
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
            SELECT t.id, t.name INTO v_tid, v_tname
            FROM tenants t
            WHERE t.key_hash = p_key_digest AND t.status = 'active';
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
            v_tstatus TEXT;
        BEGIN
            SELECT i.id, i.tenant_id, i.role, i.expires, i.used_at, t.name, t.status
            INTO v_id, v_tid, v_role, v_expires, v_used_at, v_tname, v_tstatus
            FROM invites i
            JOIN tenants t ON t.id = i.tenant_id
            WHERE i.digest = p_digest
            FOR UPDATE OF i;

            IF v_id IS NULL OR v_used_at IS NOT NULL OR v_expires <= p_now OR v_tstatus <> 'active' THEN
                RETURN QUERY SELECT 'invalid'::TEXT, NULL::TEXT, NULL::TEXT, NULL::TEXT, NULL::TEXT;
                RETURN;
            END IF;

            INSERT INTO accounts(id, tenant_id, username, password_hash, role, status, must_change_password, password_changed_at)
            VALUES (p_account_id, v_tid, p_username, p_password_hash, v_role, 'active', 0, p_now)
            ON CONFLICT (tenant_id, username) DO NOTHING
            RETURNING accounts.id INTO v_inserted;

            IF v_inserted IS NULL THEN
                RETURN QUERY SELECT 'conflict'::TEXT, v_tid, NULL::TEXT, v_role, NULL::TEXT;
                RETURN;
            END IF;

            UPDATE invites SET used_at = p_now, used_by = p_account_id WHERE digest = p_digest;
            INSERT INTO sessions(digest, tenant_id, account_id, expires)
            VALUES (p_session_digest, v_tid, p_account_id, p_session_expires);

            RETURN QUERY SELECT 'ok'::TEXT, v_tid, COALESCE(v_tname, ''), v_role, p_account_id;
        END;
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
            JOIN tenants t ON t.id = j.tenant_id
            WHERE t.status = 'active'
              AND (j.status = 'pending' OR (j.status = 'processing' AND j.lease < p_now))
            ORDER BY j.attempts, j.id
            LIMIT 1
            FOR UPDATE OF j SKIP LOCKED;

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

    # 8. Recovery Key Audit Helper & Token Redemption SECURITY DEFINER Functions
    op.execute(
        """
        CREATE FUNCTION qa_auth_recovery_key(p_key_digest TEXT, p_audit_id TEXT, p_now BIGINT)
        RETURNS TABLE(tenant_id TEXT, role TEXT, actor TEXT)
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = pg_catalog, public
        AS $$
        DECLARE
            v_tid TEXT;
        BEGIN
            SELECT t.id INTO v_tid
            FROM tenants t
            WHERE t.key_hash = p_key_digest AND t.status = 'active';
            IF v_tid IS NULL THEN
                RETURN;
            END IF;
            RETURN QUERY SELECT v_tid, 'company_admin'::TEXT, v_tid;
        END;
        $$;
        """
    )

    op.execute(
        """
        CREATE FUNCTION qa_record_recovery_audit(
            p_audit_id TEXT,
            p_action TEXT,
            p_tenant_id TEXT,
            p_metadata TEXT,
            p_now BIGINT
        )
        RETURNS VOID
        LANGUAGE sql
        SECURITY DEFINER
        SET search_path = pg_catalog, public
        AS $$
            INSERT INTO platform_audit_logs(id, actor_id, action, target_tenant_id, target_account_id, metadata, created_at)
            VALUES (p_audit_id, NULL, p_action, p_tenant_id, NULL, COALESCE(p_metadata, '{}'), p_now);
        $$;
        """
    )

    op.execute(
        """
        CREATE FUNCTION qa_redeem_account_token(
            p_digest TEXT,
            p_purpose TEXT,
            p_password_hash TEXT,
            p_session_digest TEXT,
            p_now BIGINT,
            p_session_expires BIGINT,
            p_audit_id TEXT
        )
        RETURNS TABLE(
            out_status TEXT,
            out_tenant_id TEXT,
            out_tenant_name TEXT,
            out_role TEXT,
            out_actor_id TEXT,
            out_username TEXT
        )
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = pg_catalog, public
        AS $$
        DECLARE
            v_tok_id TEXT;
            v_tid TEXT;
            v_aid TEXT;
            v_expires BIGINT;
            v_used_at BIGINT;
            v_role TEXT;
            v_acc_status TEXT;
            v_uname TEXT;
            v_tname TEXT;
            v_tstatus TEXT;
        BEGIN
            SELECT atok.id, atok.tenant_id, atok.account_id, atok.expires, atok.used_at,
                   a.role, a.status, a.username, t.name, t.status
            INTO v_tok_id, v_tid, v_aid, v_expires, v_used_at,
                 v_role, v_acc_status, v_uname, v_tname, v_tstatus
            FROM account_tokens atok
            JOIN accounts a ON a.tenant_id = atok.tenant_id AND a.id = atok.account_id
            JOIN tenants t ON t.id = atok.tenant_id
            WHERE atok.digest = p_digest AND atok.purpose = p_purpose
            FOR UPDATE OF atok, a;

            IF v_tok_id IS NULL OR v_used_at IS NOT NULL OR v_expires <= p_now OR v_tstatus <> 'active' THEN
                RETURN QUERY SELECT 'invalid'::TEXT, NULL::TEXT, NULL::TEXT, NULL::TEXT, NULL::TEXT, NULL::TEXT;
                RETURN;
            END IF;

            IF p_purpose = 'company_admin_activation' AND (v_role <> 'company_admin' OR v_acc_status = 'disabled') THEN
                RETURN QUERY SELECT 'invalid'::TEXT, NULL::TEXT, NULL::TEXT, NULL::TEXT, NULL::TEXT, NULL::TEXT;
                RETURN;
            END IF;

            IF p_purpose = 'password_reset' AND v_acc_status <> 'active' THEN
                RETURN QUERY SELECT 'invalid'::TEXT, NULL::TEXT, NULL::TEXT, NULL::TEXT, NULL::TEXT, NULL::TEXT;
                RETURN;
            END IF;

            UPDATE accounts
            SET password_hash = p_password_hash,
                status = 'active',
                must_change_password = 0,
                password_changed_at = p_now
            WHERE tenant_id = v_tid AND id = v_aid;

            UPDATE account_tokens
            SET used_at = p_now
            WHERE tenant_id = v_tid AND account_id = v_aid AND purpose = p_purpose AND used_at IS NULL;

            IF p_purpose = 'password_reset' THEN
                DELETE FROM sessions WHERE tenant_id = v_tid AND account_id = v_aid;
            END IF;

            INSERT INTO sessions(digest, tenant_id, account_id, expires)
            VALUES (p_session_digest, v_tid, v_aid, p_session_expires);

            IF p_purpose = 'company_admin_activation' THEN
                INSERT INTO platform_audit_logs(id, actor_id, action, target_tenant_id, target_account_id, metadata, created_at)
                VALUES (p_audit_id, NULL, 'company_admin_activated', v_tid, v_aid, '{"via":"activation_token"}', p_now);
            END IF;

            RETURN QUERY SELECT 'ok'::TEXT, v_tid, COALESCE(v_tname, ''), v_role, v_aid, v_uname;
        END;
        $$;
        """
    )

    # 9. Platform Auth & Governance SECURITY DEFINER Functions
    op.execute(
        """
        CREATE FUNCTION qa_platform_auth_login(p_username TEXT)
        RETURNS TABLE(id TEXT, username TEXT, password_hash TEXT, status TEXT)
        LANGUAGE sql
        SECURITY DEFINER
        SET search_path = pg_catalog, public
        AS $$
            SELECT pa.id, pa.username, pa.password_hash, pa.status
            FROM platform_accounts pa
            WHERE pa.username = p_username;
        $$;
        """
    )

    op.execute(
        """
        CREATE FUNCTION qa_platform_auth_session(p_digest TEXT, p_now BIGINT)
        RETURNS TABLE(actor_id TEXT, username TEXT)
        LANGUAGE sql
        SECURITY DEFINER
        SET search_path = pg_catalog, public
        AS $$
            SELECT pa.id AS actor_id, pa.username
            FROM platform_sessions ps
            JOIN platform_accounts pa ON pa.id = ps.account_id
            WHERE ps.digest = p_digest AND ps.expires > p_now AND pa.status = 'active';
        $$;
        """
    )

    op.execute(
        """
        CREATE FUNCTION qa_platform_create_tenant(
            p_actor_id TEXT,
            p_tenant_id TEXT,
            p_tenant_name TEXT,
            p_key_hash TEXT,
            p_admin_id TEXT,
            p_admin_username TEXT,
            p_admin_pw_hash TEXT,
            p_token_digest TEXT,
            p_token_id TEXT,
            p_now BIGINT,
            p_token_expires BIGINT,
            p_audit_id TEXT
        )
        RETURNS TEXT
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = pg_catalog, public
        AS $$
        DECLARE
            v_ctx TEXT;
            v_active BOOLEAN;
            v_inserted_tid TEXT;
        BEGIN
            v_ctx := NULLIF(current_setting('app.platform_actor_id', true), '');
            SELECT EXISTS(SELECT 1 FROM platform_accounts pa WHERE pa.id = p_actor_id AND pa.status = 'active') INTO v_active;
            IF v_ctx IS NULL OR v_ctx <> p_actor_id OR NOT v_active THEN
                RAISE EXCEPTION 'Platform authorization required' USING ERRCODE = '42501';
            END IF;

            INSERT INTO tenants(id, name, key_hash, status, created_at)
            VALUES (p_tenant_id, p_tenant_name, p_key_hash, 'active', p_now)
            ON CONFLICT (name) DO NOTHING
            RETURNING id INTO v_inserted_tid;

            IF v_inserted_tid IS NULL THEN
                RETURN 'conflict_tenant';
            END IF;

            INSERT INTO accounts(id, tenant_id, username, password_hash, role, status, must_change_password, password_changed_at)
            VALUES (p_admin_id, p_tenant_id, p_admin_username, p_admin_pw_hash, 'company_admin', 'pending', 1, NULL);

            INSERT INTO account_tokens(digest, id, tenant_id, account_id, purpose, created_by, created_at, expires, used_at)
            VALUES (p_token_digest, p_token_id, p_tenant_id, p_admin_id, 'company_admin_activation', p_actor_id, p_now, p_token_expires, NULL);

            INSERT INTO platform_audit_logs(id, actor_id, action, target_tenant_id, target_account_id, metadata, created_at)
            VALUES (
                p_audit_id, p_actor_id, 'tenant_provisioned', p_tenant_id, p_admin_id,
                json_build_object('tenant_name', p_tenant_name, 'admin_username', p_admin_username)::TEXT,
                p_now
            );

            RETURN 'ok';
        END;
        $$;
        """
    )

    op.execute(
        """
        CREATE FUNCTION qa_platform_set_tenant_status(
            p_actor_id TEXT,
            p_tenant_id TEXT,
            p_status TEXT,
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
        BEGIN
            v_ctx := NULLIF(current_setting('app.platform_actor_id', true), '');
            SELECT EXISTS(SELECT 1 FROM platform_accounts pa WHERE pa.id = p_actor_id AND pa.status = 'active') INTO v_active;
            IF v_ctx IS NULL OR v_ctx <> p_actor_id OR NOT v_active THEN
                RAISE EXCEPTION 'Platform authorization required' USING ERRCODE = '42501';
            END IF;

            UPDATE tenants SET status = p_status WHERE id = p_tenant_id;
            IF NOT FOUND THEN
                RETURN FALSE;
            END IF;

            IF p_status = 'suspended' THEN
                DELETE FROM sessions WHERE tenant_id = p_tenant_id;
                DELETE FROM tenant_key_sessions WHERE tenant_id = p_tenant_id;
            END IF;

            INSERT INTO platform_audit_logs(id, actor_id, action, target_tenant_id, target_account_id, metadata, created_at)
            VALUES (
                p_audit_id, p_actor_id,
                CASE WHEN p_status = 'suspended' THEN 'tenant_suspended' ELSE 'tenant_activated' END,
                p_tenant_id, NULL, json_build_object('status', p_status)::TEXT, p_now
            );
            RETURN TRUE;
        END;
        $$;
        """
    )

    op.execute(
        """
        CREATE FUNCTION qa_platform_replace_company_admin(
            p_actor_id TEXT,
            p_tenant_id TEXT,
            p_new_admin_id TEXT,
            p_new_username TEXT,
            p_new_pw_hash TEXT,
            p_token_digest TEXT,
            p_token_id TEXT,
            p_now BIGINT,
            p_token_expires BIGINT,
            p_audit_id TEXT,
            p_promote_existing_id TEXT
        )
        RETURNS TABLE(out_status TEXT, out_account_id TEXT, out_username TEXT)
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = pg_catalog, public
        AS $$
        DECLARE
            v_ctx TEXT;
            v_active BOOLEAN;
            v_tstatus TEXT;
            v_old_id TEXT;
            v_old_uname TEXT;
            v_target_id TEXT;
            v_target_uname TEXT;
        BEGIN
            v_ctx := NULLIF(current_setting('app.platform_actor_id', true), '');
            SELECT EXISTS(SELECT 1 FROM platform_accounts pa WHERE pa.id = p_actor_id AND pa.status = 'active') INTO v_active;
            IF v_ctx IS NULL OR v_ctx <> p_actor_id OR NOT v_active THEN
                RAISE EXCEPTION 'Platform authorization required' USING ERRCODE = '42501';
            END IF;

            SELECT t.status INTO v_tstatus FROM tenants t WHERE t.id = p_tenant_id FOR UPDATE;
            IF v_tstatus IS NULL THEN
                RETURN QUERY SELECT 'not_found'::TEXT, NULL::TEXT, NULL::TEXT;
                RETURN;
            END IF;

            SELECT a.id, a.username INTO v_old_id, v_old_uname
            FROM accounts a
            WHERE a.tenant_id = p_tenant_id AND a.role = 'company_admin'
            FOR UPDATE;

            IF p_promote_existing_id IS NOT NULL THEN
                SELECT a.id, a.username INTO v_target_id, v_target_uname
                FROM accounts a
                WHERE a.tenant_id = p_tenant_id AND a.id = p_promote_existing_id
                FOR UPDATE;
                IF v_target_id IS NULL THEN
                    RETURN QUERY SELECT 'target_not_found'::TEXT, NULL::TEXT, NULL::TEXT;
                    RETURN;
                END IF;
                IF v_old_id IS NOT NULL AND v_old_id = v_target_id THEN
                    RETURN QUERY SELECT 'already_admin'::TEXT, v_target_id, v_target_uname;
                    RETURN;
                END IF;
            ELSE
                IF EXISTS (SELECT 1 FROM accounts a WHERE a.tenant_id = p_tenant_id AND a.username = p_new_username) THEN
                    RETURN QUERY SELECT 'conflict_username'::TEXT, NULL::TEXT, NULL::TEXT;
                    RETURN;
                END IF;
                v_target_id := p_new_admin_id;
                v_target_uname := p_new_username;
            END IF;

            IF v_old_id IS NOT NULL THEN
                DELETE FROM sessions WHERE tenant_id = p_tenant_id AND account_id = v_old_id;
                UPDATE account_tokens
                SET used_at = p_now
                WHERE tenant_id = p_tenant_id AND account_id = v_old_id AND used_at IS NULL;
                UPDATE accounts
                SET role = 'member', status = 'disabled'
                WHERE tenant_id = p_tenant_id AND id = v_old_id;
            END IF;

            IF p_promote_existing_id IS NOT NULL THEN
                DELETE FROM sessions WHERE tenant_id = p_tenant_id AND account_id = v_target_id;
                UPDATE account_tokens
                SET used_at = p_now
                WHERE tenant_id = p_tenant_id AND account_id = v_target_id AND used_at IS NULL;
                UPDATE accounts
                SET role = 'company_admin', status = 'pending', must_change_password = 1, password_hash = p_new_pw_hash
                WHERE tenant_id = p_tenant_id AND id = v_target_id;
            ELSE
                INSERT INTO accounts(id, tenant_id, username, password_hash, role, status, must_change_password, password_changed_at)
                VALUES (v_target_id, p_tenant_id, v_target_uname, p_new_pw_hash, 'company_admin', 'pending', 1, NULL);
            END IF;

            INSERT INTO account_tokens(digest, id, tenant_id, account_id, purpose, created_by, created_at, expires, used_at)
            VALUES (p_token_digest, p_token_id, p_tenant_id, v_target_id, 'company_admin_activation', p_actor_id, p_now, p_token_expires, NULL);

            INSERT INTO platform_audit_logs(id, actor_id, action, target_tenant_id, target_account_id, metadata, created_at)
            VALUES (
                p_audit_id, p_actor_id, 'company_admin_replaced', p_tenant_id, v_target_id,
                json_build_object(
                    'previous_admin_id', v_old_id,
                    'previous_admin_username', v_old_uname,
                    'new_admin_username', v_target_uname
                )::TEXT,
                p_now
            );

            RETURN QUERY SELECT 'ok'::TEXT, v_target_id, v_target_uname;
        END;
        $$;
        """
    )

    op.execute(
        """
        CREATE FUNCTION qa_platform_list_tenants(p_actor_id TEXT)
        RETURNS TABLE(
            id TEXT,
            name TEXT,
            status TEXT,
            created_at BIGINT,
            company_admin_id TEXT,
            company_admin_username TEXT,
            company_admin_status TEXT,
            user_count BIGINT,
            document_count BIGINT,
            llm_request_count BIGINT
        )
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = pg_catalog, public
        AS $$
        DECLARE
            v_ctx TEXT;
            v_active BOOLEAN;
        BEGIN
            v_ctx := NULLIF(current_setting('app.platform_actor_id', true), '');
            SELECT EXISTS(SELECT 1 FROM platform_accounts pa WHERE pa.id = p_actor_id AND pa.status = 'active') INTO v_active;
            IF v_ctx IS NULL OR v_ctx <> p_actor_id OR NOT v_active THEN
                RAISE EXCEPTION 'Platform authorization required' USING ERRCODE = '42501';
            END IF;

            RETURN QUERY
            SELECT
                t.id,
                t.name,
                t.status,
                t.created_at,
                ca.id AS company_admin_id,
                ca.username AS company_admin_username,
                ca.status AS company_admin_status,
                (SELECT count(*) FROM accounts a WHERE a.tenant_id = t.id)::BIGINT AS user_count,
                (SELECT count(*) FROM documents d WHERE d.tenant_id = t.id)::BIGINT AS document_count,
                (SELECT count(*) FROM llm_usage u WHERE u.tenant_id = t.id)::BIGINT AS llm_request_count
            FROM tenants t
            LEFT JOIN accounts ca ON ca.tenant_id = t.id AND ca.role = 'company_admin'
            ORDER BY t.created_at DESC, t.name ASC;
        END;
        $$;
        """
    )

    op.execute(
        """
        CREATE FUNCTION qa_platform_list_tenant_users(p_actor_id TEXT, p_tenant_id TEXT)
        RETURNS TABLE(id TEXT, username TEXT, role TEXT, status TEXT)
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = pg_catalog, public
        AS $$
        DECLARE
            v_ctx TEXT;
            v_active BOOLEAN;
        BEGIN
            v_ctx := NULLIF(current_setting('app.platform_actor_id', true), '');
            SELECT EXISTS(SELECT 1 FROM platform_accounts pa WHERE pa.id = p_actor_id AND pa.status = 'active') INTO v_active;
            IF v_ctx IS NULL OR v_ctx <> p_actor_id OR NOT v_active THEN
                RAISE EXCEPTION 'Platform authorization required' USING ERRCODE = '42501';
            END IF;

            RETURN QUERY
            SELECT a.id, a.username, a.role, a.status
            FROM accounts a
            WHERE a.tenant_id = p_tenant_id
            ORDER BY a.username ASC;
        END;
        $$;
        """
    )

    op.execute(
        """
        CREATE FUNCTION qa_platform_health_stats(p_actor_id TEXT, p_now BIGINT)
        RETURNS TABLE(
            total_tenants BIGINT,
            active_tenants BIGINT,
            suspended_tenants BIGINT,
            total_users BIGINT,
            total_documents BIGINT,
            total_llm_requests BIGINT,
            pending_jobs BIGINT,
            processing_jobs BIGINT,
            completed_jobs BIGINT,
            failed_jobs BIGINT,
            stale_jobs BIGINT
        )
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = pg_catalog, public
        AS $$
        DECLARE
            v_ctx TEXT;
            v_active BOOLEAN;
        BEGIN
            v_ctx := NULLIF(current_setting('app.platform_actor_id', true), '');
            SELECT EXISTS(SELECT 1 FROM platform_accounts pa WHERE pa.id = p_actor_id AND pa.status = 'active') INTO v_active;
            IF v_ctx IS NULL OR v_ctx <> p_actor_id OR NOT v_active THEN
                RAISE EXCEPTION 'Platform authorization required' USING ERRCODE = '42501';
            END IF;

            RETURN QUERY
            SELECT
                (SELECT count(*) FROM tenants)::BIGINT,
                (SELECT count(*) FROM tenants WHERE status = 'active')::BIGINT,
                (SELECT count(*) FROM tenants WHERE status = 'suspended')::BIGINT,
                (SELECT count(*) FROM accounts)::BIGINT,
                (SELECT count(*) FROM documents)::BIGINT,
                (SELECT count(*) FROM llm_usage)::BIGINT,
                (SELECT count(*) FROM jobs WHERE status = 'pending')::BIGINT,
                (SELECT count(*) FROM jobs WHERE status = 'processing')::BIGINT,
                (SELECT count(*) FROM jobs WHERE status = 'completed')::BIGINT,
                (SELECT count(*) FROM jobs WHERE status = 'failed')::BIGINT,
                (SELECT count(*) FROM jobs WHERE status = 'processing' AND lease < p_now)::BIGINT;
        END;
        $$;
        """
    )

    op.execute(
        """
        CREATE FUNCTION qa_platform_list_audit_logs(p_actor_id TEXT, p_limit INTEGER)
        RETURNS TABLE(
            id TEXT,
            actor_id TEXT,
            action TEXT,
            target_tenant_id TEXT,
            target_account_id TEXT,
            metadata TEXT,
            created_at BIGINT
        )
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = pg_catalog, public
        AS $$
        DECLARE
            v_ctx TEXT;
            v_active BOOLEAN;
        BEGIN
            v_ctx := NULLIF(current_setting('app.platform_actor_id', true), '');
            SELECT EXISTS(SELECT 1 FROM platform_accounts pa WHERE pa.id = p_actor_id AND pa.status = 'active') INTO v_active;
            IF v_ctx IS NULL OR v_ctx <> p_actor_id OR NOT v_active THEN
                RAISE EXCEPTION 'Platform authorization required' USING ERRCODE = '42501';
            END IF;

            RETURN QUERY
            SELECT l.id, l.actor_id, l.action, l.target_tenant_id, l.target_account_id, l.metadata, l.created_at
            FROM platform_audit_logs l
            ORDER BY l.created_at DESC, l.id DESC
            LIMIT GREATEST(1, LEAST(p_limit, 200));
        END;
        $$;
        """
    )

    # 10. Strict EXECUTE Permissions
    funcs = (
        "qa_auth_login(TEXT, TEXT)",
        "qa_auth_session(TEXT, BIGINT)",
        "qa_exchange_tenant_key(TEXT, TEXT, BIGINT)",
        "qa_accept_invite(TEXT, TEXT, TEXT, TEXT, TEXT, BIGINT, BIGINT)",
        "qa_claim_job(BIGINT)",
        "qa_auth_recovery_key(TEXT, TEXT, BIGINT)",
        "qa_record_recovery_audit(TEXT, TEXT, TEXT, TEXT, BIGINT)",
        "qa_redeem_account_token(TEXT, TEXT, TEXT, TEXT, BIGINT, BIGINT, TEXT)",
        "qa_platform_auth_login(TEXT)",
        "qa_platform_auth_session(TEXT, BIGINT)",
        "qa_platform_create_tenant(TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, BIGINT, BIGINT, TEXT)",
        "qa_platform_set_tenant_status(TEXT, TEXT, TEXT, BIGINT, TEXT)",
        "qa_platform_replace_company_admin(TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, BIGINT, BIGINT, TEXT, TEXT)",
        "qa_platform_list_tenants(TEXT)",
        "qa_platform_list_tenant_users(TEXT, TEXT)",
        "qa_platform_health_stats(TEXT, BIGINT)",
        "qa_platform_list_audit_logs(TEXT, INTEGER)",
    )
    for sig in funcs:
        op.execute(f"REVOKE ALL ON FUNCTION {sig} FROM PUBLIC")
        op.execute(f"GRANT EXECUTE ON FUNCTION {sig} TO qa_runtime_role")


def downgrade():
    for sig in (
        "qa_platform_list_audit_logs(TEXT, INTEGER)",
        "qa_platform_health_stats(TEXT, BIGINT)",
        "qa_platform_list_tenant_users(TEXT, TEXT)",
        "qa_platform_list_tenants(TEXT)",
        "qa_platform_replace_company_admin(TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, BIGINT, BIGINT, TEXT, TEXT)",
        "qa_platform_set_tenant_status(TEXT, TEXT, TEXT, BIGINT, TEXT)",
        "qa_platform_create_tenant(TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, BIGINT, BIGINT, TEXT)",
        "qa_platform_auth_session(TEXT, BIGINT)",
        "qa_platform_auth_login(TEXT)",
        "qa_redeem_account_token(TEXT, TEXT, TEXT, TEXT, BIGINT, BIGINT, TEXT)",
        "qa_record_recovery_audit(TEXT, TEXT, TEXT, TEXT, BIGINT)",
        "qa_auth_recovery_key(TEXT, TEXT, BIGINT)",
    ):
        op.execute(f"DROP FUNCTION IF EXISTS {sig}")

    # Restore 0007 functions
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
    op.execute("DROP FUNCTION IF EXISTS qa_auth_session(TEXT, BIGINT)")
    op.execute(
        """
        CREATE FUNCTION qa_auth_session(p_digest TEXT, p_now BIGINT)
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
    op.execute("GRANT EXECUTE ON FUNCTION qa_auth_login(TEXT, TEXT) TO qa_runtime_role")
    op.execute("GRANT EXECUTE ON FUNCTION qa_auth_session(TEXT, BIGINT) TO qa_runtime_role")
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

    op.execute("DROP POLICY IF EXISTS platform_audit_isolation ON platform_audit_logs")
    op.execute("ALTER TABLE platform_audit_logs NO FORCE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE platform_audit_logs DISABLE ROW LEVEL SECURITY")
    op.execute("DROP POLICY IF EXISTS platform_session_isolation ON platform_sessions")
    op.execute("ALTER TABLE platform_sessions NO FORCE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE platform_sessions DISABLE ROW LEVEL SECURITY")
    op.execute("DROP POLICY IF EXISTS platform_self_access ON platform_accounts")
    op.execute("ALTER TABLE platform_accounts NO FORCE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE platform_accounts DISABLE ROW LEVEL SECURITY")

    op.execute("DROP POLICY IF EXISTS tenant_self_read ON tenants")
    op.execute("ALTER TABLE tenants NO FORCE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE tenants DISABLE ROW LEVEL SECURITY")
    op.execute("GRANT SELECT, INSERT ON tenants TO qa_runtime_role")

    op.execute("DROP POLICY IF EXISTS tenant_isolation ON account_tokens")
    op.execute("ALTER TABLE account_tokens NO FORCE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE account_tokens DISABLE ROW LEVEL SECURITY")
    op.drop_table("account_tokens")

    op.execute("DROP INDEX IF EXISTS uniq_tenant_company_admin")
    op.execute("ALTER TABLE accounts DROP COLUMN IF EXISTS password_changed_at")
    op.execute("ALTER TABLE accounts DROP COLUMN IF EXISTS must_change_password")
    op.execute("ALTER TABLE accounts DROP CONSTRAINT IF EXISTS accounts_role_check")
    op.execute("ALTER TABLE accounts DROP CONSTRAINT IF EXISTS accounts_status_check")
    op.execute("UPDATE accounts SET role = 'admin' WHERE role = 'company_admin'")
    op.execute("UPDATE accounts SET status = 'disabled' WHERE status = 'pending'")
    op.execute("ALTER TABLE accounts ADD CONSTRAINT accounts_role_check CHECK(role IN ('admin', 'member', 'reader'))")
    op.execute("ALTER TABLE accounts ADD CONSTRAINT accounts_status_check CHECK(status IN ('active', 'disabled'))")

    op.execute("DROP INDEX IF EXISTS tenants_status")
    op.execute("ALTER TABLE tenants DROP COLUMN IF EXISTS created_at")
    op.execute("ALTER TABLE tenants DROP COLUMN IF EXISTS status")

    op.drop_table("platform_audit_logs")
    op.drop_table("platform_sessions")
    op.drop_table("platform_accounts")
