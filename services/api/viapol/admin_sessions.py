"""Server-side authentication for the administrative API and browser panel."""
from hmac import compare_digest
from secrets import token_urlsafe
from urllib.parse import urlsplit

from fastapi import HTTPException

from . import store

COOKIE = "viapol_admin"
ROLES = {"super", "admin"}
ACCOUNT_FIELDS = ("id", "role", "login", "can_replace", "can_restore")
ERROR_HEADERS = {"Cache-Control": "no-store"}


def view(account):
    return {key: account[key] for key in ACCOUNT_FIELDS}


def require_origin(request):
    url = urlsplit(str(request.url))
    if request.headers.get("Origin") != f"{url.scheme}://{url.netloc}":
        raise HTTPException(403, "Запрос должен поступить со страницы панели")


def csrf_token(token):
    return store.digest("admin-csrf:" + token)


def require_csrf(request, token):
    require_origin(request)
    provided = request.headers.get("X-CSRF-Token", "")
    if not provided.isascii() or not compare_digest(provided, csrf_token(token)):
        raise HTTPException(403, "Сеанс не подтвердил действие")


def revoke(db, account_id):
    db.execute("DELETE FROM admin_sessions WHERE account_id=%s", (account_id,))


def rejected():
    return HTTPException(401, "Проверьте логин и пароль", headers=ERROR_HEADERS)


def credentials(request, login, password, *, create_session):
    host = request.client.host if request.client else ""
    identity = store.digest(f"{host}\n{login}")
    with store.connect() as db:
        settings = store.config(db)["admin_session"]
        db.execute("DELETE FROM admin_login_attempts WHERE expires_at <= now()")
        attempt = db.execute("""
            INSERT INTO admin_login_attempts(identity,attempts,expires_at)
            VALUES (%s,1,now() + %s * interval '1 second')
            ON CONFLICT (identity) DO UPDATE
                SET attempts=admin_login_attempts.attempts+1
                WHERE admin_login_attempts.attempts < %s
            RETURNING attempts
        """, (identity, settings["login_window_seconds"], settings["max_login_attempts"])).fetchone()
        row = db.execute("""
            SELECT * FROM accounts
            WHERE login=%s AND enabled AND NOT deleted AND role IN ('admin','super')
        """, (login,)).fetchone()
    if not attempt:
        raise HTTPException(429, "Слишком много попыток входа", headers=ERROR_HEADERS)
    if not row or not store.password_ok(password, row["password"]):
        raise rejected()
    replacement = store.password_hash(password) if store.password_needs_rehash(row["password"]) else None
    token = token_urlsafe(32) if create_session else None
    lifetime = settings["lifetime_seconds"]
    with store.connect() as db:
        current = db.execute("SELECT * FROM accounts WHERE id=%s FOR UPDATE", (row["id"],)).fetchone()
        if (not current or not current["enabled"] or current["deleted"] or current["role"] not in ROLES
                or current["password"] != row["password"]):
            raise rejected()
        if replacement:
            db.execute("UPDATE accounts SET password=%s WHERE id=%s", (replacement, current["id"]))
        db.execute("DELETE FROM admin_login_attempts WHERE identity=%s", (identity,))
        if token:
            db.execute("DELETE FROM admin_sessions WHERE expires_at<=now()")
            db.execute("""
                INSERT INTO admin_sessions(token_hash,account_id,expires_at)
                VALUES (%s,%s,now() + %s * interval '1 second')
            """, (store.digest(token), current["id"], lifetime))
        return view(current), token, lifetime


def from_cookie(db, token):
    row = db.execute("""
        SELECT a.* FROM accounts a JOIN admin_sessions s ON s.account_id=a.id
        WHERE s.token_hash=%s AND s.expires_at>now() AND a.enabled AND NOT a.deleted
            AND a.role IN ('admin','super')
    """, (store.digest(token),)).fetchone()
    if not row:
        raise HTTPException(401, "Срок сеанса истёк", headers=ERROR_HEADERS)
    return view(row) | {"session_hash": store.digest(token)}
