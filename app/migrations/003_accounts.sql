CREATE TABLE accounts (
 id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL REFERENCES tenants(id),
 username TEXT NOT NULL, password_hash TEXT NOT NULL,
 role TEXT NOT NULL CHECK(role IN ('admin','member','reader')),
 UNIQUE (tenant_id,username), UNIQUE (tenant_id,id)
);
CREATE TABLE sessions (
 digest TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, account_id TEXT NOT NULL, expires BIGINT NOT NULL,
 FOREIGN KEY (tenant_id,account_id) REFERENCES accounts(tenant_id,id) ON DELETE CASCADE
);
CREATE INDEX session_expiry ON sessions(expires);
