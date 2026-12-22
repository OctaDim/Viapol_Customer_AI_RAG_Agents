"""Durable, fenced input attempts and destination-specific outbound queues."""
from alembic import op

revision = "0002_telegram_attempts"
down_revision = "0001_prototype"


def upgrade():
    op.get_bind().exec_driver_sql("""
        ALTER TABLE cases ADD COLUMN selection_version BIGINT NOT NULL DEFAULT 0;
        ALTER TABLE inbox
            ADD COLUMN stream_key TEXT,
            ADD COLUMN case_id BIGINT REFERENCES cases ON DELETE CASCADE,
            ADD COLUMN work_text TEXT,
            ADD COLUMN turn_parts JSONB,
            ADD COLUMN attempt_id UUID,
            ADD COLUMN attempt_until TIMESTAMPTZ,
            ADD COLUMN next_attempt TIMESTAMPTZ;
        UPDATE inbox SET stream_key = COALESCE(
            event #>> '{callback_query,message,chat,id}',
            event #>> '{message,chat,id}', seq
        ) || CASE WHEN bot='staff' THEN ':' || COALESCE(
            event #>> '{callback_query,message,message_thread_id}',
            event #>> '{message,message_thread_id}', ''
        ) ELSE '' END WHERE bot IN ('public','staff') AND NOT done;
        CREATE INDEX pending_input_stream ON inbox(bot, stream_key, created_at) WHERE NOT done;
        ALTER TABLE outbox
            ADD COLUMN selection_version BIGINT,
            ADD COLUMN send_started BOOLEAN NOT NULL DEFAULT FALSE,
            ADD COLUMN reported_lease UUID,
            ADD COLUMN failure_outcome TEXT,
            ADD COLUMN first_failure TIMESTAMPTZ;
        CREATE INDEX pending_delivery_stream ON outbox(bot, target, case_id, id)
          WHERE status='ready';
        UPDATE settings SET value=jsonb_set(value,'{telegram_ingress}',
          '{"attempt_lease_seconds":90,"attempt_heartbeat_seconds":20}'::jsonb ||
          COALESCE(value->'telegram_ingress','{}'::jsonb));
        UPDATE settings SET value=jsonb_set(value,'{transport}',
          '{"assignment_wait_seconds":10}'::jsonb || COALESCE(value->'transport','{}'::jsonb));
    """)


def downgrade():
    raise RuntimeError("Restore a verified database snapshot before running an older API")
