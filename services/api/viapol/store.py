import hashlib
import os
import secrets
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError
import tomllib
from pathlib import Path

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

ROOT = Path(__file__).resolve().parent.parent


def connect():
    return psycopg.connect(os.environ["VIAPOL_DATABASE_URL"], row_factory=dict_row)


def local_defaults(*, include_local=True):
    data = {}
    paths = sorted((ROOT / "config/defaults").glob("*.toml"))
    for p in paths:
        data.update(tomllib.loads(p.read_text()))
    if not include_local:
        return data
    for p in sorted((ROOT / "config/local").glob("*.toml")):
        for section, values in tomllib.loads(p.read_text()).items():
            data.setdefault(section, {}).update(values)
    return data


def setup(*, recovering=False):
    from .migrate import upgrade
    from .recovery import holding
    from .staff_access import register_bound_staff
    with connect() as db:
        db.execute("SELECT pg_advisory_xact_lock(58291343)")
        if not recovering and holding(db):
            raise RuntimeError("Восстановленная БД закрыта до сверки. Выполните ./run recovery status.")
        upgrade()
        db.execute("SELECT pg_advisory_xact_lock(58291340)")
        row = db.execute("SELECT value FROM settings").fetchone()
        if row is None:
            cfg = local_defaults()
            db.execute("INSERT INTO settings(value) VALUES (%s)", (Jsonb(cfg),))
            sync_staff(db, cfg)
        else:
            # A release can introduce a setting. A restart preserves all values
            # already saved by an administrator.
            defaults = local_defaults(include_local=False)
            cfg = fill_missing(row["value"], defaults)
            if cfg != row["value"]:
                db.execute("UPDATE settings SET value=%s,revision=revision+1", (Jsonb(cfg),))
        register_bound_staff(db)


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
    retention = retention_parameters(config(db))
    case = db.execute(f"""
        SELECT c.* FROM cases c JOIN channels h ON c.id=h.case_id
        WHERE h.kind=%s AND h.identity=%s AND ({CASE_NOT_EXPIRED}) FOR UPDATE OF c
    """, (kind, identity, *retention)).fetchone()
    if case is None:
        case = db.execute("INSERT INTO cases(lang) VALUES(%s) RETURNING *", (lang,)).fetchone()
        db.execute("""
            INSERT INTO channels VALUES(%s,%s,%s)
            ON CONFLICT (kind,identity) DO UPDATE SET case_id=excluded.case_id
        """, (kind, identity, case["id"]))
    return case
