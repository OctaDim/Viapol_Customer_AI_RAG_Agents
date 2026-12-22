"""Keep response deadlines and retire response-delay reporting."""

from alembic import op

revision = "0025_work_schedule_and_retention"
down_revision = "0024_direct_staff_handoff"


def upgrade():
    op.execute("""
        ALTER TABLE transfers ADD COLUMN basis_at timestamptz,
            ADD COLUMN deadline_basis text,
            ADD COLUMN wait_minutes integer CHECK (wait_minutes >= 0);
        CREATE TABLE airflow_job_status (
            dag text PRIMARY KEY,
            paused boolean NOT NULL,
            state text,
            run_id text,
            checked_at timestamptz NOT NULL
        );
        UPDATE outbox SET status='revoked'
        WHERE bot='staff' AND admin_summary AND status='ready' AND NOT send_started
            AND args->>'text' LIKE 'Ожидает ответа · %';
        UPDATE inbox SET event='{}'::jsonb WHERE bot='staff' AND done;
        UPDATE inbox i SET case_id=t.case_id FROM topics t
        WHERE i.bot='staff' AND NOT i.done AND i.case_id IS NULL AND t.thread IS NOT NULL
            AND i.stream_key=t.staff_id::text || ':' || t.thread::text;
        UPDATE outbox o SET case_id=d.case_id FROM staff_drafts d
        WHERE o.bot='staff' AND o.case_id IS NULL AND d.case_id IS NOT NULL
            AND o.args #>> '{reply_markup,inline_keyboard,0,0,callback_data}' = '/send-draft ' || d.id::text;

        ALTER TABLE transfers DROP COLUMN alert_at, DROP COLUMN alerted;
        ALTER TABLE cases DROP COLUMN escalated, DROP COLUMN escalated_at,
            DROP COLUMN escalation_reason, DROP COLUMN escalation_comment;
        ALTER TABLE tasks DROP COLUMN urgent;
        DROP TABLE monthly_case_totals;

        UPDATE settings SET value=value #- '{handoff,admin_alert_minutes}' #- '{handoff,alert_before_closing}'
                                        #- '{team,escalation_reasons}', revision=revision+1
        WHERE (value->'handoff') ?| ARRAY['admin_alert_minutes','alert_before_closing']
            OR (value->'team') ? 'escalation_reasons';
    """)


def downgrade():
    raise RuntimeError("Restore a verified database snapshot before running an older API")
