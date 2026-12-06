CREATE TABLE ingestion (
    tenant_id TEXT NOT NULL,
    document_id TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    filename TEXT NOT NULL,
    media_type TEXT NOT NULL,
    byte_count INTEGER NOT NULL,
    page_count INTEGER NOT NULL,
    metadata TEXT NOT NULL,
    model TEXT NOT NULL,
    PRIMARY KEY (tenant_id, document_id),
    UNIQUE (tenant_id, fingerprint),
    FOREIGN KEY (tenant_id, document_id) REFERENCES documents(tenant_id, id) ON DELETE CASCADE
);

CREATE TABLE passages (
    tenant_id TEXT NOT NULL,
    id TEXT NOT NULL,
    document_id TEXT NOT NULL,
    position INTEGER NOT NULL,
    page INTEGER NOT NULL,
    start_offset INTEGER NOT NULL,
    end_offset INTEGER NOT NULL,
    content TEXT NOT NULL,
    token_count INTEGER NOT NULL,
    vector BLOB NOT NULL,
    PRIMARY KEY (tenant_id, id),
    UNIQUE (tenant_id, document_id, position),
    FOREIGN KEY (tenant_id, document_id) REFERENCES ingestion(tenant_id, document_id) ON DELETE CASCADE
);

CREATE TABLE postings (
    tenant_id TEXT NOT NULL,
    term TEXT NOT NULL,
    passage_id TEXT NOT NULL,
    frequency INTEGER NOT NULL CHECK(frequency > 0),
    PRIMARY KEY (tenant_id, term, passage_id),
    FOREIGN KEY (tenant_id, passage_id) REFERENCES passages(tenant_id, id) ON DELETE CASCADE
);
CREATE INDEX postings_passage ON postings(tenant_id, passage_id);
