"""Keep published itinerary content on its own refresh schedule."""
from alembic import op

revision = "0009_programs"
down_revision = "0008_delivery_metrics"


def upgrade():
    op.get_bind().exec_driver_sql("""
        CREATE TABLE program_snapshots (
            url text PRIMARY KEY,
            checked timestamptz NOT NULL,
            data jsonb NOT NULL
        );
    """)


def downgrade():
    raise RuntimeError("Restore a verified database snapshot before running an older API")
