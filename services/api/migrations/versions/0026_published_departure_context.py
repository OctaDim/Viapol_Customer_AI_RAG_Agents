"""Bind a Telegram reply to the departure that was actually shown."""

from alembic import op

revision = "0026_published_departure_context"
down_revision = "0025_work_schedule_and_retention"


def upgrade():
    op.execute("""
        ALTER TABLE outbox ADD COLUMN telegram_message_id bigint;
        ALTER TABLE messages ADD COLUMN editor_facts jsonb;
        CREATE INDEX outbox_published_departure ON outbox(target,telegram_message_id)
            WHERE bot='public' AND telegram_message_id IS NOT NULL AND args ? 'published_card';
        CREATE INDEX kb_published_answer ON kb_queries(answer_message) WHERE selected IS NOT NULL;
    """)


def downgrade():
    raise RuntimeError("Restore a verified database snapshot before running an older API")
