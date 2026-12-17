"""Retire configuration for the separate manual selection mode."""

from alembic import op

revision = "0021_remove_manual_settings"
down_revision = "0020_combined_itineraries"


def upgrade():
    op.execute("""
        UPDATE settings
        SET value = value #- '{conversation,allow_mode_switch}' #- '{conversation,manual_group_sizes}',
            revision = revision + 1
        WHERE (value -> 'conversation') ?| ARRAY['allow_mode_switch', 'manual_group_sizes']
    """)


def downgrade():
    # Previous releases add their missing default settings at startup.
    pass
