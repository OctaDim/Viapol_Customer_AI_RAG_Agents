"""Store revocable administrative sessions and bound login attempts."""
from alembic import op

revision = "0016_admin_sessions"
down_revision = "0015_knowledge_drafts"


def upgrade():
    op.execute("""
        CREATE TABLE admin_sessions (
            token_hash text PRIMARY KEY,
            account_id bigint NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
            expires_at timestamptz NOT NULL
        );
        CREATE INDEX admin_sessions_account_idx ON admin_sessions(account_id);
        CREATE INDEX admin_sessions_expiry_idx ON admin_sessions(expires_at);
        CREATE TABLE admin_login_attempts (
            identity text PRIMARY KEY,
            attempts integer NOT NULL CHECK (attempts > 0),
            expires_at timestamptz NOT NULL
        );
        CREATE INDEX admin_login_attempts_expiry_idx ON admin_login_attempts(expires_at);
    """)


def downgrade():
    op.execute("DROP TABLE admin_login_attempts, admin_sessions")
