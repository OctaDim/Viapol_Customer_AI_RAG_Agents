"""Track delivery incidents independently of the response deadline."""
from alembic import op

revision = "0011_delivery_attention"
down_revision = "0010_staff_workflow"


def upgrade():
    op.get_bind().exec_driver_sql(
        "ALTER TABLE transfers ADD COLUMN delivery_alerted_at timestamptz"
    )


def downgrade():
    raise RuntimeError("Restore a verified database snapshot before running an older API")
