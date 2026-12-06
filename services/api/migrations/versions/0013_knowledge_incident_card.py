"""One staff Telegram summary per knowledge-base incident and administrator."""
from alembic import op

revision = "0013_knowledge_incident_card"
down_revision = "0012_staff_topic_card"


def upgrade():
    op.execute("""
        CREATE TABLE kb_incident_cards (
            incident bigint REFERENCES kb_incidents(id) ON DELETE CASCADE,
            chat bigint NOT NULL,
            command bigint UNIQUE REFERENCES outbox(id) ON DELETE SET NULL,
            telegram_message integer,
            displayed text NOT NULL,
            PRIMARY KEY (incident, chat)
        )
    """)


def downgrade():
    op.execute("DROP TABLE kb_incident_cards")
