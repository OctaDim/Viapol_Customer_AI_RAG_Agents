"""The ordinary API startup must belong to the configured installation."""
import os
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from time import monotonic, sleep
from uuid import uuid4

import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg import sql
from psycopg.conninfo import make_conninfo
from psycopg.types.json import Jsonb

from services.api.viapol import cli, jobs, migrate, store
from services.api.viapol import installation as installation_identity
from services.api.viapol.app import app


@pytest.fixture
def installation(monkeypatch, tmp_path):
    dsn = os.getenv("VIAPOL_TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("Provide an isolated VIAPOL_TEST_DATABASE_URL")
    databases = []
    monkeypatch.setenv("VIAPOL_INSTALLATION_FILE", str(tmp_path / "installation.json"))
    monkeypatch.setattr("builtins.input", lambda _: "owner")
    monkeypatch.setattr(cli.getpass, "getpass", lambda _: "test-owner-password")
    monkeypatch.setattr(jobs, "backup_application", lambda *args, **kwargs: {"archive_id": "verified-fixture"})
    with psycopg.connect(dsn, autocommit=True) as host:
        def create():
            database = "installation_" + uuid4().hex
            name = sql.Identifier(database)
            host.execute(sql.SQL("CREATE DATABASE {}").format(name))
            databases.append(name)
            return make_conninfo(dsn, dbname=database)

        try:
            yield create
        finally:
            for name in databases:
                host.execute(sql.SQL("DROP DATABASE {}").format(name))


def save_data():
    with store.connect() as db:
        config = store.config(db)
        config["handoff"]["quoted_wait_minutes"] = 71
        db.execute("UPDATE settings SET value=%s,revision=7", (Jsonb(config),))
        case = db.execute("INSERT INTO cases(lang) VALUES('ru') RETURNING id").fetchone()["id"]
        db.execute("""
            INSERT INTO bookings(case_id,status,number,departure) VALUES(%s,'booked','fixture-booking','{}')
        """, (case,))


def assert_data():
    with store.connect() as db:
        assert store.config(db)["handoff"]["quoted_wait_minutes"] == 71
        assert db.execute("SELECT revision FROM settings").fetchone()["revision"] == 7
        assert db.execute("SELECT number FROM bookings").fetchone()["number"] == "fixture-booking"


def test_repeat_start_refuses_empty_and_foreign_databases(installation, monkeypatch, tmp_path):
    original = installation()
    empty = installation()
    foreign = installation()
    monkeypatch.setenv("VIAPOL_DATABASE_URL", original)
    cli.main(["init"])
    save_data()

    with monkeypatch.context() as other:
        other.setenv("VIAPOL_DATABASE_URL", foreign)
        other.setenv("VIAPOL_INSTALLATION_FILE", str(tmp_path / "foreign.json"))
        cli.main(["init"])
        with store.connect() as db:
            original_foreign_settings = db.execute("SELECT * FROM settings").fetchall()

    for target in (empty, foreign):
        monkeypatch.setenv("VIAPOL_DATABASE_URL", make_conninfo(target, password="synthetic-private-dsn"))
        with pytest.raises(RuntimeError, match="Идентификатор установки") as error, TestClient(app):
            pytest.fail("A different database started serving the known installation")
        dbname = psycopg.conninfo.conninfo_to_dict(target)["dbname"]
        assert dbname in str(error.value)
        assert "synthetic-private-dsn" not in str(error.value)
        with store.connect() as db:
            if target == empty:
                assert db.execute("SELECT to_regclass('alembic_version') AS version").fetchone()["version"] is None
                assert db.execute("SELECT to_regclass('settings') AS settings").fetchone()["settings"] is None
            else:
                assert db.execute("SELECT * FROM settings").fetchall() == original_foreign_settings

    monkeypatch.setenv("VIAPOL_DATABASE_URL", original)
    with TestClient(app) as client:
        assert client.get("/health").status_code == 200
    assert_data()


def test_interrupted_import_restarts_only_on_the_paired_database(installation, monkeypatch):
    original = installation()
    unexpected = installation()
    monkeypatch.setenv("VIAPOL_DATABASE_URL", original)

    def interrupted(**kwargs):
        raise RuntimeError("Fixture interruption before TOML import")

    with monkeypatch.context() as broken:
        broken.setattr(store, "local_defaults", interrupted)
        with pytest.raises(RuntimeError, match="Fixture interruption"):
            cli.main(["init"])

    monkeypatch.setenv("VIAPOL_DATABASE_URL", unexpected)
    with pytest.raises(RuntimeError, match="Идентификатор установки"), TestClient(app):
        pytest.fail("Startup accepted a different empty database after an interrupted import")
    monkeypatch.setenv("VIAPOL_DATABASE_URL", original)
    cli.main(["init"])
    with store.connect() as db:
        assert store.config(db)["handoff"]["quoted_wait_minutes"]
        assert db.execute("SELECT login FROM accounts WHERE role='super'").fetchone()["login"] == "owner"


def test_startup_recovers_after_connection_loss_and_process_exit_around_settings_commit(installation, monkeypatch):
    dsn = installation()
    monkeypatch.setenv("VIAPOL_DATABASE_URL", dsn)
    env = os.environ | {"VIAPOL_DATABASE_URL": make_conninfo(dsn, application_name="fixture-settings-import")}
    command = [sys.executable, "-m", "services.api.viapol.cli", "init"]

    def wait_for(check):
        end = monotonic() + 25
        while monotonic() < end:
            if value := check():
                return value
            sleep(0.1)
        pytest.fail("The isolated startup did not reach the expected database state")

    with monkeypatch.context() as pre_import:
        pre_import.setattr(store, "initial_settings", lambda: pytest.fail("fixture before settings"))
        with pytest.raises(pytest.fail.Exception, match="fixture before settings"):
            cli.main(["init"])

    with psycopg.connect(dsn, autocommit=True) as owner:
        owner.execute("""
            CREATE FUNCTION pause_fixture_settings() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN PERFORM pg_advisory_xact_lock(811014); RETURN NEW; END $$;
            CREATE TRIGGER pause_fixture_settings BEFORE INSERT ON settings
            FOR EACH ROW EXECUTE FUNCTION pause_fixture_settings();
            SELECT pg_advisory_lock(811014)
        """)
        with subprocess.Popen(command, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as launcher:
            try:
                blocked = wait_for(lambda: owner.execute("""
                    SELECT pid FROM pg_stat_activity WHERE datname=current_database()
                        AND application_name='fixture-settings-import' AND %s=ANY(pg_blocking_pids(pid))
                """, (owner.info.backend_pid,)).fetchone())
                assert owner.execute("SELECT pg_terminate_backend(%s)", (blocked[0],)).fetchone() == (True,)
                launcher.communicate(timeout=15)
                assert launcher.returncode != 0
            finally:
                if launcher.poll() is None:
                    launcher.kill()
        assert owner.execute("SELECT count(*) FROM settings").fetchone() == (0,)
        owner.execute("DROP TRIGGER pause_fixture_settings ON settings")

        with subprocess.Popen(command, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as launcher:
            try:
                revision, initial = wait_for(lambda: owner.execute("SELECT revision,value FROM settings").fetchone())
                assert owner.execute("SELECT count(*) FROM accounts").fetchone() == (0,)
            finally:
                launcher.terminate()
                launcher.communicate(timeout=15)

    first, second = (subprocess.Popen(command, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                      stderr=subprocess.PIPE, text=True) for _ in range(2))
    try:
        for process in (first, second):
            process.communicate("fixture-chief\nfixture-chief-password\nfixture-chief-password\n", timeout=35)
            assert process.returncode == 0
    finally:
        for process in (first, second):
            if process.poll() is None:
                process.kill()
                process.communicate()
    with store.connect() as db:
        assert db.execute("SELECT revision,value FROM settings").fetchone() == {"revision": revision, "value": initial}
        original = db.execute("SELECT login,password FROM accounts").fetchall()
        assert len(original) == 1 and original[0]["login"] == "fixture-chief"
    completed = subprocess.run(command, env=env, input="", text=True, capture_output=True, check=False, timeout=25)
    assert completed.returncode == 0
    with store.connect() as db:
        assert db.execute("SELECT login,password FROM accounts").fetchall() == original


def test_first_start_rejects_invalid_toml_and_restart_uses_saved_settings(installation, monkeypatch, tmp_path):
    monkeypatch.setenv("VIAPOL_DATABASE_URL", installation())
    copied = tmp_path / "api"
    shutil.copytree(store.ROOT / "config/defaults", copied / "config/defaults")
    local = copied / "config/local"
    local.mkdir()
    patch = local / "timeouts.toml"
    monkeypatch.setattr(store, "ROOT", copied)
    patch.write_text("[timeouts]\nknowledge_base_initial_seconds = 2026-12-17\n", encoding="utf-8")
    with pytest.raises(store.InitialSettingsError, match="неподдерживаемый тип"):
        cli.main(["init"])

    patch.write_text("[timeouts]\nknowledge_base_initial_seconds = 20\n", encoding="utf-8")
    with pytest.raises(ValueError, match=r"timeouts\.knowledge_base_deadline_seconds"):
        cli.main(["init"])
    with store.connect() as db:
        assert db.execute("SELECT 1 FROM settings").fetchone() is None
        assert not db.execute("SELECT 1 FROM accounts").fetchone()

    patch.write_text("[timeouts]\nknowledge_base_initial_seconds = 3\n", encoding="utf-8")
    cli.main(["init"])
    with store.connect() as db:
        settings = db.execute("SELECT revision,value FROM settings").fetchone()
    assert settings["value"]["timeouts"]["knowledge_base_initial_seconds"] == 3
    assert settings["value"]["timeouts"]["knowledge_base_deadline_seconds"] == 15

    patch.write_text("[timeouts]\nknowledge_base_initial_seconds = 20\n", encoding="utf-8")
    cli.main(["init"])
    with store.connect() as db:
        assert db.execute("SELECT revision,value FROM settings").fetchone() == settings


@pytest.mark.parametrize("populated", [False, True], ids=["empty", "prototype"])
def test_interrupted_migration_rolls_back_and_keeps_the_intended_target(installation, monkeypatch, populated):
    original = installation()
    foreign = installation()
    monkeypatch.setenv("VIAPOL_DATABASE_URL", original)
    upgrade = migrate.upgrade
    transfer = uuid4()

    def active_cases(db):
        return db.execute("""
            SELECT c.id, c.owner, t.thread, m.actor, f.due_at, f.revision, i.done,
                   b.number AS booking, o.target, o.status AS delivery
            FROM cases c JOIN topics t ON t.case_id=c.id
            LEFT JOIN transfers f ON f.case_id=c.id LEFT JOIN messages m ON m.case_id=c.id
            LEFT JOIN outbox o ON o.case_id=c.id LEFT JOIN bookings b ON b.case_id=c.id
            CROSS JOIN inbox i WHERE i.bot='staff' AND i.seq='91' ORDER BY c.id
        """).fetchall()

    if populated:
        create_prototype()
        with store.connect() as db:
            case = db.execute("SELECT id FROM cases").fetchone()["id"]
            db.execute("INSERT INTO staff(chat) VALUES (701)")
            db.execute("UPDATE cases SET owner=701,mode='staff' WHERE id=%s", (case,))
            db.execute("INSERT INTO topics(staff_id,case_id,thread) VALUES (701,%s,31)", (case,))
            db.execute("INSERT INTO messages(case_id,author,body,actor) VALUES (%s,'staff','Fixture',701)", (case,))
            db.execute("""
                INSERT INTO transfers(id,case_id,requested,due_at,revision)
                VALUES (%s,%s,'Fixture','2027-01-10T09:00:00+03:00',7)
            """, (transfer, case))
            db.execute("INSERT INTO inbox(bot,seq,event) VALUES ('staff','91','{}')")
            other = db.execute("INSERT INTO cases(lang) VALUES ('en') RETURNING id").fetchone()["id"]
            db.execute("INSERT INTO topics(staff_id,case_id,thread) VALUES (701,%s,32)", (other,))
            db.execute("INSERT INTO channels VALUES ('telegram','202',%s)", (other,))
            db.execute("""
                INSERT INTO outbox(bot,method,args,case_id,target)
                VALUES ('public','sendMessage','{"text":"Fixture reply"}',%s,202)
            """, (other,))
            before = active_cases(db)
            assert len(before) == 2

    args = ["init", "--adopt-existing"] if populated else ["init"]

    def interrupted(connection):
        upgrade(connection)
        raise RuntimeError("Fixture interruption before migration commit")

    with monkeypatch.context() as broken:
        broken.setattr(migrate, "upgrade", interrupted)
        with pytest.raises(RuntimeError, match="Fixture interruption"):
            cli.main(args)

    with store.connect() as db:
        assert db.execute("SELECT to_regclass('alembic_version') AS version").fetchone()["version"] is None
        if populated:
            assert active_cases(db) == before
    monkeypatch.setenv("VIAPOL_DATABASE_URL", foreign)
    with pytest.raises(RuntimeError, match="Идентификатор установки"):
        cli.main(["init"])
    monkeypatch.setenv("VIAPOL_DATABASE_URL", original)
    before_restart = installation_identity.target
    monkeypatch.setattr(installation_identity, "target", lambda db: before_restart(db) | {"server_identity": "restarted"})
    ready = Barrier(2, timeout=10)

    def restart():
        ready.wait()
        cli.main(args)

    with ThreadPoolExecutor(max_workers=2) as pool:
        attempts = [pool.submit(restart) for _ in range(2)]
        for attempt in attempts:
            attempt.result(timeout=20)
    cli.main(["init"])
    with store.connect() as db:
        assert migrate.revisions(db) == [migrate.head()]
        assert db.execute("SELECT to_regclass('viapol_installation_pending') AS marker").fetchone()["marker"] is None
        if populated:
            assert active_cases(db) == before
    with TestClient(app) as client:
        assert client.get("/health").status_code == 200


def test_pending_database_marker_requires_adoption_if_the_local_write_was_interrupted(installation, monkeypatch):
    monkeypatch.setenv("VIAPOL_DATABASE_URL", installation())

    def interrupted(self, binding):
        raise OSError("Fixture: local volume write failed")

    with monkeypatch.context() as broken:
        broken.setattr(installation_identity.Installation, "save", interrupted)
        with pytest.raises(OSError, match="local volume write failed"):
            cli.main(["init"])
    with store.connect() as db:
        original = db.execute("SELECT installation_id FROM viapol_installation_pending").fetchone()["installation_id"]
        assert not migrate.revisions(db)
    with pytest.raises(RuntimeError, match="--adopt-existing"):
        cli.main(["init"])
    cli.main(["init", "--adopt-existing"])
    with store.connect() as db:
        assert store.require_installation(db)["installation_id"] == original


def test_interruption_before_the_pending_database_marker_leaves_a_clean_first_start(installation, monkeypatch):
    monkeypatch.setenv("VIAPOL_DATABASE_URL", installation())
    remember = installation_identity.Installation.remember_pending

    def interrupted(self, db, binding):
        remember(self, db, binding)
        raise RuntimeError("Fixture: PostgreSQL stopped before commit")

    with monkeypatch.context() as broken:
        broken.setattr(installation_identity.Installation, "remember_pending", interrupted)
        with pytest.raises(RuntimeError, match="stopped before commit"):
            cli.main(["init"])
    assert installation_identity.configured().load() is None
    with store.connect() as db:
        assert installation_identity.empty_database(db)
    before_restart = installation_identity.target
    monkeypatch.setattr(installation_identity, "target", lambda db: before_restart(db) | {"server_identity": "restarted"})
    cli.main(["init"])
    with store.connect() as db:
        assert store.require_installation(db)["initialized"]


def test_initialized_database_without_settings_does_not_import_toml_again(installation, monkeypatch):
    monkeypatch.setenv("VIAPOL_DATABASE_URL", installation())
    cli.main(["init"])
    with store.connect() as db:
        db.execute("DELETE FROM settings")
    with pytest.raises(RuntimeError, match="отсутствуют ранее загруженные настройки"):
        cli.main(["init"])
    with store.connect() as db:
        assert db.execute("SELECT FROM settings").fetchone() is None


def create_prototype():
    with store.connect() as db:
        db.execute((store.ROOT / "viapol/schema.sql").read_text())
        db.execute("INSERT INTO settings(value) VALUES(%s)", (Jsonb(store.local_defaults()),))
        db.execute("INSERT INTO accounts(login,password,role) VALUES ('prototype-owner','test-hash','super')")
    save_data()


def test_versionless_prototype_requires_explicit_adoption(installation, monkeypatch):
    monkeypatch.setenv("VIAPOL_DATABASE_URL", installation())
    create_prototype()
    with pytest.raises(RuntimeError, match="--adopt-existing"), TestClient(app):
        pytest.fail("Startup upgraded the prototype without explicit adoption")
    with store.connect() as db:
        assert db.execute("SELECT to_regclass('alembic_version') AS version").fetchone()["version"] is None

    cli.main(["init", "--adopt-existing"])
    with TestClient(app) as client:
        assert client.get("/health").status_code == 200
    assert_data()
    with store.connect() as db:
        assert db.execute("SELECT login FROM accounts WHERE role='super'").fetchone()["login"] == "prototype-owner"


def test_explicit_adoption_refuses_incompatible_prototype(installation, monkeypatch):
    monkeypatch.setenv("VIAPOL_DATABASE_URL", installation())
    create_prototype()
    with store.connect() as db:
        db.execute("DROP INDEX messages_history")
    with pytest.raises(RuntimeError, match="схема прототипа"):
        cli.main(["init", "--adopt-existing"])
    assert_data()
    with store.connect() as db:
        assert db.execute("SELECT to_regclass('alembic_version') AS version").fetchone()["version"] is None
        assert db.execute("SELECT to_regclass('messages_history') AS index").fetchone()["index"] is None


def test_existing_versioned_database_keeps_its_records_on_adoption(installation, monkeypatch):
    monkeypatch.setenv("VIAPOL_DATABASE_URL", installation())
    upgrade = migrate.command.upgrade
    with monkeypatch.context() as previous:
        previous.delenv("VIAPOL_INSTALLATION_FILE")
        previous.setattr(migrate.command, "upgrade", lambda options, revision: upgrade(options, "0018_telegram_receivers"))
        cli.main(["init"])
    save_data()

    with pytest.raises(RuntimeError, match="--adopt-existing"), TestClient(app):
        pytest.fail("Startup bound an existing versioned database without explicit adoption")
    with store.connect() as db:
        assert db.execute("SELECT version_num FROM alembic_version").fetchone()["version_num"] == "0018_telegram_receivers"
    cli.main(["init", "--adopt-existing"])
    assert_data()
    with store.connect() as db:
        assert store.require_installation(db)["initialized"]


def test_upgrade_refuses_to_apply_revisions_until_the_backup_is_verified(installation, monkeypatch):
    monkeypatch.setenv("VIAPOL_DATABASE_URL", installation())
    create_prototype()
    with store.connect() as db:
        cfg = store.config(db)
        cfg["backup"]["application"]["enabled"] = False
        db.execute("UPDATE settings SET value=%s", (Jsonb(cfg),))
    attempts = 0

    def archive(settings, operation, *, prune):
        nonlocal attempts
        attempts += 1
        assert not prune and operation.startswith("before-schema-upgrade:")
        assert settings["enabled"]
        with store.connect() as db:
            assert not migrate.revisions(db)
            assert db.execute("SELECT count(*) AS n FROM bookings").fetchone()["n"] == 1
        if attempts == 1:
            raise RuntimeError("Fixture archive failure")
        return {"archive_id": "verified-fixture"}

    monkeypatch.setattr(jobs, "backup_application", archive)
    with pytest.raises(RuntimeError, match="Fixture archive failure"):
        cli.main(["init", "--adopt-existing"])
    with store.connect() as db:
        assert not migrate.revisions(db)
    cli.main(["init", "--adopt-existing"])
    cli.main(["init"])
    with TestClient(app) as client:
        assert client.get("/health").is_success
    assert attempts == 2
    assert_data()
    with store.connect() as db:
        assert not store.config(db)["backup"]["application"]["enabled"]


def test_recovery_prepares_legacy_archive_for_known_installation(installation, monkeypatch):
    monkeypatch.setenv("VIAPOL_DATABASE_URL", installation())
    cli.main(["init"])
    with store.connect() as db:
        original = store.require_installation(db)["installation_id"]

    monkeypatch.setenv("VIAPOL_DATABASE_URL", installation())
    create_prototype()
    with store.connect() as db:
        db.execute("""
            CREATE SCHEMA viapol_restore_state;
            CREATE TABLE viapol_restore_state.review (
                id boolean PRIMARY KEY DEFAULT true CHECK(id),archive text NOT NULL,snapshot_at timestamptz NOT NULL,
                planned boolean NOT NULL,dump_restored boolean NOT NULL,prepared_at timestamptz,released_at timestamptz
            );
            INSERT INTO viapol_restore_state.review(archive,snapshot_at,planned,dump_restored)
            VALUES('legacy-archive',now(),true,true)
        """)
    with pytest.raises(RuntimeError, match="БД закрыта до сверки"):
        cli.main(["init"])
    cli.main(["recovery", "prepare", "--verified-admin", "prototype-owner"])
    cli.main(["recovery", "resume"])
    with TestClient(app) as client:
        assert client.get("/health").status_code == 200
    with store.connect() as db:
        assert store.require_installation(db)["installation_id"] == original
        assert store.config(db)["handoff"]["quoted_wait_minutes"] == 71
        assert db.execute("SELECT number FROM bookings").fetchone()["number"] == "fixture-booking"


def test_service_entrypoint_keeps_binding_in_its_own_directory(installation, tmp_path):
    api = tmp_path / "api"
    for directory in ("viapol", "migrations", "config/defaults"):
        shutil.copytree(store.ROOT / directory, api / directory, ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copy2(store.ROOT / "run", api / "run")
    env = {"PATH": os.environ["PATH"], "VIAPOL_DATABASE_URL": installation(), "VIAPOL_BUNDLED_PYTHON": sys.executable}

    result = subprocess.run([str(api / "run"), "init"], cwd=tmp_path, env=env, start_new_session=True,
                            text=True, input="owner\ntest-password\ntest-password\n", capture_output=True, check=False)
    assert result.returncode == 0, result.stderr
    assert (api / "config/local/installation/identity.json").is_file()

    settings_file = api / "settings.toml"
    settings_file.write_text("[handoff]\nquoted_wait_minutes = 71\n", encoding="utf-8")
    result = subprocess.run(
        [str(api / "run"), "config", "import", str(settings_file), "--preview"],
        cwd=tmp_path, env=env, start_new_session=True, text=True,
        input="owner\ntest-password\n", capture_output=True, check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "handoff.quoted_wait_minutes" in result.stdout

    env["VIAPOL_DATABASE_URL"] = installation()
    result = subprocess.run([str(api / "run"), "init"], cwd=tmp_path, env=env, start_new_session=True,
                            text=True, input="", capture_output=True, check=False)
    assert result.returncode != 0
    assert "Идентификатор установки" in result.stderr
