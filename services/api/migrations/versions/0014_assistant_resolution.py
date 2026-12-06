"""Retain the original question and clocks when a verified answer is corrected."""
from alembic import op

revision = '0014_assistant_resolution'
down_revision = '0013_knowledge_incident_card'


def upgrade():
    op.execute("""
        CREATE TABLE assistant_resolutions (
            transfer uuid PRIMARY KEY REFERENCES transfers(id) ON DELETE CASCADE,
            query uuid NOT NULL UNIQUE REFERENCES kb_queries(id) ON DELETE CASCADE,
            topic text NOT NULL,
            route text NOT NULL,
            departure text NOT NULL,
            corrected_at timestamptz
        )
    """)


def downgrade():
    op.execute("DROP TABLE assistant_resolutions")
