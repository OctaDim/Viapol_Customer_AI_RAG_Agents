"""Bind the Airflow init container to the PostgreSQL installation it owns."""

import argparse
import json
import os
import re
import subprocess
import sys
from contextlib import contextmanager
from dataclasses import dataclass
from fcntl import LOCK_EX, flock
from pathlib import Path
from tempfile import NamedTemporaryFile
from uuid import UUID, uuid4

from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.pool import NullPool


STATE = Path("/opt/airflow/state")
IDENTITY_FILE = "metadata-installation.json"
MARKER = "public.viapol_airflow_installation"


class IdentityError(RuntimeError):
    pass


@dataclass(frozen=True)
class Binding:
    installation_id: UUID
    pending: str | None = None


@contextmanager
def lock_state(directory):
    descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        flock(descriptor, LOCK_EX)
        yield
    finally:
        os.close(descriptor)


def read_binding(directory):
    try:
        saved = json.loads((directory / IDENTITY_FILE).read_text())
        pending = saved.get("pending")
        if pending is not None and not isinstance(pending, str):
            raise ValueError("Invalid pending target")
        return Binding(UUID(saved["installation_id"]), pending)
    except FileNotFoundError:
        return None
    except (AttributeError, KeyError, TypeError, ValueError) as exc:
        raise IdentityError(f"повреждён локальный файл {IDENTITY_FILE}") from exc


def write_binding(directory, binding):
    with NamedTemporaryFile(mode="w", dir=directory, delete=False) as temporary:
        path = Path(temporary.name)
        try:
            json.dump({"installation_id": str(binding.installation_id), "pending": binding.pending}, temporary)
            temporary.write("\n")
            temporary.flush()
            os.fsync(temporary.fileno())
            path.replace(directory / IDENTITY_FILE)
        finally:
            path.unlink(missing_ok=True)
    descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def local_id(directory):
    saved = read_binding(directory)
    if saved is None or saved.pending is not None:
        raise IdentityError("локальная привязка ещё не завершена")
    return saved.installation_id


def safe_name(value):
    return value if value and re.fullmatch(r"[a-zA-Z0-9_.:-]+", value) else "<локальный или скрытый>"


@contextmanager
def locked_database(url, directory):
    endpoint = f"PostgreSQL {safe_name(url.host)}:{url.port or 5432} / {safe_name(url.database)}"
    try:
        engine = create_engine(url, future=True, poolclass=NullPool, connect_args={"connect_timeout": 5})
        with lock_state(directory), engine.connect() as db:
            db.execute(text("SELECT pg_advisory_lock(hashtext('viapol-airflow-metadata-installation'))"))
            yield db
    except IdentityError as exc:
        raise IdentityError(f"{endpoint} · {exc}") from None
    except SQLAlchemyError:
        raise IdentityError(f"{endpoint} · ошибка проверки подключения или схемы") from None


def read_marker(db):
    if db.execute(text("SELECT to_regclass(:marker)"), {"marker": MARKER}).scalar_one() is None:
        return None
    marker = db.execute(text(f"SELECT installation_id, initialized FROM {MARKER} WHERE singleton")).one_or_none()
    if marker is None:
        raise IdentityError("в таблице привязки нет идентификатора")
    return marker


def empty_metadata(db):
    return db.execute(text("""
        SELECT NOT EXISTS (
            SELECT FROM pg_namespace WHERE nspname !~ '^pg_' AND nspname NOT IN ('public', 'information_schema')
            UNION ALL SELECT FROM pg_class WHERE relnamespace = 'public'::regnamespace
            UNION ALL SELECT FROM pg_proc WHERE pronamespace = 'public'::regnamespace
        )
    """)).scalar_one()


def verify_airflow_schema(db):
    relations = db.execute(text("""
        SELECT to_regclass('public.alembic_version') IS NOT NULL AND to_regclass('public.dag') IS NOT NULL
           AND to_regclass('public.dag_run') IS NOT NULL AND to_regclass('public.task_instance') IS NOT NULL
    """)).scalar_one()
    if not relations or not db.execute(text("SELECT version_num FROM public.alembic_version")).scalar_one_or_none():
        raise IdentityError("отсутствует установленная схема метаданных Airflow")


def target_id(db):
    return db.execute(text("""
        SELECT oid::text || '/' || CASE WHEN has_function_privilege('pg_control_system()', 'EXECUTE')
            THEN (pg_control_system()).system_identifier::text
            ELSE pg_postmaster_start_time()::text END
        FROM pg_database WHERE datname = current_database()
    """)).scalar_one()


def bind_new_marker(db, directory, saved, *, initialized):
    target = target_id(db)
    if saved and saved.pending is not None and saved.pending != target:
        raise IdentityError("незавершённая привязка относится к другой базе метаданных")
    installation_id = saved.installation_id if saved else uuid4()
    write_binding(directory, Binding(installation_id, target))
    db.execute(text(f"""
        CREATE TABLE {MARKER} (
            singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
            installation_id uuid NOT NULL,
            initialized boolean NOT NULL
        )
    """))
    db.execute(text(f"INSERT INTO {MARKER} (installation_id, initialized) VALUES (:id, :initialized)"),
               {"id": installation_id, "initialized": initialized})
    db.commit()
    write_binding(directory, Binding(installation_id))


def startup(url, directory, *, migrate):
    with locked_database(url, directory) as db:
        saved, marker = read_binding(directory), read_marker(db)
        if marker is None:
            if saved and saved.pending is None:
                raise IdentityError("в подключённой базе метаданных отсутствует привязка установки")
            if (directory / "passwords.json").exists() or not empty_metadata(db):
                raise IdentityError("существующая установка требует явной привязки проверенной базы метаданных")
            bind_new_marker(db, directory, saved, initialized=False)
            initialized = False
        else:
            installation_id, initialized = marker
            if saved is None or saved.installation_id != installation_id:
                raise IdentityError("база метаданных имеет другой или неподтверждённый идентификатор установки")
            if initialized:
                verify_airflow_schema(db)
            if saved.pending is not None:
                write_binding(directory, Binding(saved.installation_id))
            db.commit()

        migrate()
        if not initialized:
            verify_airflow_schema(db)
            db.execute(text(f"UPDATE {MARKER} SET initialized = true WHERE singleton"))
            db.commit()


def adopt_restored(url, directory, expected_id):
    with locked_database(url, directory) as db:
        saved, marker = read_binding(directory), read_marker(db)
        if marker is None or marker.installation_id != expected_id or (saved and saved.installation_id != expected_id):
            raise IdentityError("проверяемый идентификатор восстановления не совпадает с привязкой установки")
        verify_airflow_schema(db)
        write_binding(directory, Binding(expected_id))


def adopt_legacy(url, directory, dag_id, run_id):
    with locked_database(url, directory) as db:
        saved, marker = read_binding(directory), read_marker(db)
        if marker is not None:
            raise IdentityError("база метаданных уже имеет идентификатор, используйте adopt-metadata")
        verify_airflow_schema(db)
        observed = db.execute(text("""
            SELECT 1 FROM public.dag_run WHERE dag_id = :dag_id AND run_id = :run_id
        """), {"dag_id": dag_id, "run_id": run_id}).first()
        if observed is None:
            raise IdentityError("в базе метаданных отсутствует указанный запуск DAG")
        bind_new_marker(db, directory, saved, initialized=True)


def migrate_metadata():
    subprocess.run([sys.executable, "/opt/airflow/dags/bootstrap_auth.py"], check=True)
    subprocess.run(["airflow", "db", "migrate"], check=True)


def main():
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("start")
    commands.add_parser("metadata-identity")
    commands.add_parser("adopt-metadata").add_argument("installation_id", type=UUID)
    legacy = commands.add_parser("adopt-legacy-metadata")
    legacy.add_argument("dag_id")
    legacy.add_argument("run_id")
    args = parser.parse_args()

    try:
        if args.action == "metadata-identity":
            print(local_id(STATE))
            return 0
        try:
            url = make_url(os.environ["AIRFLOW__DATABASE__SQL_ALCHEMY_CONN"])
            if url.get_backend_name() != "postgresql":
                raise ValueError
        except (KeyError, SQLAlchemyError, ValueError):
            raise IdentityError("проверьте строку подключения PostgreSQL") from None
        if args.action == "start":
            startup(url, STATE, migrate=migrate_metadata)
        elif args.action == "adopt-metadata":
            adopt_restored(url, STATE, args.installation_id)
        else:
            adopt_legacy(url, STATE, args.dag_id, args.run_id)
    except IdentityError as exc:
        print(f"Идентификатор метаданных Airflow · {exc}", file=sys.stderr)
        return 1
    except (OSError, subprocess.CalledProcessError):
        print("Идентификатор метаданных Airflow · не удалось завершить инициализацию", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
