import os
from pathlib import Path

from alembic import command
from alembic.config import Config
import psycopg
from sqlalchemy import create_engine
from sqlalchemy.pool import NullPool


def upgrade():
    root = Path(__file__).resolve().parents[1]
    options = Config()
    options.set_main_option("script_location", str(root / "migrations"))
    engine = create_engine(
        "postgresql+psycopg://", poolclass=NullPool,
        creator=lambda: psycopg.connect(os.environ["VIAPOL_DATABASE_URL"]),
    )
    try:
        with engine.begin() as connection:
            connection.exec_driver_sql("SELECT pg_advisory_xact_lock(58291340)")
            options.attributes["connection"] = connection
            command.upgrade(options, "head")
    finally:
        engine.dispose()
