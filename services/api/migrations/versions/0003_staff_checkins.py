"""Bind Telegram staff check-ins to a recipient and a business date."""
from alembic import op

revision = "0003_staff_checkins"
down_revision = "0002_telegram_attempts"


def upgrade():
    op.get_bind().exec_driver_sql("""
        ALTER TABLE staff ADD COLUMN check_date DATE, ADD COLUMN check_nonce UUID;
        ALTER TABLE cases ADD COLUMN assigned_at TIMESTAMPTZ;
        UPDATE cases AS c SET assigned_at = COALESCE(
          (SELECT max(m.created_at) FROM messages m WHERE m.case_id=c.id AND m.author='staff'),
          c.last_tourist, now()) WHERE c.owner IS NOT NULL;
        CREATE FUNCTION viapol_assignment_timestamp() RETURNS trigger AS $$
        BEGIN
          IF NEW.owner IS DISTINCT FROM OLD.owner THEN
            NEW.assigned_at = CASE WHEN NEW.owner IS NULL THEN NULL ELSE now() END;
          END IF;
          RETURN NEW;
        END;
        $$ LANGUAGE plpgsql;
        CREATE TRIGGER cases_assignment_timestamp BEFORE UPDATE OF owner ON cases
          FOR EACH ROW EXECUTE FUNCTION viapol_assignment_timestamp();
        ALTER TABLE inbox ADD COLUMN delay_notified BOOLEAN NOT NULL DEFAULT FALSE;
    """)


def downgrade():
    raise RuntimeError("Restore a verified snapshot to roll back these changes")
