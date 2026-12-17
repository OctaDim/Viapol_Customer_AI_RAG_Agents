"""Local administrative commands for initializing and recovering the API."""
import argparse
import asyncio
import getpass
import os
from importlib.util import find_spec
from pathlib import Path

from alembic.script import ScriptDirectory
from fastapi import HTTPException

from . import admin_sessions, store
from .admin import Change, Confirm, airflow_request, change
from .installation import IdentityError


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


def check():
    expected = ScriptDirectory(str(store.ROOT / "migrations")).get_current_head()
    with store.connect() as db:
        marker = store.require_installation(db)
        versions = [row["version_num"] for row in db.execute("SELECT version_num FROM alembic_version")]
        settings = db.execute("SELECT revision FROM settings WHERE id").fetchone()
        admin = db.execute("SELECT 1 FROM accounts WHERE role='super' LIMIT 1").fetchone()
    if versions != [expected] or settings is None or admin is None or (marker and not marker["initialized"]):
        raise SystemExit("Схема, настройки или первая учётная запись не готовы")
    if not all(find_spec(name) for name in ("ru_core_news_sm", "en_core_web_sm")):
        raise SystemExit("Отсутствуют модели обезличивания RU или EN")
    print(f"Alembic {expected} · настройки {settings['revision']} · модели RU и EN установлены")


def check_airflow():
    expected = {"viapol_" + name for name in (
        "catalog", "programs", "health_check", "retention", "inactivity", "escalations",
        "knowledge_recovery", "recover_events", "invitation_reminders",
        "backup_application", "backup_metadata",
    )}
    try:
        registered = {dag["dag_id"] for dag in airflow_request("GET", "dags?limit=100")["dags"]}
    except (HTTPException, KeyError, TypeError):
        raise SystemExit("Нет подтверждения от API Airflow") from None
    if missing := expected - registered:
        raise SystemExit("Airflow ещё не зарегистрировал задания " + ", ".join(sorted(missing)))
    print(f"Airflow · зарегистрировано {len(expected)} заданий Виаполя")


def refresh_catalog():
    from .source_mcp import enabled

    if enabled():
        from .domain_mcp import call_tool
        from .jobs import claim_scheduled_run

        with store.connect() as db:
            store.require_installation(db)
            cfg = store.config(db)
            sources = set(cfg["source"].values())
            if not claim_scheduled_run(db, "catalog", cfg):
                saved = db.execute("SELECT count(*) AS n FROM snapshots WHERE source=ANY(%s)",
                                   (list(sources),)).fetchone()["n"]
                if saved != len(sources):
                    raise SystemExit(f"Каталог MCP · сохранено источников {saved} из {len(sources)}")
                print("Каталог MCP · сохранённые сведения доступны до следующей плановой проверки")
                return
            timeout = cfg["timeouts"]["viapol_website_seconds"] * (len(sources) + 1)
            try:
                result = asyncio.run(call_tool("read_catalog", {}, {"read_catalog"}, timeout))
            except (ValueError, ExceptionGroup):
                raise SystemExit("Предметный MCP не подтвердил состояние каталога") from None
        fresh = len(sources.intersection(result.complete_sources))
        saved = sum(row.cached for row in result.rows)
        print(f"Каталог MCP · свежих источников {fresh} из {len(sources)} · сохранённых выездов {saved}")
        if fresh != len(sources):
            raise SystemExit("Каталог обновлён с ограничениями" if result.rows else "Каталог недоступен")
        return

    from .jobs import run

    with store.connect() as db:
        store.require_installation(db)
        sources = set(store.config(db)["source"].values())
        run(db, "catalog", scheduled=True)
        checked = db.execute("""
            SELECT count(*) AS sources, min(checked) AS oldest FROM snapshots WHERE source=ANY(%s)
        """, (list(sources),)).fetchone()
    if checked["sources"] < len(sources):
        raise SystemExit(f"Каталог · сохранено источников {checked['sources']} из {len(sources)}")
    print(f"Каталог · источников {checked['sources']} · старшая отметка {checked['oldest']}")


def check_mcp(role):
    from viapol_mcp.protocol import discover, peer, session

    async def check_endpoint():
        with store.connect() as db:
            timeout = store.config(db)["timeouts"]["viapol_website_seconds"]
        port = 8110 if role == "domain" else 8111
        expected = {"read_catalog" if role == "domain" else "read_schedule", "read_program"}
        async with session(peer(role.upper(), port), timeout) as client:
            return expected <= {tool.name for tool in await discover(client)}

    try:
        ready = asyncio.run(check_endpoint())
    except (ValueError, ExceptionGroup):
        ready = False
    if not ready:
        raise SystemExit(f"MCP {role} · инициализация или обнаружение инструментов не подтверждены")
    print(f"MCP {role} · инициализация и обнаружение инструментов подтверждены")


def main(argv=None):
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("superadmin")
    commands.add_parser("init").add_argument("--adopt-existing", action="store_true")
    commands.add_parser("check")
    commands.add_parser("check-airflow")
    commands.add_parser("check-mcp").add_argument("role", choices=("domain", "source"))
    commands.add_parser("refresh-catalog")
    recovery = commands.add_parser("recovery").add_subparsers(dest="recovery_action", required=True)
    recovery.add_parser("status")
    prepare = recovery.add_parser("prepare")
    prepare.add_argument("--verified-admin", action="append", required=True)
    prepare.add_argument("--verified-staff-chat", action="append", type=int, default=[])
    delivery = recovery.add_parser("delivery")
    delivery.add_argument("command_id", type=int)
    delivery.add_argument("resolution", choices=("discard", "retry"))
    update = recovery.add_parser("update")
    update.add_argument("bot", choices=("public", "staff", "web"))
    update.add_argument("event")
    update.add_argument("resolution", choices=("discard", "retry"))
    recovery.add_parser("resume")
    imprt = commands.add_parser("config").add_subparsers(dest="action", required=True).add_parser("import")
    imprt.add_argument("file", type=Path)
    flags = imprt.add_mutually_exclusive_group(required=True)
    flags.add_argument("--preview", action="store_true")
    flags.add_argument("--apply", action="store_true")
    imprt.add_argument("--replace", action="store_true")
    args = parser.parse_args(argv)
    if args.command == "recovery":
        from .recovery import handle
        handle(args)
        return
    checks = {"check": check, "check-airflow": check_airflow, "refresh-catalog": refresh_catalog}
    if args.command in checks:
        checks[args.command]()
        return
    if args.command == "check-mcp":
        check_mcp(args.role)
        return
    store.setup(adopting=args.command == "init" and args.adopt_existing)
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
    os.environ.setdefault("VIAPOL_INSTALLATION_FILE", str(store.ROOT / "config/local/installation/identity.json"))
    try:
        main()
    except (IdentityError, store.InitialSettingsError) as error:
        raise SystemExit(str(error)) from None
