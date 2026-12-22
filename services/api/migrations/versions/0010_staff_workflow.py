"""Per-recipient transfer deadlines and durable staff-side draft state."""
from alembic import op

revision = "0010_staff_workflow"
down_revision = "0009_programs"


def upgrade():
    op.execute("""
        ALTER TABLE invitations ADD COLUMN reminder_due_at timestamptz;
        ALTER TABLE invitations ADD COLUMN reminded_at timestamptz;
        UPDATE invitations
        SET reminder_due_at=created_at + make_interval(mins=>(
          SELECT (value #>> '{handoff,invitation_reminder_minutes}')::integer FROM settings
        ))
        WHERE state='pending';
        CREATE INDEX invitations_due ON invitations(reminder_due_at)
            WHERE state='pending' AND reminded_at IS NULL;
        ALTER TABLE tasks ADD COLUMN question bigint REFERENCES messages ON DELETE CASCADE;
        CREATE TABLE staff_drafts (
            id uuid PRIMARY KEY,
            chat bigint NOT NULL REFERENCES staff ON DELETE CASCADE,
            body text NOT NULL,
            case_id bigint REFERENCES cases ON DELETE CASCADE,
            assignment_version bigint,
            sent_at timestamptz,
            created_at timestamptz NOT NULL DEFAULT now()
        );
        ALTER TABLE booking_events ADD COLUMN details jsonb NOT NULL DEFAULT '{}';
    """)


def downgrade():
    raise RuntimeError("Restore an application backup before switching to an older version")
