"""Bind the staff topic card to the acknowledged Telegram message."""
from alembic import op

revision = "0012_staff_topic_card"
down_revision = "0011_delivery_attention"


def upgrade():
    op.execute("""
        ALTER TABLE topics ADD COLUMN card_message bigint;
        ALTER TABLE topics ADD COLUMN card_outbox bigint;
        ALTER TABLE topics ADD COLUMN card_payload jsonb;
    """)


def downgrade():
    raise RuntimeError("Restore a verified database snapshot before running an older API")
