"""Adopt or initialize the prototype schema without replacing existing rows."""
from pathlib import Path

from alembic import op

revision = "0001_prototype"
down_revision = None


def upgrade():
    schema = Path(__file__).resolve().parents[2] / "viapol" / "schema.sql"
    op.get_bind().exec_driver_sql(schema.read_text())


def downgrade():
    raise RuntimeError("Restore a verified database snapshot to roll back this baseline")
