"""Track manual processing cycles and the notices delivered to each administrator."""
from alembic import op

revision = "0004_restart_cycles"
down_revision = "0003_staff_checkins"


def upgrade():
    op.get_bind().exec_driver_sql("""
        ALTER TABLE accounts ADD COLUMN telegram_chat bigint UNIQUE;
        ALTER TABLE failures ADD COLUMN actor text, ADD COLUMN completed timestamptz;
        CREATE TABLE failure_notices (
            command bigint PRIMARY KEY REFERENCES outbox ON DELETE CASCADE,
            failure bigint NOT NULL REFERENCES failures ON DELETE CASCADE,
            recipient bigint NOT NULL, message_id bigint,
            UNIQUE(failure,recipient)
        );
    """)


def downgrade():
    raise RuntimeError("Restore a verified snapshot to roll back these changes")
