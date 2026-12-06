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
);
CREATE INDEX invites_tenant ON invites(tenant_id, expires);
