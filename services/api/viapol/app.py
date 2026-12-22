import hmac
import os
import uuid
from contextlib import asynccontextmanager
from typing import Literal

from fastapi import BackgroundTasks, Depends, FastAPI, Header, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, ConfigDict, Field
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import Headers
from viapol_mcp.timing import measure

from . import (
    catalog_progress,
    diagnostics,
    ingress,
    privacy,
    reply_stream,
    routing,
    store,
    telegram_receivers,
    tourist_feedback,
)
from .admin import router as admin_router
from .delivery import CASE_NOT_EXPIRED, SYSTEM_NOTICE, retention_parameters
from .web import router as web_router


@asynccontextmanager
async def lifespan(app):
    if os.environ.get("VIAPOL_INSTALLATION_FILE"):
        with store.connect() as db:
            store.ready(db)
    else:
        store.setup()
    with store.connect() as db:
        settings = store.config(db).get("privacy")
    with measure("privacy_startup") as startup:
        try:
            privacy.preload(settings)
        except Exception:  # noqa: BLE001 - keep staff operations available without logging model paths
            # Failed loads are never cached. Each request must still pass local screening.
            startup.result = "failed"
    yield


class CurrentWebOrigins:
    def __init__(self, app):
        self.app = app

    @staticmethod
    def allowed(origin):
        with store.connect() as db:
            return origin in store.config(db)['web']['origins']

    async def __call__(self, scope, receive, send):
        if scope['type'] != 'http' or not scope['path'].startswith('/v1/'):
            await self.app(scope, receive, send)
            return
        origin = Headers(scope=scope).get('origin')
        if not origin:
            await self.app(scope, receive, send)
            return
        allowed = [origin] if await run_in_threadpool(self.allowed, origin) else []
        cors = CORSMiddleware(self.app, allow_origins=allowed,
                              allow_headers=['Authorization','Content-Type','Idempotency-Key','Last-Event-ID','X-Viapol-Channel'],
                              allow_methods=['GET','POST'])
        await cors(scope, receive, send)


app=FastAPI(title='Viapol Tour Assistant',lifespan=lifespan)
app.add_middleware(CurrentWebOrigins)
app.include_router(admin_router)
app.include_router(web_router)


Bot = Literal["public", "staff"]


def require_service_key(role: str, authorization: str) -> None:
    expected = os.environ.get(f"VIAPOL_{role.upper()}_SERVICE_TOKEN")
    if not expected or not hmac.compare_digest(authorization.encode(), ("Bearer " + expected).encode()):
        raise HTTPException(403)
    for other in {"public", "staff", "airflow"} - {role}:
        if expected == os.environ.get(f"VIAPOL_{other.upper()}_SERVICE_TOKEN"):
            raise HTTPException(403)


def service(bot: Bot, authorization: str = Header("")):
    require_service_key(bot, authorization)


def require_airflow(authorization: str = Header("")):
    require_service_key("airflow", authorization)


@app.get('/health')
def health():
    with store.connect() as db:
        if os.environ.get("VIAPOL_INSTALLATION_FILE"):
            try:
                store.ready(db)
            except RuntimeError:
                raise HTTPException(503, "Application database is not ready") from None
        else:
            db.execute('SELECT 1')
    return {'status':'ok'}


class TelegramUpdate(BaseModel):
    model_config = ConfigDict(extra="allow", strict=True)

    update_id: int = Field(ge=0, lt=2**53)
    message: dict | None = None
    callback_query: dict | None = None


@app.post('/internal/telegram/{bot}/updates',dependencies=[Depends(service)])
def ingest(bot:Bot, update:TelegramUpdate, background_tasks:BackgroundTasks):
    return accept_telegram(bot, update, background_tasks)


@app.post('/telegram/webhook/{bot}')
def telegram_webhook(bot: Bot, update: TelegramUpdate, background_tasks: BackgroundTasks,
                     x_telegram_bot_api_secret_token: str = Header("")):
    return accept_telegram(bot, update, background_tasks, webhook_secret=x_telegram_bot_api_secret_token)


def accept_telegram(bot, update, background_tasks, *, webhook_secret=None):
    with store.connect() as db:
        if webhook_secret is not None:
            telegram_receivers.authenticate(db, bot, webhook_secret)
        new = ingress.accept(db, bot, update.model_dump(exclude_unset=True))
        if new:
            stream = db.execute("SELECT stream_key FROM inbox WHERE bot=%s AND seq=%s",
                                (bot, str(update.update_id))).fetchone()['stream_key']
    if new:
        background_tasks.add_task(ingress.run_stream, bot, stream)
    return {'stored':True}


class WebhookState(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    action: Literal["registered", "registration_failed", "registration_lost", "observed", "stopped", "fallback"]
    url: str = Field(max_length=2048)
    last_error: int = Field(default=0, ge=0, lt=2**53)
    pending: int = Field(default=0, ge=0)


@app.post('/internal/telegram/{bot}/webhook-state', dependencies=[Depends(service)])
def webhook_state(bot: Bot, event: WebhookState):
    with store.connect() as db:
        telegram_receivers.report(db, bot, event)
    return {'accepted': True}


@app.post('/internal/telegram/{bot}/process',dependencies=[Depends(service)])
def process(bot:Bot):
    return ingress.process_one(bot)


@app.post('/internal/telegram/{bot}/next',dependencies=[Depends(service)])
def next_command(bot:Bot, wait:bool=False):
    if not wait:
        return claim_command(bot)
    with store.connect() as listener:
        listener.autocommit=True
        listener.execute("LISTEN viapol_delivery")
        command=claim_command(bot)
        if command:
            return command
        timeout=store.config(listener)['transport']['assignment_wait_seconds']
        next(listener.notifies(timeout=timeout,stop_after=1), None)
    return claim_command(bot)


def claim_command(bot):
    with store.connect() as db:
        cfg = store.config(db)
        db.execute(f"""
            UPDATE outbox o SET status='expired' FROM cases c
            WHERE o.bot=%s AND o.case_id=c.id AND o.status='ready'
                AND NOT ({CASE_NOT_EXPIRED}) AND (NOT o.send_started OR o.deadline<now())
        """, (bot, *retention_parameters(cfg)))
        # A recommendation revoked before Telegram delivery must neither be sent
        # nor block the following up-to-date selection.
        db.execute("""UPDATE outbox o SET status='superseded' FROM cases c
                      WHERE o.bot=%s AND o.case_id=c.id AND o.selection_version IS NOT NULL
                        AND o.status='ready' AND NOT o.send_started
                        AND (o.selection_version!=c.selection_version OR c.mode='human')""",(bot,))
        if bot == "public":
            db.execute("""
                UPDATE outbox SET status='expired' WHERE bot='public' AND method='sendMessageDraft'
                    AND status='ready' AND send_started AND deadline<now()
            """)
        # An uncertain card part keeps its lease for a late acknowledgement.
        # Hold later parts of that selection without blocking other conversations.
        while cmd := db.execute(f"""WITH ready AS NOT MATERIALIZED (
            SELECT d.* FROM outbox d WHERE d.bot=%s AND d.status='ready'
            AND NOT (d.failure_outcome IS NOT DISTINCT FROM 'unknown' AND ({SYSTEM_NOTICE} OR d.args ? 'staff_card'))
            AND (d.bot<>'public' OR NOT EXISTS (
                SELECT FROM outbox held WHERE held.bot=d.bot AND held.target=d.target AND held.id<=d.id
                    AND held.status='ready' AND held.failure_outcome='unknown' AND held.args ? 'published_card'
                    AND (held.id=d.id OR held.public_message=d.public_message
                         OR (held.case_id=d.case_id AND held.selection_version=d.selection_version))
            ))
        )
        SELECT o.* FROM outbox o JOIN ready candidate ON candidate.id=o.id
        WHERE o.status='ready' AND (o.deadline IS NULL OR o.deadline<now())
            AND NOT (o.method='sendMessage' AND o.args ? 'catalog_progress' AND o.send_started)
            AND NOT (o.method='sendMessageDraft' AND o.send_started)
            AND (NOT o.in_topic OR EXISTS (
                SELECT FROM topics t WHERE t.staff_id=o.target AND t.case_id=o.case_id AND t.thread IS NOT NULL))
            AND NOT EXISTS (SELECT FROM ready p WHERE p.target=o.target
              AND (o.bot='public' OR p.case_id IS NOT DISTINCT FROM o.case_id)
              AND (NOT (p.args ? 'catalog_progress') OR (o.method='editMessageText'
                   AND p.args->'catalog_progress'->>'origin'=o.args->'catalog_progress'->>'origin'))
              AND (p.method!='sendMessageDraft' OR (p.send_started AND p.deadline>now()))
              AND o.method!='createForumTopic' AND p.method!='answerCallbackQuery'
              AND ((p.id<o.id AND NOT (o.args ? 'topic_recovery'))
                OR (p.args ? 'topic_recovery' AND (p.id<o.id OR NOT (o.args ? 'topic_recovery')))))
            ORDER BY (o.args ? 'topic_recovery') DESC,o.id LIMIT 1 FOR UPDATE OF o SKIP LOCKED""", (bot,)).fetchone():
            if not cmd['send_started']:
                break
            if cmd['method'] == 'answerCallbackQuery':
                db.execute("UPDATE outbox SET status='expired',failure_outcome='unknown' WHERE id=%s", (cmd['id'],))
            else:
                defer_delivery(db, cmd, cfg['telegram_delivery'], 'unknown', keep_receipt=True)
                diagnostics.delivery(db, cmd, "unknown")
                tourist_feedback.reconcile(db, cmd)
        if not cmd:
            return {}
        args=cmd['args'].copy()
        args.pop("catalog_progress", None)
        args.pop("navigation_scope", None)
        args.pop("forwarded_input", None)
        args.pop("delivery_feedback", None)
        args.pop("replaces_progress", None)
        args.pop("staff_card", None)
        args.pop("card_edit", None)
        args.pop("topic_recovery", None)
        args.pop("published_card", None)
        card_photo = args.pop("card_photo", None)
        if cmd['method'] == reply_stream.METHOD:
            args.pop(reply_stream.FIELD)
        thread = None
        if cmd['in_topic']:
            topic=db.execute('SELECT thread FROM topics WHERE staff_id=%s AND case_id=%s',(cmd['target'],cmd['case_id'])).fetchone()
            if not topic or not topic['thread']:raise HTTPException(409,'Topic not available')
            thread = topic['thread']
            if cmd['method'] not in ('editMessageText','pinChatMessage'):
                args['message_thread_id']=topic['thread']
        if cmd['method']!='answerCallbackQuery':args['chat_id']=cmd['target']
        if bot == "staff":
            args = routing.staff_button_icons(args)
        lease=uuid.uuid4()
        db.execute("""UPDATE outbox SET lease=%s,send_started=false,dispatched_thread=%s,
            deadline=now()+%s*interval '1 second' WHERE id=%s""", (lease,thread,cfg['transport']['lease_seconds'],cmd['id']))
        result = {'id':cmd['id'],'lease':str(lease),'method':cmd['method'],'args':args}
        if card_photo in ("full", "preview"):
            result["card_photo"] = card_photo
        return result


class Ack(BaseModel):
    lease:uuid.UUID
    thread:int|None=None
    message_id: int | None = Field(default=None, strict=True, gt=0, lt=2**63)


@app.post('/internal/telegram/{bot}/{command}/begin',dependencies=[Depends(service)])
def begin(bot:Bot,command:int,body:Ack):
    with store.connect() as db:
        if bot == "staff":
            db.execute("SELECT c.id FROM cases c JOIN outbox o ON o.case_id=c.id WHERE o.id=%s FOR NO KEY UPDATE OF c",
                       (command,))
        cmd=db.execute("SELECT * FROM outbox WHERE id=%s AND bot=%s FOR UPDATE",
                       (command,bot)).fetchone()
        if not cmd or cmd['lease']!=body.lease:
            raise HTTPException(409)
        if cmd['status']!='ready' or cmd['send_started'] or cmd['reported_lease'] == body.lease:
            return {'send':False}
        if cmd["in_topic"]:
            topic = db.execute("""
                SELECT card_message,card_outbox,card_payload FROM topics
                WHERE staff_id=%s AND case_id=%s AND thread=%s FOR UPDATE
            """, (cmd["target"], cmd["case_id"], cmd["dispatched_thread"])).fetchone()
            if not topic:
                db.execute("UPDATE outbox SET lease=NULL,deadline=NULL WHERE id=%s", (command,))
                return {"send": False}
        if "delivery_feedback" in cmd["args"] and not tourist_feedback.still_current(db, cmd):
            db.execute("UPDATE outbox SET status='superseded' WHERE id=%s", (command,))
            return {"send": False}
        if catalog_progress.is_command(cmd) and not catalog_progress.may_deliver(db, cmd):
            db.execute("UPDATE outbox SET status='superseded' WHERE id=%s", (command,))
            return {'send':False}
        if cmd['method'] == reply_stream.METHOD and not reply_stream.may_deliver(db, cmd):
            db.execute("UPDATE outbox SET status='superseded' WHERE id=%s", (command,))
            return {'send':False}
        if bot == "public" and (scopes := cmd["args"].get("navigation_scope")):
            from .combined_itinerary import can_read_scope
            authorize = routing.channel_case_authorizer(db, "telegram", str(cmd["target"]), store.config(db))
            if not all(can_read_scope(db, scope, authorize=authorize) for scope in scopes):
                db.execute("UPDATE outbox SET status='revoked' WHERE id=%s", (command,))
                return {'send':False}
        if (bot == "public" and cmd["public_message"]
                and not routing.telegram_public_message_allowed(db, cmd["public_message"], cmd["target"])):
            db.execute("UPDATE outbox SET status='revoked' WHERE id=%s", (command,))
            return {'send':False}
        cfg = store.config(db)
        if cmd["case_id"] and not db.execute(f"""
            SELECT 1 FROM cases c WHERE c.id=%s AND ({CASE_NOT_EXPIRED})
        """, (cmd["case_id"], *retention_parameters(cfg))).fetchone():
            db.execute("UPDATE outbox SET status='expired' WHERE id=%s", (command,))
            return {'send':False}
        if bot == "staff" and cmd["in_topic"]:
            from .team import current_staff
            assigned = "forwarded_input" not in cmd["args"] or db.execute(
                "SELECT 1 FROM cases WHERE id=%s AND mode='human' AND owner=%s",
                (cmd["case_id"], cmd["target"]),
            ).fetchone()
            if not assigned or cmd["target"] not in current_staff(db, cfg):
                db.execute("UPDATE outbox SET status='revoked' WHERE id=%s", (command,))
                tourist_feedback.reconcile(db, cmd)
                return {"send": False}
            from .staff_navigation import reconcile_staff_card_before_delivery
            if not reconcile_staff_card_before_delivery(db, cmd, cfg, topic):
                return {"send": False}
        if bot == 'staff' and (cmd['admin_summary'] or db.execute(
            'SELECT 1 FROM failure_notices WHERE command=%s',(command,)).fetchone()):
            from .staff_access import administrator_chats
            if cmd['target'] not in administrator_chats(db,cfg):
                db.execute("UPDATE outbox SET status='revoked' WHERE id=%s",(command,))
                return {'send':False}
        if cmd['selection_version'] is not None:
            case=db.execute("SELECT selection_version,mode FROM cases WHERE id=%s FOR SHARE",
                            (cmd['case_id'],)).fetchone()
            if case is None or case['selection_version']!=cmd['selection_version'] or case['mode']=='human':
                db.execute("UPDATE outbox SET status='superseded' WHERE id=%s",(command,))
                return {'send':False}
        fresh=db.execute("""UPDATE outbox SET send_started=true WHERE id=%s AND deadline>now()
                            RETURNING id""",(command,)).fetchone()
        return {'send':bool(fresh)}


class SendFailure(Ack):
    outcome:Literal['unknown','retry','topic_gone','message_gone','chat_unavailable','photo_unavailable']


def defer_delivery(db, cmd, policy, outcome, *, keep_receipt=False):
    delay = policy[['first_retry_minutes', 'second_retry_minutes', 'subsequent_retry_minutes'][min(2, cmd['attempts'])]]
    deferred = db.execute("""
        UPDATE outbox SET attempts=attempts+1,send_started=false,reported_lease=lease,
            lease=CASE WHEN %s THEN lease ELSE NULL END,failure_outcome=%s,
            first_failure=COALESCE(first_failure,now()),deadline=now()+%s*interval '1 minute'
        WHERE id=%s RETURNING deadline
    """, (keep_receipt, outcome, delay, cmd['id'])).fetchone()
    if outcome == "chat_unavailable":
        db.execute(f"""
            UPDATE outbox SET deadline=GREATEST(deadline,%s),reported_lease=lease,failure_outcome=%s
            WHERE bot=%s AND target=%s AND id<>%s AND status='ready' AND NOT send_started
                AND method<>'answerCallbackQuery'
                AND NOT (failure_outcome IS NOT DISTINCT FROM 'unknown' AND (args ? 'published_card' OR {SYSTEM_NOTICE}))
        """, (deferred['deadline'], outcome, cmd['bot'], cmd['target'], cmd['id']))


@app.post('/internal/telegram/{bot}/{command}/fail',dependencies=[Depends(service)])
def send_failed(bot:Bot,command:int,body:SendFailure):
    with store.connect() as db:
        if bot == 'staff' and body.outcome in {'topic_gone', 'message_gone'}:
            db.execute("SELECT c.id FROM cases c JOIN outbox o ON o.case_id=c.id WHERE o.id=%s FOR NO KEY UPDATE OF c",
                       (command,))
        cmd=db.execute(f"SELECT *,{SYSTEM_NOTICE} AS system_notice FROM outbox WHERE id=%s AND bot=%s FOR UPDATE",
                       (command,bot)).fetchone()
        if cmd and cmd['reported_lease']==body.lease:
            return {'recorded':True}
        if not cmd or cmd['lease']!=body.lease:
            raise HTTPException(409)
        if cmd['status']!='ready' or not cmd['send_started']:
            return {'recorded':False}
        diagnostics.delivery(db, cmd, "unknown" if body.outcome == "unknown" else "delivery_failed")
        if "replaces_progress" in cmd["args"] and body.outcome in ("retry", "message_gone"):
            catalog_progress.fallback_text(db, cmd, gone=body.outcome == "message_gone")
            return {"recorded": True}
        if ("delivery_feedback" in cmd["args"] and cmd["method"] == "editMessageText"
                and body.outcome in ("retry", "message_gone")):
            if body.outcome != "message_gone":
                tourist_feedback.clear_pending(db, cmd["case_id"], cmd["args"]["delivery_feedback"]["request"])
            db.execute("""UPDATE outbox SET method='sendMessage',args=args-'message_id',reported_lease=lease,
                lease=NULL,send_started=false,deadline=NULL WHERE id=%s""", (command,))
            return {"recorded": True}
        if body.outcome == "photo_unavailable":
            if bot != "public" or cmd["method"] != "sendPhoto" or cmd["args"].get("card_photo") not in ("full", "preview"):
                raise HTTPException(422, "This command has no queued photo fallback")
            db.execute("""UPDATE outbox SET status='expired',failure_outcome='photo_unavailable',reported_lease=lease
                          WHERE id=%s""", (command,))
            db.execute("SELECT pg_notify('viapol_delivery','')")
            return {"recorded": True}
        if (cmd['method'] == reply_stream.METHOD
                or catalog_progress.is_command(cmd) and cmd["method"] != "deleteMessage"):
            db.execute("UPDATE outbox SET status='expired',failure_outcome=%s,reported_lease=lease WHERE id=%s",
                       (body.outcome, command))
            db.execute("SELECT pg_notify('viapol_delivery','')")
            return {'recorded':True}
        if cmd['method']=='answerCallbackQuery':
            db.execute("UPDATE outbox SET status='expired',failure_outcome=%s WHERE id=%s",
                       (body.outcome,command))
            db.execute("SELECT pg_notify('viapol_delivery','')")
            return {'recorded':True}
        if bot == 'staff' and body.outcome == 'message_gone' and cmd['method'] in ('editMessageText','pinChatMessage'):
            from .staff_navigation import restore_card
            restore_card(db,cmd)
            db.execute("UPDATE outbox SET status='expired',failure_outcome=%s,reported_lease=lease WHERE id=%s",
                       (body.outcome,command))
            db.execute("SELECT pg_notify('viapol_delivery','')")
            return {'recorded':True}
        if bot == 'staff' and body.outcome == 'topic_gone' and cmd['in_topic']:
            cleared = db.execute(
                """UPDATE topics SET thread=NULL,card_message=NULL,
                       card_payload=CASE WHEN card_outbox IS NOT NULL THEN card_payload END
                   WHERE case_id=%s AND staff_id=%s AND thread=%s RETURNING staff_id""",
                (cmd['case_id'],cmd['target'],cmd['dispatched_thread']),
            ).fetchone()
            if cleared:
                from .staff_navigation import recover_topic

                recover_topic(db, cmd)
            if cmd['method'] in ('editMessageText', 'pinChatMessage'):
                db.execute("UPDATE outbox SET status='superseded',reported_lease=lease WHERE id=%s", (command,))
                return {'recorded':True}
        uncertain = body.outcome == "unknown" and ("published_card" in cmd["args"] or "staff_card" in cmd["args"] or cmd["system_notice"])
        defer_delivery(db, cmd, store.config(db)['telegram_delivery'], body.outcome, keep_receipt=uncertain)
        tourist_feedback.reconcile(db, cmd)
        if uncertain:
            db.execute("SELECT pg_notify('viapol_delivery','')")
        return {'recorded':True}


@app.post('/internal/telegram/{bot}/{command}/ack',dependencies=[Depends(service)])
def ack(bot:Bot,command:int,body:Ack):
    with store.connect() as db:
        progress_case = db.execute("""
            SELECT case_id FROM outbox WHERE id=%s AND bot=%s AND (bot='staff' OR args ? 'catalog_progress' OR args ? 'delivery_feedback')
        """, (command, bot)).fetchone()
        if progress_case:
            db.execute("SELECT id FROM cases WHERE id=%s FOR NO KEY UPDATE", (progress_case["case_id"],))
        cmd=db.execute(f"""SELECT *,{SYSTEM_NOTICE} AS system_notice FROM outbox
                           WHERE id=%s AND bot=%s AND (lease=%s OR (
                               lease IS NULL AND reported_lease=%s AND failure_outcome='unknown'
                               AND status IN ('ready','sent') AND {SYSTEM_NOTICE}
                           )) FOR UPDATE""", (command, bot, body.lease, body.lease)).fetchone()
        if not cmd:raise HTTPException(409)
        if cmd['status']=='sent':return {'sent':True}
        card = bot == "public" and "published_card" in cmd["args"]
        uncertain_notice = cmd["system_notice"] and cmd["failure_outcome"] == "unknown"
        if (card or cmd["system_notice"]) and (cmd["status"] != "ready" or not (
                cmd["send_started"] or cmd["failure_outcome"] == "unknown")):
            raise HTTPException(409)
        if (card or uncertain_notice or "staff_card" in cmd["args"]) and body.message_id is None:
            raise HTTPException(422, "A delivery receipt requires a Telegram message ID")
        if body.message_id is not None:
            from .failure_cycles import receipt
            receipt(db,command,body.message_id)
            if bot == 'staff':
                from .knowledge import acknowledge_incident
                acknowledge_incident(db, command, body.message_id)
                from .staff_navigation import acknowledge_card
                acknowledge_card(db,cmd,body.message_id)
        if card or uncertain_notice or 'delivery_feedback' in cmd['args']:
            db.execute("UPDATE outbox SET telegram_message_id=%s WHERE id=%s", (body.message_id, command))
            if cmd["args"].get("card_photo") == "full":
                db.execute("""
                    UPDATE outbox SET status='superseded' WHERE bot='public' AND target=%s AND public_message=%s
                        AND method='sendMessage' AND status='ready'
                """, (cmd["target"], cmd["public_message"]))
        if cmd['transfer']:
            first=db.execute('INSERT INTO deliveries(transfer,case_id) VALUES(%s,%s) ON CONFLICT DO NOTHING RETURNING transfer',(cmd['transfer'],cmd['case_id'])).fetchone()
            if first:
                c=db.execute('SELECT * FROM cases WHERE id=%s FOR UPDATE',(cmd['case_id'],)).fetchone()
                routing.public(db,c,'system','Viapol staff received your request.' if routing.communication_language(c)=='en' else 'Сотрудник Виаполя получил ваше обращение.')
        if cmd['method']=='createForumTopic':
            if not body.thread:raise HTTPException(422)
            db.execute('UPDATE topics SET thread=%s WHERE staff_id=%s AND case_id=%s AND thread IS NULL',
                       (body.thread,cmd['target'],cmd['case_id']))
        if bot == 'staff' and body.message_id is not None and (
            cmd['transfer'] or cmd['admin_summary'] or cmd['args'].get('topic_recovery')
        ):
            from .staff_navigation import case_card
            case = db.execute('SELECT * FROM cases WHERE id=%s',(cmd['case_id'],)).fetchone()
            if case:
                case_card(db,case,cmd['target'],store.config(db))
        from .delivery import keep_admin_history, record_public_delivery
        keep_admin_history(db, cmd)
        sent = db.execute("UPDATE outbox SET status='sent',sent_at=now() WHERE id=%s RETURNING sent_at",
                          (command,)).fetchone()
        diagnostics.delivery(db, cmd, "delivered")
        tourist_feedback.reconcile(db, cmd)
        if catalog_progress.is_command(cmd):
            catalog_progress.acknowledge(db, cmd, body.message_id)
        if cmd["public_message"]:
            record_public_delivery(db, cmd["public_message"], sent["sent_at"])
        db.execute("SELECT pg_notify('viapol_delivery','')")
    return {'sent':True}


JobName = Literal[
    "catalog", "programs", "health-check", "retention", "inactivity", "escalations",
    "recover-events", "knowledge-recovery", "backup-application",
]


@app.post("/internal/jobs/{name}", dependencies=[Depends(require_airflow)])
def job(name: JobName, idempotency_key: str = Header(min_length=1), scheduled: bool = False):
    from . import job_receipts
    with store.connect() as db:
        return job_receipts.invoke(db, name, idempotency_key, scheduled)


@app.get("/internal/jobs/{name}", dependencies=[Depends(require_airflow)])
def job_receipt(name: JobName, idempotency_key: str = Header(min_length=1)):
    from . import job_receipts
    with store.connect() as db:
        return job_receipts.get(db, name, idempotency_key)


@app.get("/internal/backup/settings/{owner}", dependencies=[Depends(require_airflow)])
def backup_settings(owner: Literal["application", "metadata"]):
    with store.connect() as db:
        return store.config(db)["backup"][owner]


@app.get('/internal/transport/{bot}',dependencies=[Depends(service)])
def transport(bot:Bot):
    with store.connect() as db:
        cfg=store.config(db)
        role = cfg['telegram_ingress'][telegram_receivers.ROLES[bot]]
        return cfg['transport'] | role | {"webhook": telegram_receivers.control(db, bot, cfg)}
