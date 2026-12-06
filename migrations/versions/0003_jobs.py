from pathlib import Path
from alembic import op

revision = "0003_jobs"
down_revision = "0002_accounts"


def upgrade():
    path = Path(__file__).resolve().parents[2] / "app/migrations/004_jobs.sql"
    for statement in path.read_text().split(";"):
        if statement.strip():
            op.execute(statement.replace("payload BLOB","payload BYTEA"))


def downgrade():
    op.drop_table("jobs")
