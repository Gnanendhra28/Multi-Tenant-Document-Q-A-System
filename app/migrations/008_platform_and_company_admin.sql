CREATE TABLE platform_accounts (
    id TEXT PRIMARY KEY NOT NULL,
    username TEXT UNIQUE NOT NULL CHECK(length(trim(username)) > 0),
    password_hash TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active', 'disabled')),
    singleton_guard INTEGER NOT NULL DEFAULT 1 CHECK(singleton_guard = 1),
    created_at BIGINT NOT NULL,
    UNIQUE (singleton_guard)
);

CREATE TABLE platform_sessions (
    digest TEXT PRIMARY KEY NOT NULL,
    account_id TEXT NOT NULL REFERENCES platform_accounts(id) ON DELETE CASCADE,
    expires BIGINT NOT NULL
);
CREATE INDEX platform_session_expiry ON platform_sessions(expires);

CREATE TABLE platform_audit_logs (
    id TEXT PRIMARY KEY NOT NULL,
    actor_id TEXT REFERENCES platform_accounts(id),
    action TEXT NOT NULL,
    target_tenant_id TEXT,
    target_account_id TEXT,
    metadata TEXT NOT NULL DEFAULT '{}',
    created_at BIGINT NOT NULL
);
CREATE INDEX platform_audit_created ON platform_audit_logs(created_at DESC, id);

ALTER TABLE tenants ADD COLUMN status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active', 'suspended'));
ALTER TABLE tenants ADD COLUMN created_at BIGINT NOT NULL DEFAULT 0;
CREATE INDEX tenants_status ON tenants(status);

CREATE TABLE accounts_v8 (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL REFERENCES tenants(id),
    username TEXT NOT NULL,
    password_hash TEXT NOT NULL,
    role TEXT NOT NULL CHECK(role IN ('company_admin', 'member', 'reader')),
    status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active', 'pending', 'disabled')),
    must_change_password INTEGER NOT NULL DEFAULT 0 CHECK(must_change_password IN (0, 1)),
    password_changed_at BIGINT,
    UNIQUE (tenant_id, username),
    UNIQUE (tenant_id, id)
);

INSERT INTO accounts_v8(id, tenant_id, username, password_hash, role, status, must_change_password, password_changed_at)
SELECT
    id,
    tenant_id,
    username,
    password_hash,
    CASE WHEN role = 'admin' THEN 'company_admin' ELSE role END,
    status,
    0,
    NULL
FROM accounts;

DROP TABLE accounts;
ALTER TABLE accounts_v8 RENAME TO accounts;

CREATE UNIQUE INDEX uniq_tenant_company_admin
ON accounts(tenant_id)
WHERE role = 'company_admin';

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
);
CREATE INDEX account_tokens_lookup ON account_tokens(tenant_id, account_id, purpose, expires);
