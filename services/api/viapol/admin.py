"""Configuration, case review and Airflow operations for authorized staff."""
import json
import os
import re
import secrets
from datetime import date

import httpx
import tomli_w
from fastapi import APIRouter, BackgroundTasks, Depends, Header, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from psycopg.errors import UniqueViolation
from psycopg.types.json import Jsonb
from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    ValidationError,
)

from . import (
    admin_sessions,
    admin_settings,
    diagnostic_statistics,
    diagnostics,
    routing,
    staff_access,
    store,
    telegram_receivers,
)
from .delivery import CASE_NOT_EXPIRED, retention_parameters

router = APIRouter(prefix="/admin")
basic_credentials = Depends(HTTPBasic(auto_error=False))
ACCOUNT_COLUMNS = (
    "id,login,display_name,telegram_chat,role,enabled,deleted,can_replace,can_restore,"
    "created_at,updated_at,enabled_at,disabled_at,deleted_at"
)
ADMIN_ROLES = {"super", "admin"}
ACTIVE_DAG_STATES = ("queued", "running")
JOB_NAME = re.compile(r"viapol_[a-z_]+")


def admin(request: Request, credentials: HTTPBasicCredentials | None = basic_credentials):
    token = request.cookies.get(admin_sessions.COOKIE)
    modifies = request.method not in {"GET", "HEAD", "OPTIONS"}
    if token:
        if modifies:
            admin_sessions.require_csrf(request, token)
        with store.connect() as db:
            return admin_sessions.from_cookie(db, token)
    if credentials:
        if modifies and ("Origin" in request.headers or "Sec-Fetch-Site" in request.headers):
            admin_sessions.require_origin(request)
        account, _, _ = admin_sessions.credentials(
            request, credentials.username, credentials.password, create_session=False,
        )
        return account
    raise HTTPException(401, "Войдите в панель", headers=admin_sessions.ERROR_HEADERS)


admin_required = Depends(admin)


def superadmin(account=admin_required):
    if account["role"] != "super":
        raise HTTPException(403)
    return account


superadmin_required = Depends(superadmin)


def current_account(db, account, *, require_super=False):
    row = db.execute("SELECT * FROM accounts WHERE id=%s AND enabled AND NOT deleted FOR SHARE",
                     (account["id"],)).fetchone()
    if not row or row["role"] not in ADMIN_ROLES or (require_super and row["role"] != "super"):
        raise HTTPException(403)
    if account.get("session_hash") and not db.execute("""
        SELECT 1 FROM admin_sessions
        WHERE token_hash=%s AND account_id=%s AND expires_at>now()
    """, (account["session_hash"], account["id"])).fetchone():
        raise HTTPException(401, "Срок сеанса истёк")
    return row


class Change(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str = ""
    revision: int
    replace: bool = False
    patch: dict | None = None
    delete_exception: str | None = None
    restore_revision: int | None = None


class Confirm(Change):
    preview: str
    password: SecretStr


def make_candidate(db, body, row):
    if sum(bool(x) for x in [body.text, body.patch is not None, body.delete_exception, body.restore_revision]) > 1:
        raise HTTPException(422, "Выберите одно действие")
    if body.restore_revision is not None:
        old = db.execute("SELECT snapshot FROM setting_versions WHERE revision=%s",
                         (body.restore_revision,)).fetchone()
        if not old:
            raise HTTPException(404, "Версия настроек не найдена")
        incoming = {k: v for k, v in row["value"].items() if k not in admin_settings.REVISABLE}
        defaults = store.local_defaults(include_local=False)
        archived = {k: v for k, v in store.remove_retired_settings(old["snapshot"]).items()
                    if k in admin_settings.REVISABLE}
        incoming.update(store.fill_missing(archived, {k: v for k, v in defaults.items() if k in admin_settings.REVISABLE}))
        replace = True
    elif body.delete_exception:
        try:
            items = dict(row["value"]["work_calendar"]["exceptions"])
            del items[body.delete_exception]
        except KeyError:
            raise HTTPException(404, "Исключение календаря не найдено") from None
        incoming = {**row["value"], "work_calendar": {**row["value"]["work_calendar"], "exceptions": items}}
        replace = True
    elif body.patch is not None:
        incoming, replace = body.patch, body.replace
    else:
        try:
            incoming, replace = admin_settings.read_toml(body.text), body.replace
        except ValueError as error:
            raise HTTPException(422, str(error)) from None
    full, conflicts = admin_settings.validate(incoming, row["value"], replace=replace)
    entered = incoming if body.restore_revision is None and not body.delete_exception else None
    changes = admin_settings.differences(row["value"], full, entered)
    rejected = {item["key"] for item in conflicts}
    return full, [item for item in changes if item["key"] not in rejected] + conflicts, bool(conflicts)


def permission(account, body):
    if account["role"] == "super":
        return True
    if body.restore_revision is not None:
        return account["can_restore"]
    if body.replace:
        return account["can_replace"]
    return True


def save_preview(db, account, revision, signature):
    raw = secrets.token_urlsafe(32)
    db.execute("""
        INSERT INTO setting_previews(account_id,token_hash,revision,requested_change)
        VALUES (%s,%s,%s,%s) ON CONFLICT (account_id) DO UPDATE
        SET token_hash=EXCLUDED.token_hash,revision=EXCLUDED.revision,requested_change=EXCLUDED.requested_change
    """, (account["id"], store.digest(raw), revision, signature))
    return raw


def change(body, account, apply=False):
    stale = None
    with store.connect() as db:
        actor = current_account(db, account)
        row = db.execute("SELECT * FROM settings WHERE id FOR UPDATE").fetchone()
        full, changes, conflict = make_candidate(db, body, row)
        signature = store.digest(json.dumps(body.model_dump(exclude={"password", "preview", "revision"}),
                                            sort_keys=True, ensure_ascii=False, default=str))
        allowed = permission(actor, body)
        result = {"changes": changes, "revision": row["revision"], "can_apply": allowed and not conflict,
                  "mode": "restore" if body.restore_revision else "replace" if body.replace else "merge"}
        if not apply or body.revision != row["revision"]:
            if result["can_apply"]:
                result["preview"] = save_preview(db, actor, row["revision"], signature)
            if not apply:
                return result
            stale = result
        else:
            if not allowed:
                raise HTTPException(403, "Недостаточно прав для применения")
            if conflict:
                raise HTTPException(422, result)
            if not isinstance(body, Confirm) or not store.password_ok(body.password.get_secret_value(), actor["password"]):
                raise HTTPException(403, "Пароль не подтверждён")
            saved = db.execute("""
                DELETE FROM setting_previews WHERE account_id=%s AND token_hash=%s
                  AND revision=%s AND requested_change=%s RETURNING account_id
            """, (actor["id"], store.digest(body.preview), body.revision, signature)).fetchone()
            if not saved:
                raise HTTPException(409, "Предпросмотр устарел. Сравните изменения заново")
            changed = [item for item in changes if item["action"] != "same"]
            if full != row["value"]:
                store.sync_staff(db, full)
                revision = db.execute(
                    "UPDATE settings SET value=%s,revision=revision+1 WHERE id RETURNING revision", (Jsonb(full),)
                ).fetchone()["revision"]
                db.execute("UPDATE setting_versions SET actor=%s,changes=%s,restored_from=%s WHERE revision=%s",
                           (actor["login"], Jsonb(changed), body.restore_revision, revision))
                result["revision"] = revision
            result["changed"] = bool(changed)
            return result
    raise HTTPException(409, stale)


class Login(BaseModel):
    login: str = Field(min_length=1)
    password: SecretStr = Field(min_length=1)


@router.post("/session")
def sign_in(body: Login, request: Request):
    admin_sessions.require_origin(request)
    account, token, lifetime = admin_sessions.credentials(
        request, body.login, body.password.get_secret_value(), create_session=True,
    )
    response = JSONResponse({"login": account["login"], "csrf": admin_sessions.csrf_token(token)},
                            headers=admin_sessions.ERROR_HEADERS)
    response.set_cookie(admin_sessions.COOKIE, token, max_age=lifetime, path="/admin",
                        httponly=True, samesite="strict", secure=request.url.scheme == "https")
    return response


@router.get("/session")
def read_session(request: Request, account=admin_required):
    token = request.cookies.get(admin_sessions.COOKIE)
    return JSONResponse({"login": account["login"], "csrf": admin_sessions.csrf_token(token) if token else None},
                        headers=admin_sessions.ERROR_HEADERS)


@router.delete("/session")
def sign_out(request: Request, account=admin_required):
    token = request.cookies.get(admin_sessions.COOKIE)
    if token:
        with store.connect() as db:
            db.execute("DELETE FROM admin_sessions WHERE token_hash=%s", (store.digest(token),))
    response = Response(status_code=204, headers=admin_sessions.ERROR_HEADERS)
    response.delete_cookie(admin_sessions.COOKIE, path="/admin", httponly=True, samesite="strict")
    return response


@router.get("/")
def page():
    return FileResponse(store.ROOT / "admin/index.html", headers={"Cache-Control": "no-store"})


@router.get("/assets/{asset}")
def assets(asset: str):
    if asset not in {"panel.js", "panel.css"}:
        raise HTTPException(404)
    return FileResponse(store.ROOT / "admin" / asset)


@router.get("/config")
def config(account=admin_required):
    with store.connect() as db:
        row = db.execute("SELECT value,revision FROM settings WHERE id").fetchone()
    values = admin_settings.public_tree(row["value"])
    return {"toml": tomli_w.dumps(values), "values": values, "revision": row["revision"],
            **{key: account[key] for key in ("role", "login", "can_replace", "can_restore")}}


@router.get("/telegram")
def telegram_status(account=admin_required):
    with store.connect() as db:
        return admin_settings.public_tree(telegram_receivers.admin_state(db, store.config(db)))


@router.post("/knowledge/probe")
def probe_knowledge(account=admin_required):
    from . import source_mcp
    from .knowledge import search

    with store.connect() as db:
        cfg = store.config(db)
    settings = cfg['knowledge_base']
    if not settings['enabled']:
        return {'enabled':False}
    query, reference = settings['recovery_probe_query'], settings['recovery_probe_document_id']
    if not query or not reference:
        raise HTTPException(422, 'Укажите контрольный запрос и проверяемый документ')
    try:
        if source_mcp.enabled():
            import asyncio

            from . import domain_mcp

            timeout = cfg["timeouts"]["knowledge_base_request_timeout_seconds"] + cfg["transport"]["request_timeout_seconds"]
            result = asyncio.run(domain_mcp.call_tool("probe_knowledge", {}, {"probe_knowledge"}, timeout))
            matches = result.matching_fragments
        else:
            fragments = search(cfg, {"question": query})
            matches = sum(row["document_id"] == reference and bool(row["title"] and row["text"]) for row in fragments)
    except (httpx.HTTPError, ValueError, KeyError, TypeError, ExceptionGroup):
        raise HTTPException(502, "Контрольный запрос к базе знаний завершился ошибкой") from None
    if not matches:
        raise HTTPException(502, "Источник не вернул проверяемый фрагмент")
    return {"enabled": True, "matching_fragments": matches}


@router.get("/export")
def export(account=admin_required):
    with store.connect() as db:
        content = tomli_w.dumps(admin_settings.public_tree(store.config(db)))
    return Response(content, media_type="application/toml",
                    headers={"Content-Disposition": 'attachment; filename="settings.toml"', "Cache-Control": "no-store"})


@router.post("/preview")
def preview(body: Change, account=admin_required):
    return change(body, account)


@router.post("/apply")
def apply(body: Confirm, account=admin_required):
    return change(body, account, True)


@router.get("/settings-history")
def settings_history(account=admin_required):
    with store.connect() as db:
        return db.execute("""
            SELECT revision,actor,created_at,changes,restored_from
            FROM setting_versions ORDER BY revision DESC
        """).fetchall()


CASE_FILTER = """
    (c.admin_delivered_at IS NOT NULL OR EXISTS (SELECT 1 FROM transfers marked
       WHERE marked.case_id=c.id AND marked.delivery_alerted_at IS NOT NULL) OR EXISTS (SELECT FROM outbox o
       WHERE o.case_id=c.id AND o.bot='staff' AND o.method='sendMessage'
          AND o.status='sent' AND o.transfer IS NOT NULL AND o.target=ANY(%s::bigint[])))
"""


@router.get("/diagnostics", response_model=diagnostic_statistics.Statistics)
def assistant_statistics(start: date | None = None, end: date | None = None,
                         model: diagnostics.Model | None = None, stage: diagnostics.Stage | None = None,
                         account=admin_required):
    with store.connect() as db:
        current_account(db, account)
        try:
            return diagnostic_statistics.aggregate(db, store.config(db), start, end, stage, model)
        except (OverflowError, ValueError):
            raise HTTPException(422, "Не удалось получить показатели за этот период") from None


@router.get("/cases")
def cases(account=admin_required):
    with store.connect() as db:
        cfg = store.config(db)
        admins = staff_access.historical_administrator_chats(db, cfg)
        return db.execute("""
            SELECT c.id,c.lang,c.mode,c.owner,c.last_tourist,c.state->>'route' AS route,
                   t.outcome,t.answered,t.due_at,t.delivery_alerted_at
            FROM cases c LEFT JOIN LATERAL (
                SELECT outcome,answered,due_at,delivery_alerted_at FROM transfers
                WHERE case_id=c.id ORDER BY opened DESC,id DESC LIMIT 1
            ) t ON true WHERE """ + CASE_FILTER + f"""
              AND ({CASE_NOT_EXPIRED}) ORDER BY c.last_tourist DESC
        """, (admins, *retention_parameters(cfg))).fetchall()


def authorized_case(db, ident, account):
    current_account(db, account)
    cfg = store.config(db)
    case = db.execute(f"SELECT c.* FROM cases c WHERE c.id=%s AND {CASE_FILTER} AND ({CASE_NOT_EXPIRED})",
                      (ident, staff_access.historical_administrator_chats(db, cfg),
                       *retention_parameters(cfg))).fetchone()
    if case is None:
        raise HTTPException(404)
    return case


@router.get("/cases/{ident}/diagnostics", response_model=list[diagnostics.Detail])
def case_diagnostics(ident: int, account=admin_required):
    with store.connect() as db:
        authorized_case(db, ident, account)
        try:
            return list(diagnostics.details(db, ident))
        except (ValueError, TypeError, KeyError):
            raise HTTPException(500, "Invalid diagnostic history") from None


@router.get("/cases/{ident}")
def case_details(ident: int, account=admin_required):
    with store.connect() as db:
        case = authorized_case(db, ident, account)
        messages = db.execute("""
            SELECT author,body,public,actor,created_at FROM messages
            WHERE case_id=%s AND author!='draft' ORDER BY id
        """, (ident,)).fetchall()
        messages = [routing.visible_message(row, case["lang"]) for row in messages]
        transfers = db.execute("SELECT * FROM transfers WHERE case_id=%s ORDER BY opened,id", (ident,)).fetchall()
        transfers = [row | {"requested": routing.tourist_turn_text(row["requested"], case["lang"])}
                     for row in transfers]
        deliveries = db.execute("""
            SELECT target,status,opened,sent_at,first_failure,attempts,transfer FROM outbox
            WHERE case_id=%s AND bot='staff' AND method='sendMessage' AND transfer IS NOT NULL
            ORDER BY id
        """, (ident,)).fetchall()
        booked = db.execute(
            "SELECT 1 FROM bookings WHERE case_id=%s AND status!='cancelled'", (ident,),
        ).fetchone() is not None
        return {"case": case, "messages": messages, "transfers": transfers,
                "deliveries": deliveries, "booked": booked}


@router.get("/accounts")
def accounts(account=superadmin_required):
    with store.connect() as db:
        current_account(db, account, require_super=True)
        return db.execute(f"SELECT {ACCOUNT_COLUMNS} FROM accounts ORDER BY id").fetchall()


class AccountInput(BaseModel):
    login: str
    password: SecretStr
    display_name: str = ""


@router.post("/accounts")
def add_account(body: AccountInput, account=superadmin_required):
    login, password = body.login.strip(), body.password.get_secret_value()
    if not login or not password:
        raise HTTPException(422, "Укажите логин и пароль")
    encoded = store.password_hash(password)
    with store.connect() as db:
        current_account(db, account, require_super=True)
        row = db.execute(f"""
            INSERT INTO accounts(login,password,role,display_name) VALUES(%s,%s,'admin',%s)
            ON CONFLICT DO NOTHING RETURNING {ACCOUNT_COLUMNS}
        """, (login, encoded, body.display_name.strip())).fetchone()
        if not row:
            raise HTTPException(409, "Логин занят")
        return row


class AccountUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    display_name: str | None = None
    enabled: bool | None = None
    can_replace: bool | None = None
    can_restore: bool | None = None
    telegram_chat: int | None = Field(default=None, gt=0, lt=2**52)


def change_account(ident, body, account):
    patch = body.model_dump(exclude_unset=True)
    try:
        with store.connect() as db:
            current_account(db, account, require_super=True)
            target = db.execute("SELECT * FROM accounts WHERE id=%s AND NOT deleted FOR UPDATE", (ident,)).fetchone()
            if not target:
                raise HTTPException(404)
            if target["role"] == "super" and {"can_replace", "can_restore"} & patch.keys():
                raise HTTPException(422, "Эти разрешения применяются к обычным администраторам")
            updates, parameters = [], []
            for key, value in patch.items():
                if value is None and key != "telegram_chat":
                    raise HTTPException(422)
                if key == "display_name":
                    value = value.strip()
                if value == target[key]:
                    continue
                updates.append(f"{key}=%s")
                parameters.append(value)
                if key == "enabled":
                    updates.append("enabled_at=now()" if value else "disabled_at=now()")
            if not updates:
                return {name: target[name] for name in ACCOUNT_COLUMNS.split(",")}
            saved = db.execute(f"""
                UPDATE accounts SET {','.join(updates)},updated_at=now()
                WHERE id=%s RETURNING {ACCOUNT_COLUMNS}
            """, (*parameters, ident)).fetchone()
            if not saved["enabled"]:
                admin_sessions.revoke(db, ident)
            if "telegram_chat" in patch and saved["telegram_chat"] is not None:
                staff_access.register_bound_staff(db)
            return saved
    except UniqueViolation:
        raise HTTPException(409, "Этот Telegram ID уже привязан") from None


@router.patch("/accounts/{ident}")
def update_account(ident: int, body: AccountUpdate, account=superadmin_required):
    return change_account(ident, body, account)


@router.delete("/accounts/{ident}")
def delete_account(ident: int, account=superadmin_required):
    if ident == account["id"]:
        raise HTTPException(403, "Удалить учётную запись может другой супер-администратор")
    with store.connect() as db:
        current_account(db, account, require_super=True)
        row = db.execute(f"""
            UPDATE accounts SET enabled=true,deleted=true,disabled_at=now(),deleted_at=now(),updated_at=now()
            WHERE id=%s AND NOT deleted RETURNING {ACCOUNT_COLUMNS}
        """, (ident,)).fetchone()
        if not row:
            raise HTTPException(404)
        admin_sessions.revoke(db, ident)
        return row


class TelegramBinding(BaseModel):
    telegram_chat: int | None = Field(gt=0, lt=2**52)


@router.post("/accounts/{ident}/telegram")
def bind_telegram(ident: int, body: TelegramBinding, account=superadmin_required):
    return change_account(ident, AccountUpdate(telegram_chat=body.telegram_chat), account)


def airflow_request(method, path, body=None, conflict_ok=False, *, missing_ok=False):
    with store.connect() as db:
        cfg = store.config(db)
    setup, password = cfg["airflow"], os.environ.get("VIAPOL_AIRFLOW_PASSWORD")
    if not password:
        raise HTTPException(503, "Реквизиты Airflow не настроены")
    try:
        with httpx.Client(base_url=setup["url"], timeout=cfg["timeouts"]["airflow_api_seconds"]) as client:
            credentials = {"username": setup["user"], "password": password}
            token = client.post("/auth/token", json=credentials).raise_for_status().json()["access_token"]
            result = client.request(method, "/api/v2/" + path,
                                    headers={"Authorization": "Bearer " + token}, json=body)
            if (conflict_ok and result.status_code == 409) or (missing_ok and result.status_code == 404):
                return None
            if result.status_code == 404:
                raise HTTPException(404, "Задание Airflow не найдено")
            return result.raise_for_status().json()
    except (httpx.HTTPError, ValueError, KeyError):
        raise HTTPException(503, "Airflow недоступен") from None


class AirflowRun(BaseModel):
    dag_run_id: str = Field(min_length=1)
    state: str


class AirflowRuns(BaseModel):
    dag_runs: list[AirflowRun]


class AirflowDAG(BaseModel):
    dag_id: str
    is_paused: bool


class AirflowDAGs(BaseModel):
    dags: list[AirflowDAG]
    total_entries: int | None = Field(default=None, ge=0)


class AirflowJobStatus(BaseModel):
    name: str
    paused: bool
    latest: str | None
    run_id: str | None
    checked_at: AwareDatetime
    airflow_url: str
    unavailable: bool = False


def observe_jobs():
    report, offset = [], 0
    while True:
        data = AirflowDAGs.model_validate(airflow_request("GET", f"dags?offset={offset}"))
        for dag in data.dags:
            name = dag.dag_id
            if not JOB_NAME.fullmatch(name):
                continue
            result = AirflowRuns.model_validate(
                airflow_request("GET", f"dags/{name}/dagRuns?limit=1&order_by=-start_date"),
            )
            run = next(iter(result.dag_runs), None)
            report.append((name, dag.is_paused, run.state if run else None, run.dag_run_id if run else None))
        offset += len(data.dags)
        if not data.dags or data.total_entries is None or offset >= data.total_entries:
            return report


@router.get("/jobs", response_model=list[AirflowJobStatus])
def jobs(account=admin_required):
    with store.connect() as db:
        db.execute("SELECT pg_advisory_xact_lock(hashtextextended('airflow-status',0))")
        url = store.config(db)["airflow"]["url"]
        try:
            observed = observe_jobs()
        except (HTTPException, ValidationError):
            observed = None
        if observed is not None:
            db.execute("DELETE FROM airflow_job_status")
            with db.cursor() as cursor:
                cursor.executemany("INSERT INTO airflow_job_status VALUES (%s,%s,%s,%s,now())", observed)
        rows = db.execute("""
            SELECT dag AS name,paused,state AS latest,run_id,checked_at FROM airflow_job_status ORDER BY dag
        """).fetchall()
    if observed is None and not rows:
        raise HTTPException(503, "Airflow недоступен")
    return [AirflowJobStatus(**row, unavailable=observed is None, airflow_url=url) for row in rows]


@router.post("/jobs/{name}", response_model=AirflowRun)
def start_job(name: str, idempotency_key: str = Header(min_length=1), account=admin_required):
    if not JOB_NAME.fullmatch(name):
        raise HTTPException(422, "Некорректное имя задания")
    operation = store.digest(idempotency_key)
    run = "manual__viapol_" + operation
    path = f"dags/{name}/dagRuns"
    with store.connect() as db:
        current_account(db, account)
        db.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", ("manual-dag:" + name,))
        saved = db.execute("SELECT run_id FROM manual_dag_requests WHERE dag=%s AND operation=%s",
                           (name, operation)).fetchone()
        if saved:
            return AirflowRun.model_validate(airflow_request("GET", path + "/" + saved["run_id"]))
        # Recover the same run if Airflow accepted a request but our connection
        # closed before its response or PostgreSQL commit.
        result = airflow_request("GET", path + "/" + run, missing_ok=True)
        if result is None:
            active = "&".join("state=" + state for state in ACTIVE_DAG_STATES)
            data = AirflowRuns.model_validate(airflow_request("GET", f"{path}?{active}&limit=1"))
            result = next(iter(data.dag_runs), None)
        if result is None:
            result = airflow_request("POST", path, {"dag_run_id": run, "logical_date": None}, True)
            if result is None:
                result = airflow_request("GET", path + "/" + run)
        run_status = AirflowRun.model_validate(result)
        db.execute("INSERT INTO manual_dag_requests VALUES (%s,%s,%s)", (name, operation, run_status.dag_run_id))
        return run_status


@router.get("/event-failures")
def event_failures(account=admin_required):
    with store.connect() as db:
        return db.execute("""
            SELECT DISTINCT ON (bot,seq) id,bot,seq,opened,actor,completed FROM failures
            ORDER BY bot,seq,id DESC
        """).fetchall()


@router.post("/event-failures/{ident}/retry")
def restart_failed(ident: int, background: BackgroundTasks, account=admin_required):
    from . import failure_cycles, ingress
    with store.connect() as db:
        target = failure_cycles.restart(db, ident, login=account["login"])
    if target:
        background.add_task(ingress.run_stream, *target)
    return {"accepted": bool(target)}
