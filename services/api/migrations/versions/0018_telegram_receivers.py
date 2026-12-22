"""Persist independent Telegram webhook registrations and outage observations."""
from alembic import op

revision = "0018_telegram_receivers"
down_revision = "0017_answer_deadline"


def upgrade():
    op.execute("""
        CREATE TABLE telegram_receivers (
            bot text PRIMARY KEY CHECK (bot IN ('public', 'staff')),
            secret text NOT NULL,
            url text NOT NULL DEFAULT '',
            changed_at timestamptz,
            reason text,
            last_error_at bigint NOT NULL DEFAULT 0,
            first_failure_at bigint
        )
    """)


def downgrade():
    op.execute("DROP TABLE telegram_receivers")
