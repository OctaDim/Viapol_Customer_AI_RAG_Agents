"""Bind an editable staff correction to its checked departure and source."""
from alembic import op

revision = '0015_knowledge_drafts'
down_revision = '0014_assistant_resolution'


def upgrade():
    op.execute("""
        CREATE TABLE kb_draft_sources (
            message bigint PRIMARY KEY REFERENCES messages(id) ON DELETE CASCADE,
            query uuid NOT NULL REFERENCES kb_queries(id) ON DELETE CASCADE
        )
    """)


def downgrade():
    op.execute("DROP TABLE kb_draft_sources")
