from pathlib import Path
from alembic import op

revision = "0002_accounts"
down_revision = "0001_documents"


def upgrade():
    path = Path(__file__).resolve().parents[2] / "app/migrations/003_accounts.sql"
    for statement in path.read_text().split(";"):
        if statement.strip():
            op.execute(statement)


def downgrade():
    op.drop_table("sessions")
    op.drop_table("accounts")
