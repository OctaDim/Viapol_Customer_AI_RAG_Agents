"""Record the API installation and whether its initial settings were committed."""
from alembic import op

revision = "0019_installation_identity"
down_revision = "0018_telegram_receivers"


def upgrade():
    op.execute("""
        CREATE TABLE installation_identity (
            id boolean PRIMARY KEY DEFAULT true CHECK (id),
            installation_id uuid NOT NULL,
            initialized boolean NOT NULL DEFAULT false
        )
    """)


def downgrade():
    raise RuntimeError("Restore a verified database snapshot to roll back installation identity")
