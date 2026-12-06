"""Create persistent tenant-scoped LLM usage accounting table."""
from pathlib import Path

from alembic import op

revision = "0004_usage"
down_revision = "0003_jobs"


def upgrade():
    path = Path(__file__).resolve().parents[2] / "app/migrations/005_usage.sql"
    sql = path.read_text().replace("REAL", "DOUBLE PRECISION")
    for statement in sql.split(";"):
        if statement.strip():
            op.execute(statement)


def downgrade():
    op.drop_table("llm_usage")
