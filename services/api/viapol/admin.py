import hashlib
import json
import tomllib

import tomli_w
from fastapi import BackgroundTasks, APIRouter, Depends, Header, HTTPException
from fastapi.responses import FileResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from pydantic import BaseModel
from psycopg.types.json import Jsonb

from . import store

router=APIRouter(prefix='/admin')
basic=HTTPBasic()


def admin(credentials:HTTPBasicCredentials=Depends(basic)):
    with store.connect() as db:
        row=db.execute('SELECT * FROM accounts WHERE login=%s AND enabled AND NOT deleted',(credentials.username,)).fetchone()
        if row and store.password_ok(credentials.password, row['password']):
            if not row['password'].startswith('$argon2'):
                db.execute('UPDATE accounts SET password=%s WHERE id=%s AND password=%s',
                           (store.password_hash(credentials.password), row['id'], row['password']))
            return {k:row[k] for k in ('id','role','login')}
    raise HTTPException(401,headers={'WWW-Authenticate':'Basic realm="Viapol"'})


def superadmin(account=Depends(admin)):
    if account['role']!='super':raise HTTPException(403)
    return account


def merge(old,patch):
    result=dict(old)
    for k,v in patch.items():
        result[k]=merge(old.get(k,{}),v) if isinstance(v,dict) else v
    return result


def leaves(tree,path=()):
    for k,v in tree.items():
        if isinstance(v,dict):
            yield from leaves(v,path+(k,))
        else:yield path+(k,),v


def prepare(old,text,replace):
    try:incoming=tomllib.loads(text)
    except tomllib.TOMLDecodeError:raise ValueError('Invalid TOML') from None
    defaults=store.local_defaults()
    full=incoming if replace else merge(old,incoming)
    for path,v in leaves(defaults):
        actual=full
        for k in path:
            if not isinstance(actual,dict) or k not in actual: raise ValueError('Missing '+'.'.join(path))
            actual=actual[k]
        if type(actual) is not type(v):raise ValueError('Invalid type: '+'.'.join(path))
        if type(actual) is int and actual<0:raise ValueError('Negative limit')
    if full.keys()-defaults.keys():raise ValueError('Unknown section')
    if full['timeouts']['knowledge_base_deadline_seconds']<=full['timeouts']['knowledge_base_initial_seconds']:raise ValueError('Invalid knowledge base thresholds')
    ingress = full['telegram_ingress']
    if not 0 < ingress['attempt_heartbeat_seconds'] < ingress['attempt_lease_seconds']:
        raise ValueError('Heartbeat must be positive and shorter than the input lease')
    for backup in full["backup"].values():
        if backup["retention_days"] <= 0 or backup["interval_minutes"] <= 0:
            raise ValueError("Backup interval and retention must be positive")
    old_values=dict(leaves(old)); new_values=dict(leaves(full))
    diff=[dict(key='.'.join(k),old=old_values.get(k),new=new_values.get(k),action='delete' if k not in new_values else 'add' if k not in old_values else 'same' if old_values[k]==new_values[k] else 'change') for k in sorted(old_values.keys()|new_values.keys())]
    return full,diff


class Change(BaseModel):
    text:str
    revision:int
    replace:bool=False


def change(body,account,apply):
    if apply and body.replace and account['role']!='super':
        raise HTTPException(403)
    with store.connect() as db:
        row=db.execute('SELECT * FROM settings WHERE id FOR UPDATE').fetchone()
        if body.revision!=row['revision']:raise HTTPException(409,'Reload configuration')
        try:full,diff=prepare(row['value'],body.text,body.replace)
        except (ValueError,TypeError):raise HTTPException(422,'Invalid configuration') from None
        if apply:
            store.sync_staff(db,full)
            db.execute('UPDATE settings SET value=%s,revision=revision+1 WHERE id',(Jsonb(full),))
        return {'changes':diff,'revision':row['revision']+int(apply)}


@router.get('/')
def page(account=Depends(admin)):
    return FileResponse(store.ROOT/'admin/index.html')


@router.get('/config')
def config(account=Depends(admin)):
    with store.connect() as db:r=db.execute('SELECT * FROM settings WHERE id').fetchone()
    return {'toml':tomli_w.dumps(r['value']),'revision':r['revision'],'role':account['role']}


@router.post('/preview')
def preview(body:Change,account=Depends(admin)):
    return change(body,account,False)


@router.post('/apply')
def apply(body:Change,account=Depends(admin)):
    return change(body,account,True)


@router.get('/cases')
def cases(account=Depends(admin)):
    with store.connect() as db:return db.execute('SELECT id,lang,mode,owner,last_tourist,escalated FROM cases WHERE escalated ORDER BY last_tourist DESC').fetchall()


@router.get('/accounts')
def accounts(account=Depends(superadmin)):
    with store.connect() as db:return db.execute('SELECT id,login,telegram_chat,role,enabled,deleted,created_at,updated_at,disabled_at,enabled_at,deleted_at FROM accounts ORDER BY id').fetchall()


class AccountInput(BaseModel):
    login:str
    password:str


@router.post('/accounts')
def add_account(body:AccountInput,account=Depends(superadmin)):
    if not body.login.strip() or not body.password:raise HTTPException(422)
    with store.connect() as db:
        r=db.execute("INSERT INTO accounts(login,password,role) VALUES(%s,%s,'admin') ON CONFLICT DO NOTHING RETURNING id",(body.login,store.password_hash(body.password))).fetchone()
        if not r:raise HTTPException(409)
    return r


def airflow_request(method,path,body=None,conflict_ok=False):
    import os
    import httpx
    with store.connect() as db:cfg=store.config(db)
    setup=cfg['airflow']
    if not os.environ.get('VIAPOL_AIRFLOW_PASSWORD'):raise HTTPException(503,'Airflow access not configured')
    try:
        with httpx.Client(base_url=setup['url'],timeout=cfg['timeouts']['airflow_api_seconds']) as client:
            token=client.post('/auth/token',json={'username':setup['user'],'password':os.environ['VIAPOL_AIRFLOW_PASSWORD']}).raise_for_status().json()['access_token']
            result=client.request(method,'/api/v2/'+path,headers={'Authorization':'Bearer '+token},json=body)
            if conflict_ok and result.status_code==409:return None
            return result.raise_for_status().json()
    except (httpx.HTTPError,ValueError,KeyError):raise HTTPException(503,'Airflow unavailable') from None


@router.get('/jobs')
def jobs(account=Depends(admin)):
    dags=airflow_request('GET','dags')['dags']
    report=[]
    for dag in dags:
        name=dag['dag_id']
        if not name.startswith('viapol_'):continue
        runs=airflow_request('GET','dags/'+name+'/dagRuns?limit=1&order_by=-start_date')['dag_runs']
        report.append({'name':name,'paused':dag['is_paused'],'latest':runs[0]['state'] if runs else None})
    return report


@router.post('/jobs/{name}')
def start_job(name:str,idempotency_key:str=Header(min_length=1),account=Depends(admin)):
    import re
    if not re.fullmatch(r'viapol_[a-z_]+',name):raise HTTPException(422)
    run='manual__viapol_'+store.digest(idempotency_key)
    path='dags/'+name+'/dagRuns'
    result=airflow_request('POST',path,{'dag_run_id':run,'logical_date':None},True)
    return result if result is not None else airflow_request('GET',path+'/'+run)

@router.get('/event-failures')
def event_failures(account=Depends(admin)):
    with store.connect() as db:
        return db.execute("""SELECT DISTINCT ON (bot,seq) id,bot,seq,opened,actor,completed FROM failures
                          ORDER BY bot,seq,id DESC""").fetchall()


@router.post('/event-failures/{ident}/retry')
def restart_failed(ident:int, background:BackgroundTasks, account=Depends(admin)):
    from . import failure_cycles, ingress
    with store.connect() as db:
        target=failure_cycles.restart(db,ident,login=account['login'])
    if target:
        background.add_task(ingress.run_stream,*target)
    return {'accepted':bool(target)}


class TelegramBinding(BaseModel):
    telegram_chat:int|None


@router.post('/accounts/{ident}/telegram')
def bind_telegram(ident:int, body:TelegramBinding, account=Depends(superadmin)):
    from psycopg.errors import UniqueViolation
    try:
        with store.connect() as db:
            row=db.execute("UPDATE accounts SET telegram_chat=%s,updated_at=now() WHERE id=%s AND NOT deleted RETURNING id",
                           (body.telegram_chat,ident)).fetchone()
    except UniqueViolation:
        raise HTTPException(409,'Telegram is already linked') from None
    if row is None:
        raise HTTPException(404)
    return row
