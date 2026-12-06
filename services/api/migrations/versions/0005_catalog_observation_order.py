"""Prevent an older catalogue request from overwriting a newer observation."""
from alembic import op

revision = "0005_catalog_observation_order"
down_revision = "0004_restart_cycles"


def upgrade():
    op.get_bind().exec_driver_sql("""
        CREATE SEQUENCE catalog_observations;
        ALTER TABLE snapshots ADD COLUMN observation bigint NOT NULL DEFAULT 0;
    """)


def downgrade():
    raise RuntimeError("Restore a verified database snapshot before running an older API")
