ALTER TABLE accounts ADD COLUMN status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active','disabled'));

CREATE TABLE tenant_key_sessions (
    digest TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    expires BIGINT NOT NULL
);
CREATE INDEX tenant_key_session_expiry ON tenant_key_sessions(expires);
