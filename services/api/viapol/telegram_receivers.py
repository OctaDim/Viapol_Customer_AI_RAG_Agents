"""Track the configured and Telegram-confirmed receiver for each bot."""
import hmac
import secrets
from urllib.parse import urlsplit

from fastapi import HTTPException
from psycopg.types.json import Jsonb

from . import store


ROLES = {"public": "tourist", "staff": "staff"}


def valid_url(value):
    try:
        url = urlsplit(value)
        return (url.scheme == "https" and bool(url.hostname) and url.port != 0
                and not (url.username or url.password or url.fragment)
                and not any(char.isspace() or ord(char) < 32 for char in value))
    except ValueError:
        return False


def fallback_due(row, settings):
    first = row["first_failure_at"]
    return first is not None and row["last_error_at"] - first >= settings["webhook_failure_timeout_minutes"] * 60


def control(db, bot, cfg):
    settings = cfg["telegram_ingress"]
    role = settings[ROLES[bot]]
    target = role["webhook_url"] if role["mode"] == "webhook" else ""
    row = db.execute("SELECT * FROM telegram_receivers WHERE bot=%s", (bot,)).fetchone()
    if target and not row:
        db.execute("INSERT INTO telegram_receivers(bot,secret) VALUES(%s,%s) ON CONFLICT DO NOTHING",
                   (bot, secrets.token_urlsafe(32)))
        row = db.execute("SELECT * FROM telegram_receivers WHERE bot=%s", (bot,)).fetchone()
    return {
        "target": target,
        "active": row["url"] if row else "",
        "secret": row["secret"] if target and row else "",
        "fallback": bool(row and target == row["url"] and fallback_due(row, settings)),
        "clear": bool(row and not target and row["reason"] not in {"polling_applied", "webhook_unavailable"}),
    }


def authenticate(db, bot, supplied):
    row = db.execute("SELECT * FROM telegram_receivers WHERE bot=%s FOR UPDATE", (bot,)).fetchone()
    role = store.config(db)["telegram_ingress"][ROLES[bot]]
    if (not row or not (row["url"] or role["mode"] == "webhook")
            or not hmac.compare_digest(supplied.encode(), row["secret"].encode())):
        raise HTTPException(403)
    db.execute("""
        UPDATE telegram_receivers SET first_failure_at=NULL WHERE bot=%s AND first_failure_at IS NOT NULL
    """, (bot,))


def report(db, bot, event):
    saved = db.execute("SELECT value FROM settings WHERE id FOR UPDATE").fetchone()["value"]
    settings = saved["telegram_ingress"]
    role = settings[ROLES[bot]]
    row = db.execute("SELECT * FROM telegram_receivers WHERE bot=%s FOR UPDATE", (bot,)).fetchone()
    if not row:
        raise HTTPException(409, "Receiver settings were not read")
    url, action = event.url, event.action
    if action == "registered":
        if not valid_url(url):
            raise HTTPException(422, "Expected a valid HTTPS webhook")
        db.execute("""
            UPDATE telegram_receivers SET url=%s,changed_at=now(),reason='registered',
                first_failure_at=NULL,last_error_at=floor(extract(epoch FROM now()))::bigint
            WHERE bot=%s AND url<>%s
        """, (url, bot, url))
    elif action == "registration_failed":
        if role["mode"] == "webhook" and role["webhook_url"] == url:
            db.execute("UPDATE telegram_receivers SET reason='registration_failed' WHERE bot=%s", (bot,))
    elif action == "registration_lost" and url and row["url"] == url:
        db.execute("""
            UPDATE telegram_receivers SET url='',changed_at=now(),reason='registration_lost',first_failure_at=NULL
            WHERE bot=%s
        """, (bot,))
    elif url and row["url"] == url and action == "observed":
        if event.pending == 0:
            db.execute("""
                UPDATE telegram_receivers SET first_failure_at=NULL,last_error_at=GREATEST(last_error_at,%s)
                WHERE bot=%s
            """, (event.last_error, bot))
        elif event.last_error > row["last_error_at"]:
            db.execute("""
                UPDATE telegram_receivers SET first_failure_at=COALESCE(first_failure_at,%s),last_error_at=%s
                WHERE bot=%s
            """, (event.last_error, event.last_error, bot))
    elif row["url"] == url and action in {"stopped", "fallback"}:
        failed = action == "fallback" and fallback_due(row, settings)
        db.execute("""
            UPDATE telegram_receivers SET url='',changed_at=now(),reason=%s,first_failure_at=NULL
            WHERE bot=%s
        """, ("webhook_unavailable" if failed else "polling_applied", bot))
        if failed and role["webhook_url"] == url and role["mode"] == "webhook":
            role["mode"] = "long_polling"
            changed = db.execute("""
                UPDATE settings SET value=%s,revision=revision+1 WHERE id RETURNING revision
            """, (Jsonb(saved),)).fetchone()
            db.execute("UPDATE setting_versions SET actor=%s WHERE revision=%s",
                       ("telegram:" + bot, changed["revision"]))


def admin_state(db, cfg):
    rows = {row["bot"]: row for row in db.execute(
        "SELECT bot,url,changed_at,reason FROM telegram_receivers"
    )}
    return {bot: {
        "mode": "webhook" if rows.get(bot, {}).get("url") else "long_polling",
        "active_url": rows.get(bot, {}).get("url", ""),
        "changed_at": rows.get(bot, {}).get("changed_at"),
        "reason": rows.get(bot, {}).get("reason"),
        "configured": cfg["telegram_ingress"][role],
    } for bot, role in ROLES.items()}
