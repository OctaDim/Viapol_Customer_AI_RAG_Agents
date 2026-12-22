"""Record primary AI replies and persist the corresponding inactivity deadlines."""
from alembic import op

revision = "0017_answer_deadline"
down_revision = "0016_admin_sessions"


def upgrade():
    op.execute("""
        ALTER TABLE messages ADD COLUMN primary_answer boolean NOT NULL DEFAULT false;
        ALTER TABLE cases ADD COLUMN inactivity_due_at timestamptz;

        -- Existing AI history did not identify the reply type. Preserve the
        -- deadline calculated by the previous release for outstanding cases.
        WITH outstanding AS (
            SELECT DISTINCT ON (m.case_id) m.id
            FROM messages m JOIN cases c ON c.id=m.case_id
            WHERE m.author='ai' AND c.mode='ai' AND c.state ? 'phone'
                AND m.created_at>=c.last_tourist
            ORDER BY m.case_id, m.created_at DESC, m.id DESC
        )
        UPDATE messages SET primary_answer=true WHERE id IN (SELECT id FROM outstanding);

        UPDATE cases c SET inactivity_due_at=m.created_at +
            COALESCE((s.value #>> '{handoff,tourist_inactivity_minutes}')::integer, 60) * interval '1 minute'
        FROM messages m, settings s WHERE s.id AND m.case_id=c.id AND m.primary_answer;

        CREATE INDEX messages_primary_answer_idx ON messages(case_id, created_at DESC) WHERE primary_answer;
        CREATE INDEX cases_inactivity_due_idx ON cases(inactivity_due_at)
            WHERE mode='ai' AND inactivity_due_at IS NOT NULL;
    """)


def downgrade():
    op.execute("""
        DROP INDEX cases_inactivity_due_idx, messages_primary_answer_idx;
        ALTER TABLE cases DROP COLUMN inactivity_due_at;
        ALTER TABLE messages DROP COLUMN primary_answer;
    """)
