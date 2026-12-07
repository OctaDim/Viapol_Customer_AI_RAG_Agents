"""Persist an explicitly shared itinerary and the visibility of its replies."""

from alembic import op

revision = "0020_combined_itineraries"
down_revision = "0019_installation_identity"


def upgrade():
    op.execute("""
        CREATE TABLE combined_itineraries (
            id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            version bigint NOT NULL DEFAULT 1 CHECK (version > 0),
            selected_departures jsonb NOT NULL DEFAULT '[]'::jsonb
                CHECK (jsonb_typeof(selected_departures) = 'array'),
            departure_conflict jsonb CHECK (jsonb_typeof(departure_conflict) = 'object')
        )
    """)
    op.execute("""
        CREATE TABLE combined_itinerary_members (
            case_id bigint PRIMARY KEY REFERENCES cases(id) ON DELETE CASCADE,
            itinerary_id bigint NOT NULL REFERENCES combined_itineraries(id) ON DELETE CASCADE
        )
    """)
    op.execute("CREATE INDEX combined_itinerary_members_itinerary ON combined_itinerary_members(itinerary_id)")
    op.execute("""
        CREATE TABLE combined_reply_scope (
            message_id bigint PRIMARY KEY REFERENCES messages(id) ON DELETE CASCADE,
            itinerary_id bigint REFERENCES combined_itineraries(id) ON DELETE SET NULL
        )
    """)
    op.execute("CREATE INDEX combined_reply_scope_itinerary ON combined_reply_scope(itinerary_id)")
    op.execute("""
        CREATE FUNCTION expire_combined_itinerary() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            DELETE FROM combined_itineraries WHERE id = OLD.itinerary_id;
            RETURN NULL;
        END
        $$
    """)
    op.execute("""
        CREATE TRIGGER expire_combined_itinerary AFTER DELETE ON combined_itinerary_members
        FOR EACH ROW EXECUTE FUNCTION expire_combined_itinerary()
    """)


def downgrade():
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM combined_reply_scope) OR EXISTS (SELECT 1 FROM combined_itineraries) THEN
                RAISE EXCEPTION 'Combined itineraries and scoped replies cannot be preserved on downgrade';
            END IF;
        END $$
    """)
    op.execute("DROP TABLE combined_reply_scope")
    op.execute("DROP TABLE combined_itinerary_members")
    op.execute("DROP FUNCTION expire_combined_itinerary()")
    op.execute("DROP TABLE combined_itineraries")
