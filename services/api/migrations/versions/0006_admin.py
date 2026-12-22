"""Administrative permissions, version history and delivery review metadata."""
from alembic import op

revision = "0006_admin"
down_revision = "0005_catalog_observation_order"


def upgrade():
    op.execute("""
        ALTER TABLE accounts ADD COLUMN display_name text NOT NULL DEFAULT '';
        ALTER TABLE setting_versions ADD COLUMN changes jsonb NOT NULL DEFAULT '[]';
        ALTER TABLE setting_versions ADD COLUMN restored_from bigint REFERENCES setting_versions(revision);
        ALTER TABLE cases ADD COLUMN escalation_reason text;
        ALTER TABLE cases ADD COLUMN escalation_comment text;
        ALTER TABLE cases ADD COLUMN escalated_at timestamptz;

        CREATE TABLE setting_previews (
            account_id bigint PRIMARY KEY REFERENCES accounts(id),
            token_hash text NOT NULL,
            revision bigint NOT NULL,
            requested_change text NOT NULL
        );

        CREATE TABLE manual_dag_requests (
            dag text NOT NULL,
            operation text NOT NULL,
            run_id text NOT NULL,
            PRIMARY KEY (dag,operation)
        );

        INSERT INTO setting_versions(revision,snapshot,actor)
            SELECT revision,value,'system' FROM settings
            ON CONFLICT DO NOTHING;

        CREATE FUNCTION record_setting_version() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            INSERT INTO setting_versions(revision,snapshot,actor)
                VALUES (NEW.revision,NEW.value,'system')
                ON CONFLICT DO NOTHING;
            RETURN NEW;
        END;
        $$;

        CREATE TRIGGER record_setting_version_on_write
            AFTER INSERT OR UPDATE OF revision ON settings
            FOR EACH ROW EXECUTE FUNCTION record_setting_version();
    """)


def downgrade():
    raise RuntimeError("Restore a verified database snapshot before running an older API")
