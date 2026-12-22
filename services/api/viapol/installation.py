"""Pair the API's local configuration with its PostgreSQL installation."""
import json
import os
from contextlib import contextmanager
from dataclasses import dataclass
from fcntl import LOCK_EX, flock
from pathlib import Path
from tempfile import NamedTemporaryFile
from uuid import UUID, uuid4

from alembic.script import ScriptDirectory
from psycopg import sql


class IdentityError(RuntimeError):
    pass


@dataclass(frozen=True)
class Binding:
    installation_id: UUID
    pending: dict | None = None


def database_binding(db):
    if db.execute("SELECT to_regclass('installation_identity') AS marker").fetchone()["marker"] is None:
        return None
    return db.execute("SELECT installation_id, initialized FROM installation_identity WHERE id").fetchone()


def target(db):
    actual = db.execute("""
        SELECT oid, current_schema() AS schema,
            CASE WHEN has_function_privilege('pg_control_system()', 'EXECUTE')
                THEN (pg_control_system()).system_identifier::text
                ELSE pg_postmaster_start_time()::text
            END AS server_identity
        FROM pg_database WHERE datname=current_database()
    """).fetchone()
    info = db.connection.info
    return {"host": info.host, "port": info.port, "database": info.dbname, **actual}


def mismatch(db, detail):
    info = db.connection.info
    return IdentityError(f"Идентификатор установки · PostgreSQL {info.host}:{info.port} / {info.dbname} · {detail}")


def empty_database(db):
    return not db.execute("""
        SELECT EXISTS (
            SELECT FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
            WHERE n.nspname !~ '^pg_' AND n.nspname NOT IN ('information_schema','viapol_restore_state')
                AND c.relkind IN ('r','p','v','m','S','f')
                AND NOT (n.nspname=current_schema() AND c.relname='viapol_installation_pending')
        ) AS present
    """).fetchone()["present"]


def schema_signature(db, schema):
    rows = db.execute("""
        WITH tables AS (
            SELECT c.oid,c.relname FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
            WHERE n.nspname=%s AND c.relkind='r'
        )
        SELECT relname,'column' AS kind,a.attname AS name,
            jsonb_build_array(format_type(a.atttypid,a.atttypmod),a.attnotnull,a.attidentity,
                              pg_get_expr(d.adbin,d.adrelid))::text AS definition
        FROM tables t JOIN pg_attribute a ON a.attrelid=t.oid
        LEFT JOIN pg_attrdef d ON d.adrelid=t.oid AND d.adnum=a.attnum
        WHERE a.attnum>0 AND NOT a.attisdropped
        UNION ALL
        SELECT relname,'constraint','',pg_get_constraintdef(c.oid)
        FROM tables t JOIN pg_constraint c ON c.conrelid=t.oid
        UNION ALL
        SELECT t.relname,'index',idx.relname,
            jsonb_build_array(i.indisunique,pg_get_expr(i.indpred,i.indrelid),ARRAY(
                SELECT pg_get_indexdef(i.indexrelid,k,false) FROM generate_series(1,i.indnatts) AS k
            ))::text
        FROM tables t JOIN pg_index i ON i.indrelid=t.oid JOIN pg_class idx ON idx.oid=i.indexrelid
    """, (schema,)).fetchall()
    return {tuple(row.values()) for row in rows}


def validate_adoption(db, root):
    if db.execute("SELECT to_regclass('alembic_version') AS version").fetchone()["version"]:
        revisions = db.execute("SELECT version_num FROM alembic_version").fetchall()
        known = {revision.revision for revision in ScriptDirectory(str(root / "migrations")).walk_revisions()}
        if len(revisions) != 1 or revisions[0]["version_num"] not in known:
            raise mismatch(db, "ревизия Alembic не поддерживается")
    else:
        actual = schema_signature(db, target(db)["schema"])
        # Compare the unversioned database with the exact baseline before 0001 can change it.
        # The reference exists inside a rolled-back savepoint and cannot persist in this database.
        reference = "viapol_reference_" + uuid4().hex
        db.execute("SAVEPOINT viapol_prototype_reference")
        db.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(reference)))
        db.execute(sql.SQL("SET LOCAL search_path TO {}").format(sql.Identifier(reference)))
        db.execute((root / "viapol/schema.sql").read_text())
        expected = schema_signature(db, reference)
        db.execute("ROLLBACK TO SAVEPOINT viapol_prototype_reference")
        db.execute("RELEASE SAVEPOINT viapol_prototype_reference")
        if not expected <= actual:
            raise mismatch(db, "схема прототипа не соответствует исходной ревизии")
    relations = db.execute("""
        SELECT to_regclass('settings') IS NOT NULL AND to_regclass('accounts') IS NOT NULL
           AND to_regclass('cases') IS NOT NULL AND to_regclass('bookings') IS NOT NULL AS present
    """).fetchone()["present"]
    if not relations or not db.execute("SELECT 1 FROM settings WHERE id AND jsonb_typeof(value)='object'").fetchone():
        raise mismatch(db, "отсутствуют сохранённые настройки или обязательные таблицы")


class Installation:
    def __init__(self, path):
        self.path = path

    def load(self):
        try:
            data = json.loads(self.path.read_text())
            return Binding(UUID(data["installation_id"]), data.get("pending"))
        except FileNotFoundError:
            return None
        except (KeyError, TypeError, ValueError) as error:
            raise IdentityError(f"Идентификатор установки · проверьте файл {self.path}") from error

    def save(self, binding):
        with NamedTemporaryFile(mode="w", dir=self.path.parent, delete=False) as tmp:
            temporary = Path(tmp.name)
            try:
                json.dump({"installation_id": str(binding.installation_id), "pending": binding.pending}, tmp)
                tmp.write("\n")
                tmp.flush()
                os.fsync(tmp.fileno())
                temporary.replace(self.path)
            finally:
                temporary.unlink(missing_ok=True)
        directory = os.open(self.path.parent, os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)

    def prepare(self, db, root, *, adopt, recovering):
        local = self.load()
        marker = database_binding(db)
        if marker is not None:
            if local and marker["installation_id"] == local.installation_id:
                return local
            if local or not (adopt or recovering):
                raise mismatch(db, "подключена чужая БД; для подключения без локального файла нужен ./run init --adopt-existing")
            validate_adoption(db, root)
            return Binding(marker["installation_id"])

        if db.execute("SELECT to_regclass('viapol_installation_pending') AS marker").fetchone()["marker"]:
            pending = db.execute("SELECT installation_id,was_empty FROM viapol_installation_pending WHERE id").fetchone()
            if not pending or (local and (not local.pending or pending["installation_id"] != local.installation_id)):
                raise mismatch(db, "незавершённая инициализация принадлежит другой установке")
            if not local and not adopt:
                raise mismatch(db, "привязка сохранена только в БД; проверьте подключение и выполните ./run init --adopt-existing")
            if pending["was_empty"] != empty_database(db):
                raise mismatch(db, "состояние БД изменилось во время незавершённой инициализации")
            if not pending["was_empty"]:
                validate_adoption(db, root)
            return local or Binding(pending["installation_id"], {"target": target(db), "empty": pending["was_empty"]})

        target_state = {"target": target(db), "empty": empty_database(db)}
        if local and local.pending != target_state and not recovering:
            raise mismatch(db, "в БД отсутствует сохранённая привязка; проверьте подключение или восстановите архив")
        if adopt and local is None and target_state["empty"]:
            raise mismatch(db, "в БД нет данных для подключения; для новой установки выполните ./run init")
        if not target_state["empty"]:
            if not (local or adopt or recovering):
                raise mismatch(db, "для существующей БД выполните ./run init --adopt-existing")
            validate_adoption(db, root)
        return Binding(local.installation_id if local else uuid4(), target_state)

    def require(self, db):
        local = self.load()
        marker = database_binding(db)
        if local is None or marker is None or marker["installation_id"] != local.installation_id:
            raise mismatch(db, "БД не совпадает с локальной привязкой")
        return marker

    def remember_pending(self, db, binding):
        db.execute("""
            CREATE TABLE IF NOT EXISTS viapol_installation_pending (
                id boolean PRIMARY KEY DEFAULT true CHECK(id), installation_id uuid NOT NULL, was_empty boolean NOT NULL
            )
        """)
        db.execute("""
            INSERT INTO viapol_installation_pending(installation_id,was_empty) VALUES(%s,%s)
            ON CONFLICT(id) DO NOTHING
        """, (binding.installation_id, binding.pending["empty"]))


def configured():
    path = os.environ.get("VIAPOL_INSTALLATION_FILE")
    return Installation(Path(path)) if path else None


@contextmanager
def startup():
    installation = configured()
    if installation is None:
        yield None
        return
    path = installation.path
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock = os.open(path.with_name(path.name + ".lock"), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        flock(lock, LOCK_EX)
        yield installation
    finally:
        os.close(lock)
