from contextlib import contextmanager
from pathlib import Path

import psycopg
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from psycopg.rows import dict_row
from sqlalchemy import create_engine
from sqlalchemy.pool import NullPool


DIRECTORY = Path(__file__).resolve().parents[1] / "migrations"


def head():
    return ScriptDirectory(str(DIRECTORY)).get_current_head()


def revisions(db):
    if db.execute("SELECT to_regclass('alembic_version') AS version").fetchone()["version"] is None:
        return []
    return [row["version_num"] for row in db.execute("SELECT version_num FROM alembic_version")]


@contextmanager
def startup_connection(dsn):
    engine = create_engine(
        "postgresql+psycopg://", poolclass=NullPool,
        creator=lambda: psycopg.connect(dsn),
    )
    try:
        with engine.connect() as connection:
            # NullPool closes the session and releases this lock after both startup transactions.
            connection.exec_driver_sql("SELECT pg_advisory_lock(58291343)")
            connection.commit()
            with connection.connection.driver_connection.cursor(row_factory=dict_row) as db:
                yield connection, db
    finally:
        engine.dispose()


def upgrade(connection):
    options = Config()
    options.set_main_option("script_location", str(DIRECTORY))
    connection.exec_driver_sql("SELECT pg_advisory_xact_lock(58291340)")
    options.attributes["connection"] = connection
    command.upgrade(options, "head")
