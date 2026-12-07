"""Enable pgvector extension, convert passages.vector to vector(768), and create HNSW cosine index."""
from __future__ import annotations

import math
import struct

from alembic import op
from sqlalchemy import text

revision = "0011_pgvector_hnsw"
down_revision = "0010_corpus_version"

VECTOR_DIMENSION = 768


def _format_vec(values: tuple[float, ...]) -> str:
    norm = math.hypot(*values)
    if not math.isfinite(norm) or norm == 0.0:
        raise RuntimeError("Cannot migrate zero-norm or non-finite vector into pgvector")
    return "[" + ",".join(repr(float(v) / norm) for v in values) + "]"


def upgrade():
    op.execute("CREATE EXTENSION IF NOT EXISTS vector")

    conn = op.get_bind()
    row_count = conn.execute(text("SELECT count(*) FROM passages")).scalar_one()
    if row_count == 0:
        op.execute(f"ALTER TABLE passages ALTER COLUMN vector TYPE vector({VECTOR_DIMENSION}) USING NULL::vector({VECTOR_DIMENSION})")
    else:
        rows = conn.execute(text("SELECT tenant_id, id, vector FROM passages")).fetchall()
        expected_bytes = VECTOR_DIMENSION * 4
        for tenant_id, pid, raw_blob in rows:
            blob = bytes(raw_blob)
            if len(blob) != expected_bytes:
                raise RuntimeError(
                    f"Cannot upgrade passage ({tenant_id}, {pid}) with {len(blob)} vector bytes; "
                    f"expected {expected_bytes} bytes ({VECTOR_DIMENSION}-d float32). Re-embed legacy vectors first."
                )
        op.execute(f"ALTER TABLE passages ADD COLUMN vector_pg vector({VECTOR_DIMENSION})")
        for tenant_id, pid, raw_blob in rows:
            vec_vals = struct.unpack(f"<{VECTOR_DIMENSION}f", bytes(raw_blob))
            conn.execute(
                text(
                    "UPDATE passages SET vector_pg = CAST(:vec AS vector) "
                    "WHERE tenant_id = :tid AND id = :pid"
                ),
                {"vec": _format_vec(vec_vals), "tid": tenant_id, "pid": pid},
            )
        op.execute("ALTER TABLE passages DROP COLUMN vector")
        op.execute("ALTER TABLE passages RENAME COLUMN vector_pg TO vector")
        op.execute("ALTER TABLE passages ALTER COLUMN vector SET NOT NULL")

    op.execute(
        """
        CREATE INDEX IF NOT EXISTS passages_vector_hnsw_cosine_idx
        ON passages
        USING hnsw (vector vector_cosine_ops)
        WITH (m = 16, ef_construction = 64)
        """
    )


def downgrade():
    op.execute("DROP INDEX IF EXISTS passages_vector_hnsw_cosine_idx")
    conn = op.get_bind()
    row_count = conn.execute(text("SELECT count(*) FROM passages")).scalar_one()
    if row_count == 0:
        op.execute("ALTER TABLE passages ALTER COLUMN vector TYPE BYTEA USING NULL::BYTEA")
    else:
        rows = conn.execute(text("SELECT tenant_id, id, vector::text AS vec_text FROM passages")).fetchall()
        op.execute("ALTER TABLE passages ADD COLUMN vector_bytes BYTEA")
        for tenant_id, pid, vec_text in rows:
            inner = (vec_text or "").strip().strip("[]")
            vals = [float(x) for x in inner.split(",")] if inner else []
            packed = struct.pack(f"<{len(vals)}f", *vals)
            conn.execute(
                text("UPDATE passages SET vector_bytes = :blob WHERE tenant_id = :tid AND id = :pid"),
                {"blob": packed, "tid": tenant_id, "pid": pid},
            )
        op.execute("ALTER TABLE passages DROP COLUMN vector")
        op.execute("ALTER TABLE passages RENAME COLUMN vector_bytes TO vector")
        op.execute("ALTER TABLE passages ALTER COLUMN vector SET NOT NULL")
    op.execute("DROP EXTENSION IF EXISTS vector")
