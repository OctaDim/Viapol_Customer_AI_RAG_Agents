"""Retire exchange rates and shared selections while retaining historical ACLs."""

from alembic import op

revision = "0022_retire_catalog_options"
down_revision = "0021_remove_manual_settings"


def upgrade():
    op.execute("""
        UPDATE settings
        SET value = value - 'exchange_rates' #- '{timeouts,exchange_rates_seconds}'
            #- '{itinerary,allow_same_day}' #- '{itinerary,minimum_connection_minutes}'
            #- '{itinerary,allow_change_of_location}', revision = revision + 1
        WHERE value ? 'exchange_rates' OR (value -> 'timeouts') ? 'exchange_rates_seconds'
           OR (value -> 'itinerary') ?| ARRAY['allow_same_day', 'minimum_connection_minutes', 'allow_change_of_location']
    """)
    op.execute("""
        UPDATE cases
        SET state = (CASE WHEN state ? 'options_scope'
                 THEN state - ARRAY['options', 'previous_options', 'actions', 'program_question']
                 ELSE state END) - ARRAY['combine', 'selected_departures', 'departure_conflict', 'move_from', 'options_scope']
            || CASE WHEN state ? 'selected_departures' THEN
                 jsonb_build_object('archived_selections', state -> 'selected_departures') ELSE '{}'::jsonb END,
            selection_version = selection_version + 1
        WHERE state ?| ARRAY['combine', 'selected_departures', 'departure_conflict', 'move_from', 'options_scope']
    """)


def downgrade():
    # Historical associations remain available for authorization of old replies.
    pass
