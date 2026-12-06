"""Distinguish staff submission, confirmed delivery and admin retention."""
from alembic import op

revision = "0008_delivery_metrics"
down_revision = "0007_web_channels"


def upgrade():
    op.get_bind().exec_driver_sql("""
        ALTER TABLE cases ADD COLUMN admin_delivered_at timestamptz;
        ALTER TABLE outbox ADD COLUMN public_message bigint REFERENCES messages ON DELETE SET NULL;
        ALTER TABLE outbox ADD COLUMN admin_summary boolean NOT NULL DEFAULT false;
        CREATE TABLE monthly_case_totals (
            period date NOT NULL,
            category text NOT NULL,
            outcome text NOT NULL,
            reason text NOT NULL DEFAULT '',
            total bigint NOT NULL,
            PRIMARY KEY (period, category, outcome, reason)
        );
    """)


def downgrade():
    raise RuntimeError("Restore a verified database snapshot before running an older API")
