import hashlib
import os
import secrets
import sys
import tomllib
from pathlib import Path
from uuid import uuid4

import psycopg
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from pydantic import JsonValue, TypeAdapter, ValidationError

ROOT = Path(__file__).resolve().parent.parent
SETTINGS_TREE = TypeAdapter(dict[str, JsonValue])


class InitialSettingsError(ValueError):
    """The first-start settings could not be loaded into a new database."""


def connect(**options):
    return psycopg.connect(os.environ["VIAPOL_DATABASE_URL"], row_factory=dict_row, **options)


def local_defaults(*, include_local=True):
    data = {}
    paths = sorted((ROOT / "config/defaults").glob("*.toml"))
    for p in paths:
        data.update(tomllib.loads(p.read_text(encoding="utf-8")))
    if not include_local:
        return data
    from .admin_settings import merge

    for p in sorted((ROOT / "config/local").glob("*.toml")):
        data = merge(data, remove_retired_settings(tomllib.loads(p.read_text(encoding="utf-8"))))
    return data


def initial_settings():
    from .admin_settings import validate

    try:
        candidate = local_defaults()
    except (OSError, UnicodeError, tomllib.TOMLDecodeError):
        raise InitialSettingsError("Не удалось прочитать начальные настройки TOML") from None
    try:
        candidate = SETTINGS_TREE.validate_python(candidate, strict=True)
    except ValidationError:
        raise InitialSettingsError("Начальные настройки TOML содержат неподдерживаемый тип значения") from None
    cfg, conflicts = validate(remove_retired_settings(candidate), {}, replace=True)
    if conflicts:
        reasons = "\n".join(f"{item['key']} — {item['reason']}" for item in conflicts)
        raise InitialSettingsError(f"Начальные настройки TOML отклонены:\n{reasons}")
    return cfg


def remove_retired_settings(settings):
    filtered = {key: value for key, value in settings.items() if key != "exchange_rates"}
    conversation = filtered.get("conversation")
    handoff = filtered.get("handoff", {})
    if isinstance(conversation, dict) and "draft_ttl_hours" in conversation and isinstance(handoff, dict):
        filtered["handoff"] = {"staff_draft_ttl_hours": conversation["draft_ttl_hours"], **handoff}
    retired = {
        "handoff": {"invitation_reminder_minutes", "admin_alert_minutes", "alert_before_closing"},
        "team": {"rejection_reasons", "escalation_reasons"},
        "conversation": {"manual_group_sizes", "allow_mode_switch", "draft_ttl_hours", "link_ttl_minutes"},
        "itinerary": {"allow_same_day", "minimum_connection_minutes", "allow_change_of_location"},
        "timeouts": {"exchange_rates_seconds"},
    }
    for section, names in retired.items():
        if isinstance(filtered.get(section), dict):
            filtered[section] = {key: value for key, value in filtered[section].items() if key not in names}
    return filtered


def require_installation(db):
    from .installation import configured

    if identity := configured():
        return identity.require(db)
    return None


def require_operational(db):
    from .recovery import holding

    marker = require_installation(db)
    if holding(db):
        raise RuntimeError("Восстановленная БД закрыта до сверки. Выполните ./run recovery status.")
    return marker


def setup(*, adopting=False, recovering=False):
    from .installation import Binding, mismatch, startup
    from .migrate import head, revisions, startup_connection, upgrade
    from .recovery import review
    from .staff_access import register_bound_staff
    dsn = os.environ["VIAPOL_DATABASE_URL"]
    with startup() as identity, startup_connection(dsn) as (connection, db):
        with connection.begin():
            restored = review(db)
            if recovering and (not restored or not restored["dump_restored"] or restored["released_at"]):
                raise RuntimeError("Нет загруженного архива, ожидающего сверки")
            if not recovering and restored and not restored["released_at"]:
                raise RuntimeError("Восстановленная БД закрыта до сверки. Выполните ./run recovery status.")
            binding = identity.prepare(db, ROOT, adopt=adopting, recovering=recovering) if identity else None
            if binding and binding.pending and not recovering:
                identity.remember_pending(db, binding)

        if binding and binding.pending and not recovering and identity.load() != binding:
            identity.save(binding)

        with connection.begin():
            if revisions(db) != [head()]:
                if binding and not recovering and not (binding.pending and binding.pending["empty"]):
                    from .jobs import backup_application

                    saved = db.execute("SELECT value FROM settings WHERE id").fetchone()
                    if saved is None:
                        raise mismatch(db, "отсутствуют ранее загруженные настройки; восстановите их из проверенной копии")
                    backups = fill_missing(saved["value"].get("backup", {}), local_defaults()["backup"])
                    backup = backups["application"] | {"enabled": True}
                    archive = backup_application(backup, f"before-schema-upgrade:{uuid4()}", prune=False)
                    if not isinstance(archive, dict) or not archive.get("archive_id"):
                        raise RuntimeError("Перед обновлением схемы требуется проверенная резервная копия PostgreSQL")
                    print(f"Резервная копия до обновления схемы · {archive['archive_id']}", file=sys.stderr)
                upgrade(connection)
            if binding:
                db.execute("""
                    INSERT INTO installation_identity(installation_id) VALUES(%s) ON CONFLICT(id) DO NOTHING
                """, (binding.installation_id,))
                if binding.pending and not recovering:
                    db.execute("DROP TABLE viapol_installation_pending")

        if binding and (binding.pending is not None or identity.load() is None):
            identity.save(Binding(binding.installation_id))

        with connection.begin():
            marker = identity.require(db) if identity else None
            db.execute("SELECT pg_advisory_xact_lock(58291340)")
            row = db.execute("SELECT value FROM settings").fetchone()
            if row is None:
                if marker and marker["initialized"]:
                    raise mismatch(db, "отсутствуют ранее загруженные настройки; восстановите их из проверенной копии")
                cfg = initial_settings()
                db.execute("INSERT INTO settings(value) VALUES (%s)", (Jsonb(cfg),))
                sync_staff(db, cfg)
            else:
                # A release can introduce a setting. A restart preserves all values
                # already saved by an administrator.
                defaults = local_defaults(include_local=False)
                cfg = fill_missing(row["value"], defaults)
                from .admin_settings import model_conflicts

                for path, reason in model_conflicts(cfg):
                    raise InitialSettingsError(f"{'.'.join(path)} — {reason}")
                if cfg != row["value"]:
                    db.execute("UPDATE settings SET value=%s,revision=revision+1", (Jsonb(cfg),))
            register_bound_staff(db)
            if marker and not marker["initialized"]:
                db.execute("UPDATE installation_identity SET initialized=true WHERE id")


def ready(db):
    from .installation import database_binding, mismatch
    from .migrate import head, revisions

    if database_binding(db) is None:
        raise mismatch(db, "привязка отсутствует; используйте ./run init, для старой БД добавьте --adopt-existing")
    marker = require_operational(db)
    if (not marker["initialized"] or revisions(db) != [head()]
            or db.execute("SELECT 1 FROM settings WHERE id").fetchone() is None):
        raise RuntimeError("Прикладная БД не готова. Выполните ./run init.")


def fill_missing(saved, defaults):
    result = dict(saved)
    for name, default in defaults.items():
        if name not in result:
            result[name] = default
        elif name != "company_facts" and isinstance(result[name], dict) and isinstance(default, dict):
            result[name] = fill_missing(result[name], default)
    return result


def sync_staff(db, cfg):
    ids = set(cfg["staff"]["telegram_ids"] + cfg["team"]["administrator_telegram_ids"])
    for chat in ids:
        db.execute("INSERT INTO staff(chat) VALUES(%s) ON CONFLICT DO NOTHING", (chat,))
    db.execute("UPDATE staff SET available=false WHERE NOT(chat=ANY(%s::bigint[]))", (list(ids),))


def config(db):
    return db.execute("SELECT value FROM settings WHERE id").fetchone()["value"]


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


_hasher = PasswordHasher()


def password_hash(value):
    return _hasher.hash(value)


def password_needs_rehash(encoded):
    return not encoded.startswith("$argon2") or _hasher.check_needs_rehash(encoded)


def password_ok(value, encoded):
    if encoded.startswith("$argon2"):
        try:
            return _hasher.verify(encoded, value)
        except (InvalidHashError, VerificationError):
            return False
    try:
        salt, expected = encoded.split(".")
        actual = hashlib.scrypt(value.encode(), salt=bytes.fromhex(salt), n=16384, r=8, p=1).hex()
    except ValueError:
        return False
    return secrets.compare_digest(actual, expected)


def message(db, case_id, author, body, public=True, actor=None, *, primary_answer=False):
    if public:
        db.execute("SELECT id FROM cases WHERE id=%s FOR NO KEY UPDATE", (case_id,))
    if public and author in {"staff","admin"}:
        # Cross-case browser notifications need an ID ordered with visible commits.
        db.execute("SELECT pg_advisory_xact_lock(58291341)")
    return db.execute(
        "INSERT INTO messages(case_id,author,body,public,actor,primary_answer) VALUES(%s,%s,%s,%s,%s,%s) RETURNING id",
        (case_id, author, body, public, actor, primary_answer),
    ).fetchone()["id"]


def channel_case(db, kind, identity, lang):
    from .delivery import CASE_NOT_EXPIRED, retention_parameters

    # Serialise creation and updates for the same external identity.
    db.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", (kind + ":" + identity,))
    channel = "telegram" if kind == "telegram" else db.execute(
        "SELECT channel FROM web_sessions WHERE identity=%s", (identity,)
    ).fetchone()["channel"]
    retention = retention_parameters(config(db))
    case = db.execute(f"""
        SELECT c.* FROM cases c JOIN channels h ON c.id=h.case_id
        WHERE h.kind=%s AND h.identity=%s AND c.origin_channel=%s AND c.origin_identity=h.identity
            AND ({CASE_NOT_EXPIRED}) FOR UPDATE OF c
    """, (kind, identity, channel, *retention)).fetchone()
    if case is None:
        case = db.execute("""
            INSERT INTO cases(lang,origin_channel,origin_identity) VALUES(%s,%s,%s) RETURNING *
        """, (lang,channel,identity)).fetchone()
        db.execute("""
            INSERT INTO channels VALUES(%s,%s,%s)
            ON CONFLICT (kind,identity) DO UPDATE SET case_id=excluded.case_id
        """, (kind, identity, case["id"]))
    return case
