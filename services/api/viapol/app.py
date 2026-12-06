import hmac
import json
import os
import secrets
import uuid
from contextlib import asynccontextmanager
from typing import Literal

from fastapi import BackgroundTasks, Depends, FastAPI, Header, HTTPException, Response
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field
from psycopg.types.json import Jsonb
from starlette.responses import StreamingResponse

from . import catalog, ingress, routing, store
from .admin import router as admin_router


@asynccontextmanager
async def lifespan(app):
    store.setup()
    yield


app=FastAPI(title='Viapol Tour Assistant',lifespan=lifespan)
app.add_middleware(CORSMiddleware,allow_origins=store.local_defaults()['web']['origins'],
                   allow_headers=['Authorization','Content-Type','Idempotency-Key','Last-Event-ID'],
                   allow_methods=['GET','POST'])
app.include_router(admin_router)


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
    with store.connect() as db: db.execute('SELECT 1')
    return {'status':'ok'}


@app.post('/internal/telegram/{bot}/updates',dependencies=[Depends(service)])
def ingest(bot:Bot, update:dict, background_tasks:BackgroundTasks):
    if type(update.get('update_id')) is not int:
        raise HTTPException(422)
    with store.connect() as db:
        new = ingress.accept(db, bot, update)
        if new:
            stream = db.execute("SELECT stream_key FROM inbox WHERE bot=%s AND seq=%s",
                                (bot, str(update['update_id']))).fetchone()['stream_key']
    if new:
        background_tasks.add_task(ingress.run_stream, bot, stream)
    return {'stored':True}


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
        # A recommendation revoked before Telegram delivery must neither be sent
        # nor block the following up-to-date selection.
        db.execute("""UPDATE outbox o SET status='superseded' FROM cases c
                      WHERE o.bot=%s AND o.case_id=c.id AND o.selection_version IS NOT NULL
                        AND o.status='ready' AND NOT o.send_started
                        AND (o.selection_version!=c.selection_version OR c.mode='human')""",(bot,))
        cmd=db.execute("""SELECT o.* FROM outbox o WHERE o.bot=%s AND o.status='ready'
            AND (o.deadline IS NULL OR o.deadline<now())
            AND (NOT o.in_topic OR EXISTS (
                SELECT FROM topics t WHERE t.staff_id=o.target AND t.case_id=o.case_id AND t.thread IS NOT NULL))
            AND NOT EXISTS (SELECT FROM outbox p WHERE p.bot=o.bot AND p.target=o.target
              AND (o.bot='public' OR p.case_id IS NOT DISTINCT FROM o.case_id)
              AND p.id<o.id AND p.status='ready' AND p.method!='answerCallbackQuery')
            ORDER BY o.id LIMIT 1 FOR UPDATE OF o SKIP LOCKED""",(bot,)).fetchone()
        if not cmd:return {}
        args=cmd['args'].copy()
        if cmd['in_topic']:
            topic=db.execute('SELECT thread FROM topics WHERE staff_id=%s AND case_id=%s',(cmd['target'],cmd['case_id'])).fetchone()
            if not topic or not topic['thread']:raise HTTPException(409,'Topic not available')
            args['message_thread_id']=topic['thread']
        if cmd['method']!='answerCallbackQuery':args['chat_id']=cmd['target']
        lease=uuid.uuid4()
        db.execute("UPDATE outbox SET lease=%s,send_started=false,deadline=now()+%s*interval '1 second' WHERE id=%s",
                   (lease,store.config(db)['transport']['lease_seconds'],cmd['id']))
        return {'id':cmd['id'],'lease':str(lease),'method':cmd['method'],'args':args}


class Ack(BaseModel):
    lease:uuid.UUID
    thread:int|None=None
    message_id:int|None=None


@app.post('/internal/telegram/{bot}/{command}/begin',dependencies=[Depends(service)])
def begin(bot:Bot,command:int,body:Ack):
    with store.connect() as db:
        cmd=db.execute("SELECT * FROM outbox WHERE id=%s AND bot=%s FOR UPDATE",
                       (command,bot)).fetchone()
        if not cmd or cmd['lease']!=body.lease:
            raise HTTPException(409)
        if cmd['status']!='ready' or cmd['send_started']:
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
    outcome:Literal['unknown','retry']


@app.post('/internal/telegram/{bot}/{command}/fail',dependencies=[Depends(service)])
def send_failed(bot:Bot,command:int,body:SendFailure):
    with store.connect() as db:
        cmd=db.execute("SELECT * FROM outbox WHERE id=%s AND bot=%s FOR UPDATE",(command,bot)).fetchone()
        if cmd and cmd['reported_lease']==body.lease:
            return {'recorded':True}
        if not cmd or cmd['lease']!=body.lease:
            raise HTTPException(409)
        if cmd['status']!='ready' or not cmd['send_started']:
            return {'recorded':False}
        if cmd['method']=='answerCallbackQuery':
            db.execute("UPDATE outbox SET status='expired',failure_outcome=%s WHERE id=%s",
                       (body.outcome,command))
            db.execute("SELECT pg_notify('viapol_delivery','')")
            return {'recorded':True}
        cfg=store.config(db)['telegram_delivery']
        pause=cfg[['first_retry_minutes','second_retry_minutes','subsequent_retry_minutes'][min(2,cmd['attempts'])]]
        db.execute("""UPDATE outbox SET attempts=attempts+1,send_started=false,reported_lease=lease,lease=NULL,failure_outcome=%s,
                      first_failure=COALESCE(first_failure,now()),deadline=now()+%s*interval '1 minute'
                      WHERE id=%s""",(body.outcome,pause,command))
        return {'recorded':True}


@app.post('/internal/telegram/{bot}/{command}/ack',dependencies=[Depends(service)])
def ack(bot:Bot,command:int,body:Ack):
    with store.connect() as db:
        cmd=db.execute('SELECT * FROM outbox WHERE id=%s AND bot=%s AND lease=%s FOR UPDATE',(command,bot,body.lease)).fetchone()
        if not cmd:raise HTTPException(409)
        if cmd['status']=='sent':return {'sent':True}
        if body.message_id is not None:
            from .failure_cycles import receipt
            receipt(db,command,body.message_id)
        if cmd['transfer']:
            first=db.execute('INSERT INTO deliveries(transfer,case_id) VALUES(%s,%s) ON CONFLICT DO NOTHING RETURNING transfer',(cmd['transfer'],cmd['case_id'])).fetchone()
            if first:
                c=db.execute('SELECT * FROM cases WHERE id=%s FOR UPDATE',(cmd['case_id'],)).fetchone()
                routing.public(db,c,'system','Viapol staff received your request.' if c['lang']=='en' else 'Сотрудник Виаполя получил ваше обращение.')
        if cmd['method']=='createForumTopic':
            if not body.thread:raise HTTPException(422)
            db.execute('UPDATE topics SET thread=%s WHERE staff_id=%s AND case_id=%s',(body.thread,cmd['target'],cmd['case_id']))
        db.execute("UPDATE outbox SET status='sent',sent_at=now() WHERE id=%s",(command,))
        db.execute("SELECT pg_notify('viapol_delivery','')")
    return {'sent':True}


class Session(BaseModel):
    lang:Literal['ru','en']='ru'


@app.post('/v1/sessions')
def new_session(body:Session):
    token=secrets.token_urlsafe(32)
    with store.connect() as db: store.channel_case(db,'web',store.digest(token),body.lang)
    return {'token':token}


def session_key(authorization:str=Header('')):
    if not authorization.startswith('Bearer '):raise HTTPException(401)
    return store.digest(authorization[7:])


def case_for(db,key,lock=False):
    row=db.execute('SELECT c.* FROM channels h JOIN cases c ON h.case_id=c.id WHERE h.kind=\'web\' AND h.identity=%s'+(' FOR UPDATE OF c' if lock else ''),(key,)).fetchone()
    if not row:raise HTTPException(401)
    return row


class Input(BaseModel):
    text:str=Field(min_length=1,max_length=4000)
    lang:Literal['ru','en']
    operation:uuid.UUID


@app.post('/v1/messages')
def send(body:Input,key=Depends(session_key)):
    with store.connect() as db:
        c=case_for(db,key,True)
        new=db.execute("INSERT INTO inbox(bot,seq,event,done) VALUES(%s,%s,'{}',true) ON CONFLICT DO NOTHING RETURNING seq",
                       ('web:'+str(c['id']),str(body.operation))).fetchone()
        if new:
            c['lang']=body.lang
            db.execute('UPDATE cases SET lang=%s WHERE id=%s',(body.lang,c['id']))
            routing.tourist(db,c,body.text,store.config(db))
    return {'accepted':True}


def history(db,c,after):
    return db.execute('SELECT id,author,body,created_at FROM messages WHERE case_id=%s AND public AND id>%s ORDER BY id',(c['id'],after)).fetchall()


@app.get('/v1/history')
def get_history(after:int=0,key=Depends(session_key)):
    with store.connect() as db:
        c=case_for(db,key)
        return {'case':c['id'],'lang':c['lang'],'messages':history(db,c,after),'options':c['state'].get('options',[])}


@app.get('/v1/events')
def events(after:int=0,key=Depends(session_key)):
    with store.connect() as db:
        c=case_for(db,key); batch=history(db,c,after)
    def generate():
        for m in batch:
            yield 'id: '+str(m['id'])+'\ndata: '+json.dumps(m,default=str)+'\n\n'
        yield ': caught up\n\n'
    return StreamingResponse(generate(),media_type='text/event-stream',headers={'Cache-Control':'no-store'})


@app.post('/internal/jobs/{name}',dependencies=[Depends(require_airflow)])
def job(name:Literal['catalog','programs','health-check','retention','inactivity','escalations','recover-events','knowledge-recovery','backup-application'],idempotency_key:str=Header(min_length=1),scheduled:bool=False):
    from .jobs import run
    with store.connect() as db:
        new=db.execute("INSERT INTO inbox(bot,seq,event,done) VALUES(%s,%s,'{}',true) ON CONFLICT DO NOTHING RETURNING seq",('job:'+name,idempotency_key)).fetchone()
        return {'result':run(db,name,scheduled,operation=idempotency_key) if new else 'already completed'}


@app.get("/internal/backup/settings/{owner}", dependencies=[Depends(require_airflow)])
def backup_settings(owner: Literal["application", "metadata"]):
    with store.connect() as db:
        return store.config(db)["backup"][owner]


@app.get('/internal/transport/{bot}',dependencies=[Depends(service)])
def transport(bot:Bot):
    with store.connect() as db:
        cfg=store.config(db)
        return cfg['transport'] | cfg['telegram_ingress'][('tourist' if bot=='public' else 'staff')]


class LinkTarget(BaseModel):
    target:Literal['widget','pwa','telegram']


class ClaimLink(LinkTarget):
    token:str


class Code(BaseModel):
    code:str


@app.post('/v1/links')
def link_create(body:LinkTarget,key=Depends(session_key)):
    from . import links
    with store.connect() as db:
        c=case_for(db,key)
        try:return {'url':links.create(db,c['id'],'web',key,body.target)}
        except ValueError as err:raise HTTPException(422,str(err)) from None


@app.post('/v1/links/claim')
def link_claim(body:ClaimLink,key=Depends(session_key)):
    from . import links
    with store.connect() as db:
        case_for(db,key)
        if body.target=='telegram':raise HTTPException(422)
        try:return {'code':links.claim(db,body.token,body.target,key)}
        except ValueError:raise HTTPException(410) from None


@app.post('/v1/links/confirm')
def link_confirm(body:Code,key=Depends(session_key)):
    from . import links
    with store.connect() as db:
        case_for(db,key)
        try:return {'case':links.confirm(db,'web',key,body.code)}
        except ValueError:raise HTTPException(410) from None


@app.get('/v1/cases')
def web_cases(key=Depends(session_key)):
    with store.connect() as db:
        c=case_for(db,key)
        return sorted({c['id'],*(r['case_id'] for r in db.execute("SELECT case_id FROM memberships WHERE kind='web' AND identity=%s",(key,)))})


@app.post('/v1/cases/{number}')
def web_switch(number:int,key=Depends(session_key)):
    with store.connect() as db:
        if not db.execute("SELECT FROM memberships WHERE kind='web' AND identity=%s AND case_id=%s",(key,number)).fetchone():raise HTTPException(403)
        db.execute("UPDATE channels SET case_id=%s WHERE kind='web' AND identity=%s",(number,key))
    return {'case':number}
