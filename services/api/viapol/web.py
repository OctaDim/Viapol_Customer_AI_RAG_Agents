"""Public API for the self-contained widget and PWA."""
import asyncio
import json
import secrets
from datetime import datetime
from typing import Annotated, Literal, NamedTuple
from urllib.parse import urlsplit
from uuid import NAMESPACE_URL, UUID, uuid5

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    Header,
    HTTPException,
    Query,
    Request,
)
from pydantic import BaseModel, ConfigDict, Field, JsonValue, StrictBool
from starlette.responses import StreamingResponse

from . import (
    catalog_progress,
    dialogue,
    ingress,
    preferences,
    pricing,
    programs,
    reply_stream,
    routing,
    store,
)
from .delivery import CASE_NOT_EXPIRED, retention_parameters

router = APIRouter(prefix="/v1")
Channel = Literal["widget", "pwa"]


class Session(BaseModel):
    lang: Literal["ru", "en"] = "ru"
    channel: Channel = "pwa"


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str = Field(min_length=1, max_length=4000)
    lang: Literal["ru", "en"]
    separate_language: StrictBool = False
    operation: UUID
    case: int | None = Field(default=None, ge=1)
    context: str | None = Field(default=None, max_length=2048)


class BrowserAccess(NamedTuple):
    identity: str
    channel: Channel | None


class Receipt(BaseModel):
    accepted: bool


class CurrentCase(BaseModel):
    case: int = Field(gt=0)


class AcceptedMessage(Receipt, CurrentCase):
    pass


class CreatedSession(CurrentCase):
    token: str


class PublicMessage(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)

    id: int = Field(gt=0)
    case: int = Field(gt=0)
    kind: Literal["message"] = "message"
    author: Literal["tourist", "ai", "staff", "admin", "system"]
    body: str
    created_at: datetime


class Notice(CurrentCase):
    id: int = Field(gt=0)


class ConversationMode(BaseModel):
    mode: Literal["ai", "waiting", "human", "closed"]


class Progress(BaseModel):
    phase: Literal["idle", "queued", "delayed", "working", "searching", "saved_schedule", "responding",
                   "checking", "checking_program", "checking_catalog", "checking_privacy", "checking_answer",
                   "still_checking",
                   "forwarding", "forwarded", "forward_delay", "forward_unknown"]
    operation: str | None
    request: int | None


class ReplyDraft(BaseModel):
    id: str
    text: str


class BrowserSettings(BaseModel):
    pending_message_ttl_hours: int = Field(gt=0)
    show_website_link: bool


class PublicAction(BaseModel):
    action: str
    text: str


class InterfaceLanguage(CurrentCase):
    model_config = ConfigDict(strict=True, extra="forbid")
    lang: Literal["ru", "en"]


class History(CurrentCase):
    selection_lang: Literal["ru", "en"]
    lang: Literal["ru", "en"]
    mode: str
    settings: BrowserSettings
    messages: list[PublicMessage]
    progress: Progress
    draft: ReplyDraft | None
    options: list[dict[str, JsonValue]]
    actions: list[PublicAction]


def session_key(authorization: Annotated[str, Header()] = "",
                x_viapol_channel: Annotated[Channel | None, Header()] = None):
    prefix, _, token = authorization.partition(" ")
    if prefix.lower() != "bearer" or not 1 <= len(token) <= 128:
        raise HTTPException(401)
    return BrowserAccess(store.digest(token), x_viapol_channel)


BrowserKey = Annotated[BrowserAccess, Depends(session_key)]
Cursor = Annotated[int, Query(ge=0)]


def case_for(db, key, number=None, lock=False):
    retention = retention_parameters(store.config(db))
    session = db.execute("SELECT channel FROM web_sessions WHERE identity=%s", (key.identity,)).fetchone()
    if not session or (key.channel and key.channel != session["channel"]):
        raise HTTPException(401)
    scope = (session["channel"], key.identity)
    if number is None:
        row = db.execute(f"""
            SELECT c.* FROM cases c LEFT JOIN channels h ON h.kind='web' AND h.identity=c.origin_identity AND h.case_id=c.id
            WHERE c.origin_channel=%s AND c.origin_identity=%s AND ({CASE_NOT_EXPIRED})
            ORDER BY (h.case_id IS NOT NULL) DESC,c.last_tourist DESC,c.id DESC LIMIT 1
        """ + (" FOR UPDATE OF c" if lock else ""), (*scope, *retention)).fetchone()
        if row:
            return row
        raise HTTPException(410)
    row = db.execute(f"""
        SELECT c.*,({CASE_NOT_EXPIRED}) AS live FROM cases c
        WHERE c.origin_channel=%s AND c.origin_identity=%s AND c.id=%s
    """ + (" FOR UPDATE OF c" if lock else ""), (*retention, *scope, number)).fetchone()
    if row is None:
        raise HTTPException(403)
    if not row["live"]:
        raise HTTPException(410)
    return row


@router.post("/sessions", response_model=CreatedSession)
def new_session(body: Session):
    token = secrets.token_urlsafe(32)
    identity = store.digest(token)
    with store.connect() as db:
        db.execute("INSERT INTO web_sessions VALUES (%s,%s)", (identity, body.channel))
        case = store.channel_case(db, "web", identity, body.lang)
        db.execute("INSERT INTO memberships VALUES ('web',%s,%s)", (identity, case["id"]))
    return {"token": token, "case": case["id"]}


def known_program_context(db, context):
    if not context:
        return None
    try:
        url = urlsplit(context)
        if (url.scheme != "https" or url.hostname not in {"viapol.by", "www.viapol.by"}
                or url.port not in (None, 443) or url.username or url.password):
            return None
    except ValueError:
        return None
    path = url.path
    if not path or path == "/":
        return None
    # Only a published row can establish program context. Never fetch a parent URL.
    result = db.execute("""
        SELECT DISTINCT row->>'title' AS title, row->>'route' AS route
        FROM snapshots s CROSS JOIN LATERAL jsonb_array_elements(s.rows) row
        WHERE split_part(split_part(row->>'url','?',1),'#',1) IN (%s,%s)
        LIMIT 2
    """, ("https://viapol.by" + path, "https://www.viapol.by" + path)).fetchall()
    return result[0] if len(result) == 1 else None


def language_operation(key: BrowserAccess, case_id: int) -> UUID:
    # A single case-scoped receipt marks the move from legacy message-based switches.
    return uuid5(NAMESPACE_URL, f"/v1/language/{key.identity}/{case_id}")


@router.post("/language", response_model=InterfaceLanguage)
def language(body: InterfaceLanguage, key: BrowserKey):
    with store.connect() as db:
        case = case_for(db, key, body.case, lock=True)
        db.execute("""
            INSERT INTO web_operations VALUES (%s,%s,%s)
            ON CONFLICT (case_id,operation) DO NOTHING
        """, (body.case, language_operation(key, body.case), store.digest(body.model_dump_json())))
        if body.lang != case["lang"]:
            db.execute("UPDATE cases SET lang=%s WHERE id=%s", (body.lang, case["id"]))
    return body


def digest_input(body):
    # Keep the old payload (including the retired manual-mode slot) for legacy retries.
    payload = [body.text, body.lang, body.context, None]
    if body.separate_language:
        payload.append(True)
    return store.digest(json.dumps(payload, ensure_ascii=False))


@router.post("/messages", response_model=AcceptedMessage)
def send(body: Input, background: BackgroundTasks, key: BrowserKey):
    if not body.text.strip():
        raise HTTPException(422)
    with store.connect() as db:
        case = case_for(db, key, body.case, lock=True)
        case_id = case["id"]
        switch = language_operation(key, case_id)
        if body.operation == switch:
            raise HTTPException(409, "Reserved operation")
        fingerprint = digest_input(body)
        new = db.execute("""
            INSERT INTO web_operations VALUES (%s,%s,%s)
            ON CONFLICT DO NOTHING RETURNING operation
        """, (case_id, body.operation, fingerprint)).fetchone()
        if not new:
            old = db.execute("SELECT fingerprint FROM web_operations WHERE case_id=%s AND operation=%s",
                             (case_id, body.operation)).fetchone()
            if old["fingerprint"] != fingerprint:
                raise HTTPException(409, "Operation already has another payload")
        else:
            hint = routing.language_hint(body.text.strip())
            # A pre-upgrade tab sends its UI choice alongside text. Once the switch
            # endpoint has been used, even delayed legacy messages cannot undo it.
            if not body.separate_language and not hint and body.lang != case["lang"] and not db.execute(
                "SELECT 1 FROM web_operations WHERE case_id=%s AND operation=%s", (case_id, switch)
            ).fetchone():
                db.execute("UPDATE cases SET lang=%s WHERE id=%s", (body.lang, case_id))
                case["lang"] = body.lang
            context = known_program_context(db, body.context) if not hint and case["origin_channel"] == "widget" else None
            ingress.accept_web(db, case, body.text.strip(), case["lang"], context,
                               operation=body.operation, identity=key.identity)
    if new:
        background.add_task(ingress.run_case, case_id)
    return {"accepted": True, "case": case_id}


@router.get("/messages/{operation}", response_model=Receipt)
def message_status(operation: UUID, key: BrowserKey, case: int | None = None):
    with store.connect() as db:
        current = case_for(db, key, case)
        if operation == language_operation(key, current["id"]):
            return {"accepted": False}
        accepted = db.execute("SELECT 1 FROM web_operations WHERE case_id=%s AND operation=%s",
                              (current["id"], operation)).fetchone()
    return {"accepted": bool(accepted)}


def history(db, case, after, key, cfg):
    scope, params = routing.message_scope_filter("web", key.identity, cfg)
    rows = db.execute(f"""
        SELECT m.id, m.case_id AS case, m.author, m.body, m.created_at FROM messages m
        WHERE m.case_id=%s AND m.public AND m.id>%s AND {scope} ORDER BY m.id
    """, (case["id"], after, *params)).fetchall()
    return [PublicMessage.model_validate(routing.visible_message(row, case["lang"]), strict=True).model_dump(mode="json")
            for row in rows]


def settings(cfg):
    return {
        "pending_message_ttl_hours": cfg["conversation"]["pending_message_ttl_hours"],
        "show_website_link": cfg["catalog"]["show_website_link"],
    }


def cards(state, show_website, lang="ru"):
    result = [{k: card[k] for k in ("key", "title", "route", "date", "seats", "photo",
                                "cached", "checked", "duration_days", "duration_minutes", "end_time", "departure_city", "start_time", "url", "cost_estimate",
                                "party_availability", "advantages", "after_cards") if k in card}
            | {"start_time": programs.start_time(card), "seats": programs.availability(card.get("seats"), lang), "website_enabled": show_website, "price": pricing.visible_price(card, lang)}
            for card in state.get("options", [])]
    for card in result:
        if "advantages" in card:
            card["advantages"] = list(dict.fromkeys(filter(preferences.passes_public_text_filter, card["advantages"])))
    return result


@router.get("/history", response_model=History)
def get_history(key: BrowserKey, after: Cursor = 0, case: int | None = None):
    with store.connect() as db:
        db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        row = case_for(db, key, case)
        config = store.config(db)
        cfg = settings(config)
        state = row["state"]
        actions = [action for action in state.get("actions", [])
                   if not dialogue.legacy_manual_action(action["action"]) and not action["action"].startswith("keep:")]
        selection_lang = state.get("selection_lang", row["lang"])
        return {"case": row["id"], "lang": row["lang"], "mode": row["mode"], "selection_lang": selection_lang,
                "settings": cfg,
                "messages": history(db, row, after, key, config),
                "progress": catalog_progress.current(db, row["id"]),
                "draft": reply_stream.current(db, row["id"]),
                "options": cards(state, cfg["show_website_link"], selection_lang),
                "actions": routing.localized_actions(actions, row["lang"])}


def stream_batch(key, case, after, notice_after, *, include_mode=False):
    with store.connect() as db:
        db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        row = case_for(db, key, case)
        config = store.config(db)
        rows = history(db, row, after, key, config)
        scope, scope_params = routing.message_scope_filter("web", key.identity, config)
        notices = []
        if row["origin_channel"] == "pwa":
            notices = db.execute(f"""
                SELECT m.id, m.case_id AS case FROM messages m JOIN cases c ON c.id=m.case_id
                WHERE c.origin_channel='pwa' AND c.origin_identity=%s AND m.case_id<>%s AND m.public
                    AND m.author IN ('staff','admin') AND m.id>%s
                    AND ({CASE_NOT_EXPIRED}) AND {scope} ORDER BY m.id
            """, (key.identity, case, notice_after, *retention_parameters(config), *scope_params)).fetchall()
        progress = Progress.model_validate(catalog_progress.current(db, case), strict=True).model_dump()
        raw_draft = reply_stream.current(db, case)
        draft = None if raw_draft is None else ReplyDraft.model_validate(raw_draft, strict=True).model_dump()
    batch = rows, [Notice.model_validate(notice, strict=True).model_dump() for notice in notices], progress, draft
    return (*batch, ConversationMode(mode=row["mode"]).model_dump()) if include_mode else batch


def event(data, event_name=None, identifier=None):
    chunks = []
    if identifier is not None:
        chunks.append(f"id: {identifier}")
    if event_name is not None:
        chunks.append(f"event: {event_name}")
    chunks.append("data: " + json.dumps(data, ensure_ascii=False, default=str))
    return "\n".join(chunks) + "\n\n"


@router.get("/events")
async def events(request: Request, key: BrowserKey, after: Cursor = 0, notice_after: Cursor = 0,
                 case: int | None = None, last_event_id: Annotated[int | None, Header(ge=0)] = None):
    def open_stream():
        with store.connect() as db:
            return case_for(db, key, case)["id"], store.config(db)["transport"]["web_poll_seconds"]

    case_id, poll_seconds = await asyncio.to_thread(open_stream)
    cursor = max(after, last_event_id or 0)
    async def generate():
        nonlocal cursor, notice_after
        previous = None
        previous_mode = None
        previous_draft = None
        initial = True
        while not await request.is_disconnected():
            try:
                rows, notices, progress, draft, mode = await asyncio.to_thread(
                    stream_batch, key, case_id, cursor, notice_after, include_mode=True)
            except HTTPException:
                yield event({"case": case_id}, "expired")
                return
            if mode != previous_mode:
                yield event(mode, "mode")
                previous_mode = mode
            if previous_draft and (draft is None or draft["id"] != previous_draft["id"]):
                yield event(None, "draft")
                previous_draft = None
            if progress != previous:
                yield event(progress, "progress")
                previous = progress
            for row in rows:
                cursor = row["id"]
                yield event(row, identifier=cursor)
            for notice in notices:
                notice_after = notice["id"]
                yield event(notice, "notice")
            if initial or draft != previous_draft:
                yield event(draft, "draft")
                previous_draft = draft
                initial = False
            if not rows and not notices:
                yield ": keepalive\n\n"
            await asyncio.sleep(min(poll_seconds, 0.25) if progress["phase"] not in ("idle", "forwarded", "forward_unknown", "forward_delay") else poll_seconds)

    return StreamingResponse(generate(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@router.get("/cases", response_model=list[int])
def cases(key: BrowserKey):
    with store.connect() as db:
        current = case_for(db, key)
        return [row["id"] for row in db.execute(f"""
            SELECT c.id FROM cases c WHERE c.origin_identity=%s AND c.origin_channel=%s
                AND ({CASE_NOT_EXPIRED}) ORDER BY c.id
        """, (key.identity, current["origin_channel"], *retention_parameters(store.config(db))))]


@router.post("/cases/{number}", response_model=CurrentCase)
def switch(number: int, key: BrowserKey):
    with store.connect() as db:
        case_for(db, key, number)
        db.execute("""
            INSERT INTO channels(kind,identity,case_id) VALUES ('web',%s,%s)
            ON CONFLICT (kind,identity) DO UPDATE SET case_id=excluded.case_id
        """, (key.identity,number))
    return {"case": number}
