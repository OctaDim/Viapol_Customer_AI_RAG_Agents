"""Public API for the self-contained widget and PWA."""
import asyncio
import json
import secrets
from datetime import datetime
from typing import Literal
from urllib.parse import urlsplit
from uuid import UUID

from fastapi import APIRouter, BackgroundTasks, Depends, Header, HTTPException, Query, Request
from pydantic import AwareDatetime, BaseModel, Field
from starlette.responses import StreamingResponse

from . import catalog_progress, combined_itinerary, dialogue, ingress, links, reply_stream, routing, store, web_receipts
from .delivery import CASE_NOT_EXPIRED, retention_parameters

router = APIRouter(prefix="/v1")
Channel = Literal["widget", "pwa"]
LinkChannel = Literal["widget", "pwa", "telegram"]


class Session(BaseModel):
    lang: Literal["ru", "en"] = "ru"
    channel: Channel = "pwa"


class Input(BaseModel):
    text: str = Field(min_length=1, max_length=4000)
    lang: Literal["ru", "en"]
    operation: UUID
    case: int | None = Field(default=None, ge=1)
    context: str | None = Field(default=None, max_length=2048)
    mode: Literal["manual", "ai"] | None = None


class LinkTarget(BaseModel):
    target: LinkChannel
    case: int | None = Field(default=None, ge=1)


class ClaimLink(BaseModel):
    target: Channel
    token: str = Field(min_length=1, max_length=256)


class Code(BaseModel):
    code: str = Field(min_length=1, max_length=64)


class Seen(BaseModel):
    case: int
    channel: Channel
    shown_at: AwareDatetime
    offset_minutes: int = Field(ge=-720, le=840)


def session_key(authorization: str = Header("")):
    prefix, _, token = authorization.partition(" ")
    if prefix.lower() != "bearer" or not 1 <= len(token) <= 128:
        raise HTTPException(401)
    return store.digest(token)


def case_for(db, key, number=None, lock=False):
    retention = retention_parameters(store.config(db))
    active = db.execute(f"""
        SELECT h.case_id, ({CASE_NOT_EXPIRED}) AS live FROM channels h JOIN cases c ON c.id=h.case_id
        WHERE h.kind='web' AND h.identity=%s
    """, (*retention, key)).fetchone()
    if not active or (number is None and not active["live"]):
        fallback = db.execute(f"""
            SELECT m.case_id FROM memberships m JOIN cases c ON c.id=m.case_id
            WHERE m.kind='web' AND m.identity=%s AND ({CASE_NOT_EXPIRED})
            ORDER BY c.last_tourist DESC, m.case_id DESC LIMIT 1
        """, (key, *retention)).fetchone()
        active = fallback or active
    if not active:
        raise HTTPException(401)
    case = active["case_id"] if number is None else number
    if case != active["case_id"]:
        accessible = db.execute(
            "SELECT 1 FROM memberships WHERE kind='web' AND identity=%s AND case_id=%s",
            (key, case),
        ).fetchone()
        if not accessible:
            raise HTTPException(403)
    row = db.execute(f"SELECT c.* FROM cases c WHERE c.id=%s AND ({CASE_NOT_EXPIRED})"
                     + (" FOR UPDATE" if lock else ""), (case, *retention)).fetchone()
    if not row:
        raise HTTPException(410)
    return row


@router.post("/sessions")
def new_session(body: Session):
    token = secrets.token_urlsafe(32)
    identity = store.digest(token)
    with store.connect() as db:
        case = store.channel_case(db, "web", identity, body.lang)
        db.execute("INSERT INTO web_sessions VALUES (%s,%s)", (identity, body.channel))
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


def digest_input(body):
    return store.digest(json.dumps([body.text, body.lang, body.context, body.mode], ensure_ascii=False))


@router.post("/messages")
def send(body: Input, background: BackgroundTasks, key=Depends(session_key)):
    if not body.text.strip():
        raise HTTPException(422)
    with store.connect() as db:
        case = case_for(db, key, body.case, lock=True)
        case_id = case["id"]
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
            context = known_program_context(db, body.context)
            ingress.accept_web(db, case, body.text.strip(), body.lang, context, body.mode,
                               operation=body.operation, identity=key)
    if new:
        background.add_task(ingress.run_case, case_id)
    return {"accepted": True, "case": case_id}


@router.get("/messages/{operation}")
def message_status(operation: UUID, case: int | None = None, key=Depends(session_key)):
    with store.connect() as db:
        current = case_for(db, key, case)
        accepted = db.execute("SELECT 1 FROM web_operations WHERE case_id=%s AND operation=%s",
                              (current["id"], operation)).fetchone()
    return {"accepted": bool(accepted)}


def history(db, case, after, key, cfg):
    scope, params = routing.message_scope_filter("web", key, cfg)
    rows = db.execute(f"""
        SELECT m.id, m.author, m.body, m.created_at FROM messages m
        WHERE m.case_id=%s AND m.public AND m.id>%s AND {scope} ORDER BY m.id
    """, (case["id"], after, *params)).fetchall()
    return [routing.visible_message(row, case["lang"]) for row in rows]


def settings(cfg):
    return {
        "draft_ttl_hours": cfg["conversation"]["draft_ttl_hours"],
        "pending_message_ttl_hours": cfg["conversation"]["pending_message_ttl_hours"],
        "allow_mode_switch": False,
        "show_website_link": cfg["catalog"]["show_website_link"],
    }


def cards(state, show_website):
    return [{k: card[k] for k in ("key", "title", "route", "date", "seats", "price", "photo",
                                "cached", "checked", "duration_days", "start_time", "url", "cost_estimate",
                                "party_availability") if k in card}
            | {"website_enabled": show_website} for card in state.get("options", [])]


@router.get("/history")
def get_history(after: int = 0, case: int | None = None, key=Depends(session_key)):
    with store.connect() as db:
        db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        row = case_for(db, key, case)
        config = store.config(db)
        cfg = settings(config)
        authorize = routing.channel_case_authorizer(db, "web", key, config)
        trip = combined_itinerary.snapshot(db, row, authorize=authorize)
        state = routing.visible_itinerary_options(row["state"], trip)
        actions = [action for action in state.get("actions", []) if not dialogue.legacy_manual_action(action["action"])]
        if trip and (conflict := trip["departure_conflict"]):
            actions = dialogue.departure_conflict_actions(conflict["requested"], conflict["existing"])
        return {"case": row["id"], "lang": row["lang"], "mode": row["mode"],
                "manual": False, "settings": cfg,
                "messages": history(db, row, after, key, config),
                "progress": catalog_progress.current(db, row["id"]),
                "draft": reply_stream.current(db, row["id"], authorize=authorize),
                "options": cards(state, cfg["show_website_link"]),
                "actions": actions}


def stream_batch(key, case, after, notice_after):
    with store.connect() as db:
        db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        row = case_for(db, key, case)
        config = store.config(db)
        rows = history(db, row, after, key, config)
        scope, scope_params = routing.message_scope_filter("web", key, config)
        notices = db.execute(f"""
            SELECT m.id, m.case_id AS case
            FROM messages m JOIN memberships a ON a.case_id=m.case_id
            JOIN cases c ON c.id=m.case_id
            WHERE a.kind='web' AND a.identity=%s AND m.case_id<>%s AND m.public
                AND m.author IN ('staff','admin') AND m.id>%s
                AND ({CASE_NOT_EXPIRED}) AND {scope}
                AND NOT EXISTS (
                    SELECT 1 FROM web_receipts receipt JOIN web_sessions w ON w.channel=receipt.channel
                    WHERE receipt.message=m.id AND w.identity=a.identity
                ) ORDER BY m.id
        """, (key, case, notice_after, *retention_parameters(config), *scope_params)).fetchall()
        progress = catalog_progress.current(db, case)
        authorize = routing.channel_case_authorizer(db, "web", key, config)
        draft = reply_stream.current(db, case, authorize=authorize)
    return rows, notices, progress, draft


def event(data, event_name=None, identifier=None):
    chunks = []
    if identifier is not None:
        chunks.append(f"id: {identifier}")
    if event_name is not None:
        chunks.append(f"event: {event_name}")
    chunks.append("data: " + json.dumps(data, ensure_ascii=False, default=str))
    return "\n".join(chunks) + "\n\n"


@router.get("/events")
async def events(request: Request, after: int = 0, notice_after: int = 0,
                 case: int | None = None, last_event_id: int | None = Header(None),
                 key=Depends(session_key)):
    def open_stream():
        with store.connect() as db:
            return case_for(db, key, case)["id"], store.config(db)["transport"]["web_poll_seconds"]

    case_id, poll_seconds = await asyncio.to_thread(open_stream)
    cursor = max(after, last_event_id or 0)
    async def generate():
        nonlocal cursor, notice_after
        previous = None
        previous_draft = None
        initial = True
        while not await request.is_disconnected():
            try:
                rows, notices, progress, draft = await asyncio.to_thread(
                    stream_batch, key, case_id, cursor, notice_after)
            except HTTPException:
                yield event({"case": case_id}, "expired")
                return
            if previous_draft and (draft is None or draft["id"] != previous_draft["id"]):
                yield event(None, "draft")
                previous_draft = None
            for row in rows:
                cursor = row["id"]
                yield event(row, identifier=cursor)
            for notice in notices:
                notice_after = notice["id"]
                yield event(notice, "notice")
            if progress != previous:
                yield event(progress, "progress")
                previous = progress
            if initial or draft != previous_draft:
                yield event(draft, "draft")
                previous_draft = draft
                initial = False
            if not rows and not notices:
                yield ": keepalive\n\n"
            await asyncio.sleep(min(poll_seconds, 0.25) if progress["phase"] != "idle" else poll_seconds)

    return StreamingResponse(generate(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@router.post("/messages/{ident:int}/seen")
def seen(ident: int, body: Seen, key=Depends(session_key)):
    with store.connect() as db:
        case_for(db, key, body.case)
        db.execute("INSERT INTO web_sessions VALUES (%s,%s) ON CONFLICT DO NOTHING", (key,body.channel))
        role = db.execute("SELECT channel FROM web_sessions WHERE identity=%s", (key,)).fetchone()
        if role["channel"] != body.channel:
            raise HTTPException(403)
        try:
            recorded = web_receipts.record(db, ident, body.case, body.channel,
                                           body.shown_at, body.offset_minutes)
        except LookupError as error:
            raise HTTPException(404) from error
    return {"recorded": recorded}


@router.post("/links")
def link_create(body: LinkTarget, key=Depends(session_key)):
    with store.connect() as db:
        case = case_for(db, key, body.case)
        try:
            return {"url": links.create(db, case["id"], "web", key, body.target)}
        except ValueError as error:
            raise HTTPException(422, str(error)) from None


@router.post("/links/claim")
def link_claim(body: ClaimLink, key=Depends(session_key)):
    with store.connect() as db:
        case_for(db, key)
        role = db.execute("SELECT channel FROM web_sessions WHERE identity=%s", (key,)).fetchone()
        if role and role["channel"] != body.target:
            raise HTTPException(403)
        try:
            return {"code": links.claim(db, body.token, body.target, key)}
        except ValueError:
            raise HTTPException(410) from None


@router.post("/links/status")
def link_status(body: ClaimLink, key=Depends(session_key)):
    with store.connect() as db:
        case_for(db,key)
        link = db.execute(f"""
            SELECT case_id,used,expires>now() AS active FROM links l JOIN cases c ON c.id=l.case_id
            WHERE token=%s AND target=%s AND claimant=%s AND ({CASE_NOT_EXPIRED})
        """, (store.digest(body.token),body.target,key, *retention_parameters(store.config(db)))).fetchone()
        if not link or not (link["active"] or link["used"]):
            raise HTTPException(410)
        return ({"confirmed": True,"case": link["case_id"]} if link["used"]
                else {"confirmed": False})


@router.post("/links/confirm")
def link_confirm(body: Code, key=Depends(session_key)):
    with store.connect() as db:
        case_for(db, key)
        try:
            return {"case": links.confirm(db, "web", key, body.code)}
        except ValueError:
            raise HTTPException(410) from None


@router.get("/cases")
def cases(key=Depends(session_key)):
    with store.connect() as db:
        current = case_for(db, key)
        memberships = db.execute(f"""
            SELECT m.case_id FROM memberships m JOIN cases c ON c.id=m.case_id
            WHERE m.kind='web' AND m.identity=%s AND ({CASE_NOT_EXPIRED})
        """, (key, *retention_parameters(store.config(db))))
        return sorted({current["id"], *(row["case_id"] for row in memberships)})


@router.post("/cases/{number}")
def switch(number: int, key=Depends(session_key)):
    with store.connect() as db:
        case_for(db, key, number)
        db.execute("""
            INSERT INTO channels(kind,identity,case_id) VALUES ('web',%s,%s)
            ON CONFLICT (kind,identity) DO UPDATE SET case_id=excluded.case_id
        """, (key,number))
    return {"case": number}


@router.post("/cases/{number}/combine")
def combine_cases(number: int, source: int = Query(ge=1), key=Depends(session_key)):
    with store.connect() as db:
        original = case_for(db, key, source)
        cfg = store.config(db)
        authorize = routing.channel_case_authorizer(db, "web", key, cfg)
        try:
            trip = combined_itinerary.combine(db, original["id"], number, cfg["itinerary"], authorize=authorize)
        except PermissionError:
            raise HTTPException(403) from None
        except combined_itinerary.InvalidCombination as error:
            raise HTTPException(409, str(error)) from None
        return {"case": original["id"], "combined_cases": trip["case_ids"]}
