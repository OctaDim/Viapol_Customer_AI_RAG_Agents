"""Persist queue receipts, web session roles and effective first views."""
from alembic import op

revision = "0007_web_channels"
down_revision = "0006_admin"


def upgrade():
    op.get_bind().exec_driver_sql("""
        CREATE SEQUENCE web_event_sequence;
        CREATE TABLE web_sessions (
            identity text PRIMARY KEY,
            channel text NOT NULL CHECK (channel IN ('widget', 'pwa'))
        );
        CREATE TABLE web_operations (
            case_id bigint REFERENCES cases ON DELETE CASCADE,
            operation uuid NOT NULL,
            fingerprint text NOT NULL,
            PRIMARY KEY (case_id, operation)
        );
        ALTER TABLE inbox ADD COLUMN phase text;
        CREATE INDEX pending_inputs_per_case ON inbox(case_id, created_at) WHERE NOT done;
        CREATE TABLE web_receipts (
            message bigint REFERENCES messages ON DELETE CASCADE,
            channel text NOT NULL CHECK (channel IN ('widget', 'pwa')),
            shown_at timestamptz NOT NULL,
            offset_minutes smallint NOT NULL,
            office_zone text NOT NULL,
            PRIMARY KEY (message, channel)
        );
        CREATE TABLE web_status_cards (
            message bigint PRIMARY KEY REFERENCES messages ON DELETE CASCADE,
            command bigint UNIQUE NOT NULL REFERENCES outbox ON DELETE CASCADE,
            telegram_message bigint,
            label text NOT NULL
        );
    """)


def downgrade():
    raise RuntimeError("Restore a verified database snapshot before running an older API")
