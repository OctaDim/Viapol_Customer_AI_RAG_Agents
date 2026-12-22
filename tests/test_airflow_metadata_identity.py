import importlib
import os
import subprocess
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict
from sqlalchemy import URL, create_engine, text
from sqlalchemy.pool import NullPool

AIRFLOW = Path(__file__).resolve().parents[1] / "services/airflow"


def test_run_sends_adoption_to_the_init_container_only(tmp_path):
    docker = tmp_path / "docker"
    docker.write_text("#!/bin/sh\nprintf '%s\\n' \"$@\"\n")
    docker.chmod(0o700)
    expected = str(uuid4())
    command = subprocess.check_output(
        [AIRFLOW / "run", "adopt-metadata", expected],
        cwd=tmp_path,
        env={**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}"},
        text=True,
    ).splitlines()
    assert command == ["compose", "run", "--build", "--rm", "--no-deps", "-T", "init", "adopt-metadata", expected]


def test_run_reports_only_the_identity_diagnostic_for_failed_init(tmp_path):
    docker = tmp_path / "docker"
    docker.write_text(
        "#!/bin/sh\n"
        "if [ \"$2\" = up ]; then exit 17; fi\n"
        "printf '%s\\n' 'diagnostic from another process' 'Идентификатор метаданных Airflow · mismatch'\n"
    )
    docker.chmod(0o700)
    result = subprocess.run(
        [AIRFLOW / "run"], cwd=tmp_path, env={**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}"},
        capture_output=True, text=True, check=False,
    )
    assert result.returncode == 17
    assert result.stderr == "Идентификатор метаданных Airflow · mismatch\n"


@pytest.fixture
def database():
    dsn = os.getenv("VIAPOL_TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("Provide an isolated VIAPOL_TEST_DATABASE_URL")
    params = conninfo_to_dict(dsn)
    with psycopg.connect(dsn, autocommit=True) as control:
        names = []

        def create(template=None):
            name = f"airflow_{uuid4().hex}"
            identifier = sql.Identifier(name)
            statement = sql.SQL("CREATE DATABASE {}").format(identifier)
            if template:
                statement += sql.SQL(" TEMPLATE {}").format(sql.Identifier(template.database))
            else:
                statement += sql.SQL(" TEMPLATE template0 ENCODING 'UTF8'")
            control.execute(statement)
            names.append(identifier)
            return URL.create(
                "postgresql+psycopg", username=params.get("user"), password=params.get("password"),
                database=name, query={key: params[key] for key in ("host", "port") if key in params},
            )

        try:
            yield create
        finally:
            for name in reversed(names):
                control.execute(sql.SQL("DROP DATABASE {}").format(name))


@pytest.fixture
def identity(monkeypatch):
    monkeypatch.syspath_prepend(AIRFLOW / "metadata-db")
    return importlib.import_module("installation")


def simulate_migration(url):
    with create_engine(url, poolclass=NullPool).begin() as db:
        db.execute(text("CREATE TABLE IF NOT EXISTS alembic_version (version_num text PRIMARY KEY)"))
        db.execute(text("CREATE TABLE IF NOT EXISTS dag (dag_id text PRIMARY KEY)"))
        db.execute(text("CREATE TABLE IF NOT EXISTS task_instance (dag_id text, run_id text)"))
        db.execute(text("CREATE TABLE IF NOT EXISTS dag_run (dag_id text, run_id text, PRIMARY KEY (dag_id, run_id))"))
        db.execute(text("INSERT INTO alembic_version VALUES ('fixture') ON CONFLICT DO NOTHING"))
        db.execute(text("INSERT INTO dag VALUES ('catalog') ON CONFLICT DO NOTHING"))
        db.execute(text("INSERT INTO dag_run VALUES ('catalog', 'previous-run') ON CONFLICT DO NOTHING"))


def test_known_installation_requires_the_same_metadata_before_migration(identity, database, tmp_path):
    original, empty, other = database(), database(), database()
    state = tmp_path / "state"
    state.mkdir()
    other_state = tmp_path / "other"
    other_state.mkdir()
    identity.startup(other, other_state, migrate=lambda: simulate_migration(other))
    other_id = identity.local_id(other_state)

    def interrupted():
        raise RuntimeError("interrupted migration")

    with pytest.raises(RuntimeError, match="interrupted migration"):
        identity.startup(original, state, migrate=interrupted)
    installation_id = identity.local_id(state)
    assert installation_id != other_id

    for target in (empty, other):
        with pytest.raises(identity.IdentityError) as error:
            identity.startup(target.set(password="synthetic-private-dsn"), state, migrate=lambda: pytest.fail("migration"))
        assert target.database in str(error.value)
        assert "synthetic-private-dsn" not in str(error.value)

    assert identity.local_id(other_state) == other_id
    with create_engine(empty, poolclass=NullPool).connect() as db:
        assert db.execute(text("SELECT count(*) FROM pg_tables WHERE schemaname='public'")).scalar_one() == 0

    identity.startup(original, state, migrate=lambda: simulate_migration(original))
    identity.startup(original, state, migrate=lambda: simulate_migration(original))
    assert identity.local_id(state) == installation_id
    with create_engine(original, poolclass=NullPool).connect() as db:
        assert db.execute(text("SELECT run_id FROM dag_run")).scalar_one() == "previous-run"


def test_legacy_and_restored_metadata_require_explicit_verified_adoption(identity, database, tmp_path):
    legacy, empty = database(), database()
    simulate_migration(legacy)
    existing = tmp_path / "existing"
    existing.mkdir()
    (existing / "passwords.json").touch()

    for target in (legacy, empty):
        with pytest.raises(identity.IdentityError):
            identity.startup(target, existing, migrate=lambda: pytest.fail("migration"))
    with pytest.raises(identity.IdentityError):
        identity.adopt_legacy(legacy, existing, "catalog", "wrong-run")
    with create_engine(legacy, poolclass=NullPool).connect() as db:
        assert db.execute(text("SELECT count(*) FROM pg_tables WHERE schemaname='public'")).scalar_one() == 4

    identity.adopt_legacy(legacy, existing, "catalog", "previous-run")
    installation_id = identity.local_id(existing)
    restored = database(template=legacy)
    new_state = tmp_path / "restored"
    new_state.mkdir()
    with pytest.raises(identity.IdentityError):
        identity.startup(restored, new_state, migrate=lambda: pytest.fail("migration"))
    with pytest.raises(identity.IdentityError):
        identity.adopt_restored(restored, new_state, uuid4())
    identity.adopt_restored(restored, new_state, installation_id)
    identity.startup(restored, new_state, migrate=lambda: simulate_migration(restored))
    assert identity.local_id(new_state) == installation_id


def test_interrupted_binding_can_resume_only_against_the_original_database(identity, database, tmp_path, monkeypatch):
    original, unexpected = database(), database()
    write_binding = identity.write_binding

    def interrupt_after_staging(directory, binding):
        write_binding(directory, binding)
        raise RuntimeError("interrupted before the database marker committed")

    with monkeypatch.context() as interrupted:
        interrupted.setattr(identity, "write_binding", interrupt_after_staging)
        with pytest.raises(RuntimeError, match="interrupted before the database marker committed"):
            identity.startup(original, tmp_path, migrate=lambda: pytest.fail("migration"))

    with pytest.raises(identity.IdentityError, match="незавершённая привязка"):
        identity.startup(unexpected, tmp_path, migrate=lambda: pytest.fail("migration"))
    identity.startup(original, tmp_path, migrate=lambda: simulate_migration(original))
    assert identity.local_id(tmp_path)
