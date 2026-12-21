"""Keep the one-shot private note prompt in its employee's conversation topic."""
from alembic import op

revision = "0027_private_note"
down_revision = "0026_published_departure_context"


def upgrade():
    op.execute("ALTER TABLE topics ADD COLUMN awaiting_note boolean NOT NULL DEFAULT false")


def downgrade():
    raise RuntimeError("Restore a verified database snapshot before running an older API")
