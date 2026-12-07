"""Local administrative commands for initializing and recovering the API."""
import argparse
import getpass
from pathlib import Path

from fastapi import HTTPException

from . import admin_sessions, store
from .admin import Change, Confirm, change


def needs_superadmin():
    with store.connect() as db:
        return db.execute("SELECT 1 FROM accounts WHERE role='super' LIMIT 1").fetchone() is None


def configure_superadmin(login, *, initial=False):
    password = getpass.getpass("Пароль: ")
    if not login or not password or password != getpass.getpass("Повторите пароль: "):
        raise SystemExit("Проверьте введённые данные")
    encoded = store.password_hash(password)
    with store.connect() as db:
        if initial:
            db.execute("SELECT pg_advisory_xact_lock(58291340)")
            if db.execute("SELECT 1 FROM accounts WHERE role='super' LIMIT 1").fetchone():
                return
        saved = db.execute("""
            INSERT INTO accounts(login,password,role) VALUES(%s,%s,'super')
            ON CONFLICT(login) DO UPDATE SET password=excluded.password,updated_at=now()
            WHERE accounts.role='super' RETURNING id
        """, (login, encoded)).fetchone()
        if not saved:
            raise SystemExit("Логин занят")
        admin_sessions.revoke(db, saved["id"])


def authenticate(login):
    with store.connect() as db:
        account = db.execute("SELECT * FROM accounts WHERE login=%s AND enabled AND NOT deleted", (login,)).fetchone()
        revision = db.execute("SELECT revision FROM settings").fetchone()["revision"]
    if not account or account["role"] not in {"super", "admin"} or not store.password_ok(
        getpass.getpass("Пароль: "), account["password"]
    ):
        raise SystemExit("Доступ закрыт")
    return account, revision


def print_preview(preview):
    for item in preview["changes"]:
        print(item["action"], item["key"], repr(item["old"]), "→", repr(item["new"]), item.get("reason", ""))


def import_config(args, login):
    account, revision = authenticate(login)
    body = Change(text=args.file.read_text(encoding="utf-8"), revision=revision, replace=args.replace)
    while True:
        try:
            preview = change(body, account)
        except HTTPException as error:
            raise SystemExit(str(error.detail)) from None
        print_preview(preview)
        if not args.apply:
            return
        if not preview["can_apply"]:
            raise SystemExit("Импорт заблокирован")
        if input("Применить? Y/n ").strip().lower() not in ("", "y"):
            return
        password = getpass.getpass("Повторите пароль: ")
        confirmation = Confirm(**dict(body.model_dump(), revision=preview["revision"]),
                               preview=preview["preview"], password=password)
        try:
            result = change(confirmation, account, True)
        except HTTPException as error:
            if error.status_code == 409 and isinstance(error.detail, dict):
                print("Настройки изменились. Проверьте обновлённое сравнение.")
                body.revision = error.detail["revision"]
                continue
            raise SystemExit(str(error.detail)) from None
        print("Версия настроек", result["revision"])
        return


def main(argv=None):
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("superadmin")
    commands.add_parser("init")
    imprt = commands.add_parser("config").add_subparsers(dest="action", required=True).add_parser("import")
    imprt.add_argument("file", type=Path)
    flags = imprt.add_mutually_exclusive_group(required=True)
    flags.add_argument("--preview", action="store_true")
    flags.add_argument("--apply", action="store_true")
    imprt.add_argument("--replace", action="store_true")
    args = parser.parse_args(argv)
    store.setup()
    if args.command == "init" and not needs_superadmin():
        return
    try:
        login = input("Логин: ").strip()
        if args.command in ("init", "superadmin"):
            configure_superadmin(login, initial=args.command == "init")
        else:
            import_config(args, login)
    except (EOFError, KeyboardInterrupt):
        raise SystemExit("Операция прервана") from None


if __name__ == "__main__":
    main()
