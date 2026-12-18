"""Retire invitations and preserve the trace of decisions already made."""

from alembic import op

revision = "0024_direct_staff_handoff"
down_revision = "0023_original_tourist_channel"


def upgrade():
    op.execute("""
        ALTER TABLE outbox ADD COLUMN dispatched_thread bigint;
        DELETE FROM tasks WHERE kind='accept' OR kind LIKE 'colleague:%';
        DROP TABLE invitations;
        UPDATE settings SET value=value #- '{handoff,invitation_reminder_minutes}' #- '{team,rejection_reasons}',
            revision=revision+1
        WHERE (value->'handoff') ? 'invitation_reminder_minutes' OR (value->'team') ? 'rejection_reasons';
        UPDATE cases SET state=state - ARRAY['move_requested','original_booking','booking_answer_recipient'],
            selection_version=selection_version+1
        WHERE state ?| ARRAY['move_requested','original_booking','booking_answer_recipient'];
        UPDATE outbox SET status='revoked' WHERE bot='staff' AND status='ready'
            AND (args::text LIKE '%"callback_data": "/accept %'
                OR args::text LIKE '%"callback_data": "/withdraw %'
                OR args::text LIKE '%"callback_data": "/answer %');
    """)


def downgrade():
    raise RuntimeError("Restore a verified database snapshot before running an older API")
