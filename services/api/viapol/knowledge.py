"""The API owns search requests; the transport returns fragments, never public documents."""
import os
import uuid
from concurrent.futures import ThreadPoolExecutor,TimeoutError
from datetime import datetime,timezone

import httpx
from psycopg.types.json import Jsonb

from . import store

TOPICS={'обед':'обед','питан':'питание','меню':'меню','lunch':'lunch','meal':'meal','menu':'menu',
        'гид':'гид','guide':'guide','музе':'музей','museum':'museum','сбор':'место сбора','meeting':'meeting point'}


def search(cfg,query):
    kb=cfg['knowledge_base']
    headers={}
    if os.environ.get('VIAPOL_KB_TOKEN'):headers['Authorization']='Bearer '+os.environ['VIAPOL_KB_TOKEN']
    # Read deadline for an eventual result is controlled by the remote service.
    with httpx.Client(timeout=httpx.Timeout(connect=cfg['timeouts']['knowledge_base_initial_seconds'],
              read=None,write=cfg['timeouts']['knowledge_base_deadline_seconds'],pool=cfg['timeouts']['knowledge_base_initial_seconds'])) as client:
        r=client.post(kb['api_url'],json=query,headers=headers);r.raise_for_status();items=r.json()[kb['contract']['results']]
    fields=kb['contract']
    return [{k:i.get(fields[k],'') for k in ('document_id','title','text','route','departure')} for i in items if isinstance(i,dict)]


def relevant(items,q):
    for item in items:
        if not all(isinstance(item[k],str) and item[k] for k in ('text','document_id','title')):continue
        if item['route']!=q['route'] or item['departure']!=q['departure']:continue
        if q['question'].casefold() not in item['text'].casefold():continue
        return item
    return None


def incident(db,c,cfg):
    from .routing import queue,staff_text
    db.execute('SELECT pg_advisory_xact_lock(909152)')
    current=db.execute('SELECT id FROM kb_incidents WHERE closed IS NULL').fetchone()
    if not current:current=db.execute('INSERT INTO kb_incidents DEFAULT VALUES RETURNING id').fetchone()
    db.execute('UPDATE kb_incidents SET good_count=0 WHERE id=%s',(current['id'],))
    new=db.execute('INSERT INTO kb_affected VALUES(%s,%s) ON CONFLICT DO NOTHING RETURNING case_id',(current['id'],c['id'])).fetchone()
    if new:
        for chat in cfg['team']['administrator_telegram_ids']:queue(db,'staff',chat,'sendMessage',{'text':f"База знаний · задержка или ошибка · №{c['id']}"})
        if c['owner']:staff_text(db,c['owner'],c['id'],'Источник дополнительных сведений отвечает с задержкой.')


def recover(db,cfg):
    kb=cfg['knowledge_base']
    if not kb['enabled']:return 'disabled'
    inc=db.execute('SELECT * FROM kb_incidents WHERE closed IS NULL FOR UPDATE').fetchone()
    if not inc:return 'healthy'
    from time import monotonic
    start=monotonic()
    try:
        items=search(cfg,{'question':kb['recovery_probe_query']})
        ok=any(i['document_id']==kb['recovery_probe_document_id'] for i in items) and monotonic()-start<=cfg['timeouts']['knowledge_base_initial_seconds']
    except (httpx.HTTPError,ValueError,KeyError):ok=False
    count=inc['good_count']+1 if ok else 0
    done=count>=kb['recovery_success_count']
    db.execute('UPDATE kb_incidents SET good_count=%s,closed=CASE WHEN %s THEN now() ELSE NULL END WHERE id=%s',(count,done,inc['id']))
    return 'recovered' if done else 'checking'


def finish_late(query_id,future):
    from .routing import public,staff_text
    try:items=future.result()
    except Exception:items=[]
    # The row is committed before the background callback is scheduled by the handler.
    with store.connect() as db:
        row=db.execute("SELECT * FROM kb_queries WHERE id=%s AND state='pending' FOR UPDATE",(query_id,)).fetchone()
        if not row:return
        c=db.execute('SELECT * FROM cases WHERE id=%s FOR UPDATE',(row['case_id'],)).fetchone()
        fragment=relevant(items,row['query']);selected=False
        last=db.execute("SELECT id FROM messages WHERE case_id=%s AND author='tourist' ORDER BY id DESC LIMIT 1",(c['id'],)).fetchone()
        if fragment and c['mode']!='closed' and last['id']==row['turn_id']:
            if c['owner']:staff_text(db,c['owner'],c['id'],fragment['text'])
            else:public(db,c,'ai',fragment['text'])
            selected=True
        db.execute("UPDATE kb_queries SET state='done',completed=now(),selected=%s WHERE id=%s",(Jsonb(fragment) if selected else None,query_id))


def lookup(db,c,text,cfg,after_commit):
    kb=cfg['knowledge_base']
    if not kb['enabled'] or not kb['api_url']:return None
    topic=next((topic for key,topic in TOPICS.items() if key in text.casefold()),None)
    if not topic:return None
    chosen=c['state'].get('chosen',{})
    query={'question':topic,'route':c['state'].get('route',''),'departure':chosen.get('date',c['state'].get('start','')),'lang':c['lang']}
    last=db.execute("SELECT id FROM messages WHERE case_id=%s AND author='tourist' ORDER BY id DESC LIMIT 1",(c['id'],)).fetchone()
    ident=uuid.uuid4()
    db.execute('INSERT INTO kb_queries(id,case_id,turn_id,query) VALUES(%s,%s,%s,%s)',(ident,c['id'],last['id'],Jsonb(query)))
    executor=ThreadPoolExecutor(max_workers=1)
    future=executor.submit(search,cfg,query)
    executor.shutdown(wait=False)
    try:
        items=future.result(timeout=cfg['timeouts']['knowledge_base_initial_seconds'])
    except TimeoutError:
        incident(db,c,cfg)
        after_commit.append(lambda:future.add_done_callback(lambda f:finish_late(ident,f)))
        return None
    except Exception:
        incident(db,c,cfg);items=[]
    fragment=relevant(items,query)
    db.execute("UPDATE kb_queries SET state='done',selected=%s,completed=now() WHERE id=%s",(Jsonb(fragment) if fragment else None,ident))
    return fragment
