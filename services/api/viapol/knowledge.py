"""The API owns search requests; the transport returns fragments, never public documents."""
import json
import os
import re
import uuid
from concurrent.futures import Future, TimeoutError
from datetime import UTC, datetime
from threading import Lock, Thread, Timer
from time import monotonic
from zoneinfo import ZoneInfo

import httpx
from psycopg.types.json import Jsonb

from . import store
from .delivery import CASE_NOT_EXPIRED, retention_parameters
from .staff_access import administrator_chats

TOPICS={'обед':'обед','питан':'питание','меню':'меню','lunch':'lunch','meal':'meal','menu':'menu',
        'гид':'гид','guide':'guide','музе':'музей','museum':'museum','сбор':'место сбора','meeting':'meeting point'}
DIETARY = {
    'meatless': ('без мяса', 'безмясн', 'вегетариан', 'meatless', 'vegetarian', 'no meat'),
    'dairy-free': ('без молока', 'безмолоч', 'без лактоз', 'dairy-free', 'dairy free', 'without milk'),
    'child': ('детское меню', 'для ребён', 'для ребен', "children's menu", 'kids menu'),
}
_search_lock = Lock()
_active_searches = 0


def topic_for(text):
    lowered = text.casefold()
    return next((topic for word, topic in TOPICS.items() if word in lowered), None)


def answers_followup(text, fragment, original_topic):
    lowered = text.casefold()
    facts = fragment['text'].casefold()
    dietary = [terms for terms in DIETARY.values() if any(term in lowered for term in terms)]
    if dietary:
        return all(any(term in facts for term in terms) for terms in dietary)
    topic = topic_for(text)
    return topic == original_topic and original_topic.casefold() in facts


def subject(text):
    topic = topic_for(text)
    if topic in {'обед','питание','меню','lunch','meal','menu'}:
        return 'meal'
    if topic in {'место сбора','meeting point'}:
        return 'meeting'
    return topic


def completes_question(question, fragment):
    """Close only questions for which the fragment states the requested fact."""
    question, facts = question.casefold(), fragment['text'].casefold()
    if question.count('?') > 1 or re.search(r'позвон|call me|брон|book|аллерг|allerg|можно ли заказ|can (?:we|i) order', question):
        return False
    matching_diets = [terms for terms in DIETARY.values() if any(term in question for term in terms)]
    included = re.search(r'обед (?:уже )?(?:не )?включ[её]н|lunch is (?:not )?included|lunch costs extra', facts)
    asks_inclusion = re.search(r'включ|входит|includ|extra', question)
    if matching_diets:
        return (not asks_inclusion or bool(included)) and all(any(term in facts for term in terms) for terms in matching_diets)
    if subject(question) == 'meal':
        return bool(included and asks_inclusion and not re.search(r'what|which|как|какое|что именно',question))
    if subject(question) == 'meeting':
        meeting_time = re.search(r'(?:время сбора|сбор группы|meeting point|meeting time)'
                                 r'\s*(?:is\s+)?(?::|—|\bв|\bat)?\s*\d{1,2}:\d{2}\b', facts)
        return bool(meeting_time and re.search(r'время|time|когда|when', question))
    return False


def resolve_waiting_question(db, case, query_id, turn_id, fragment, excerpt):
    from .routing import staff_text

    if case['mode'] != 'waiting' or case['owner'] is not None:
        return
    turn = db.execute("""
        SELECT id,body FROM messages WHERE case_id=%s AND author='tourist' ORDER BY id DESC LIMIT 1
    """, (case['id'],)).fetchone()
    if not turn or turn['id'] != turn_id or not completes_question(turn['body'], fragment):
        return
    transfer = db.execute("""
        SELECT * FROM transfers WHERE case_id=%s ORDER BY opened DESC,id DESC LIMIT 1 FOR UPDATE
    """, (case['id'],)).fetchone()
    if not transfer or transfer['answered'] or transfer['requested'].split('\n')[-1].strip() != turn['body'].strip():
        return
    topic = subject(turn['body'])
    if not topic:
        return
    new = db.execute("""
        INSERT INTO assistant_resolutions(transfer,query,topic,route,departure) VALUES(%s,%s,%s,%s,%s)
        ON CONFLICT DO NOTHING RETURNING transfer
    """, (transfer['id'],query_id,topic,fragment['route'],fragment['departure'])).fetchone()
    if not new:
        return
    db.execute("UPDATE transfers SET outcome='assistant_resolved',answered=now() WHERE id=%s", (transfer['id'],))
    db.execute("UPDATE cases SET mode='ai' WHERE id=%s", (case['id'],))
    db.execute("UPDATE tasks SET closed=now() WHERE case_id=%s AND kind='reply' AND closed IS NULL", (case['id'],))
    store.message(db,case['id'],'system','Вопрос решён помощником после передачи. '+excerpt,False)
    for recipient in db.execute('SELECT chat FROM transfer_recipients WHERE transfer=%s',(transfer['id'],)):
        staff_text(db,recipient['chat'],case['id'],'Вопрос решён помощником после передачи.\n'+excerpt)


def reopened_question(db, case, profile, text):
    if not re.search(r'я (?:спросил|спрашивал|имел[а]? в виду)|имею в виду|i (?:asked|meant|was asking)', text, re.I):
        return None
    topic = subject(text)
    chosen = profile.get('chosen') or {}
    if not topic or not chosen.get('route') or not chosen.get('date'):
        return None
    match = db.execute("""
        SELECT t.id,t.due_at FROM assistant_resolutions r
            JOIN transfers t ON t.id=r.transfer
        WHERE t.case_id=%s AND r.corrected_at IS NULL AND r.topic=%s AND r.route=%s AND r.departure=%s
        ORDER BY t.opened DESC,t.id DESC LIMIT 1 FOR UPDATE OF r
    """, (case['id'],topic,chosen['route'],chosen['date'])).fetchone()
    if match:
        db.execute('UPDATE assistant_resolutions SET corrected_at=now() WHERE transfer=%s', (match['id'],))
        store.message(db,case['id'],'system','Вопрос передан повторно после уточнения туриста. '+text,False)
    return match


def public_excerpt(fragment):
    # Citations belong to the saved staff artifact, even when copied into the fragment.
    text = re.sub(r'\[([^\]]+)\]\(https?://[^)]+\)', r'\1', fragment['text'])
    text = re.sub(r'https?://\S+', '', text)
    for private in (fragment['title'], fragment['document_id']):
        text = re.sub(r'(?<!\w)' + re.escape(private) + r'(?!\w)', '', text, flags=re.IGNORECASE)
    return '\n'.join(line.strip() for line in text.splitlines() if line.strip(' \t:-[]()·')).strip()


def search(cfg,query,*,allow_late=False):
    kb=cfg['knowledge_base']
    headers={}
    if os.environ.get('VIAPOL_KB_TOKEN'):headers['Authorization']='Bearer '+os.environ['VIAPOL_KB_TOKEN']
    # Socket inactivity and the conversational deadline are independent.
    with httpx.Client(timeout=httpx.Timeout(connect=cfg['timeouts']['knowledge_base_initial_seconds'],
              read=cfg['timeouts']['knowledge_base_request_timeout_seconds'] if allow_late
                   else cfg['timeouts']['knowledge_base_deadline_seconds'],
              write=cfg['timeouts']['knowledge_base_deadline_seconds'],
              pool=cfg['timeouts']['knowledge_base_initial_seconds'])) as client:
        public_query = {key: query[key] for key in ("question", "route", "departure", "lang") if key in query}
        r=client.post(kb['api_url'],json=public_query,headers=headers);r.raise_for_status();items=r.json()[kb['contract']['results']]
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
    from .routing import staff_text
    db.execute('SELECT pg_advisory_xact_lock(909152)')
    current=db.execute('SELECT id FROM kb_incidents WHERE closed IS NULL FOR UPDATE').fetchone()
    if not current:current=db.execute('INSERT INTO kb_incidents DEFAULT VALUES RETURNING id').fetchone()
    db.execute('UPDATE kb_incidents SET good_count=0 WHERE id=%s',(current['id'],))
    new=db.execute('INSERT INTO kb_affected VALUES(%s,%s) ON CONFLICT DO NOTHING RETURNING case_id',(current['id'],c['id'])).fetchone()
    if new:
        if c['owner']:staff_text(db,c['owner'],c['id'],'Источник дополнительных сведений отвечает с задержкой.')
    for chat in administrator_chats(db,cfg):
        incident_card(db, current['id'], chat)


def incident_card(db, incident_id, chat):
    from .routing import queue

    state = db.execute("""
        SELECT i.closed,EXISTS(
            SELECT 1 FROM kb_queries q JOIN kb_affected a ON a.case_id=q.case_id
            WHERE a.incident=i.id AND q.state='late' AND q.started>=i.opened
        ) AS exceeded FROM kb_incidents i WHERE i.id=%s
    """, (incident_id,)).fetchone()
    affected = db.execute("SELECT case_id FROM kb_affected WHERE incident=%s ORDER BY case_id",
                          (incident_id,)).fetchall()
    label = "Работа восстановлена" if state['closed'] else "Задержка или ошибка запроса"
    if not state['closed'] and state['exceeded']:
        label += " · истёк срок ожидания в текущем ответе"
    references = ", ".join(f"№{row['case_id']}" for row in affected)
    limit = store.config(db)['transport']['message_characters']
    text = (f"Внешняя база знаний · {label}\nЗатронуто обращений: {len(affected)}\n" + references)[:limit]
    card = db.execute("SELECT * FROM kb_incident_cards WHERE incident=%s AND chat=%s FOR UPDATE",
                      (incident_id, chat)).fetchone()
    if card is None:
        command = queue(db, 'staff', chat, 'sendMessage', {'text': text}, admin_summary=True)
        db.execute("INSERT INTO kb_incident_cards(incident,chat,command,displayed) VALUES(%s,%s,%s,%s)",
                   (incident_id, chat, command, text))
    elif card['displayed'] != text:
        if card['telegram_message']:
            queue(db, 'staff', chat, 'editMessageText', {'text': text, 'message_id': card['telegram_message']},
                  admin_summary=True)
            changed = True
        else:
            changed = db.execute("""
                UPDATE outbox SET args=%s WHERE id IN (
                    SELECT id FROM outbox WHERE id=%s AND lease IS NULL AND status='ready' FOR UPDATE SKIP LOCKED
                ) RETURNING id
            """, (Jsonb({'text': text}), card['command'])).fetchone()
        if changed:
            db.execute("UPDATE kb_incident_cards SET displayed=%s WHERE incident=%s AND chat=%s",
                       (text, incident_id, chat))


def acknowledge_incident(db, command, message_id):
    card = db.execute("""
        UPDATE kb_incident_cards SET telegram_message=%s
        WHERE command=%s AND telegram_message IS NULL RETURNING incident,chat
    """, (message_id, command)).fetchone()
    if card:
        incident_card(db, card['incident'], card['chat'])


def record_probe(db, inc, successful, cfg):
    count = inc['good_count'] + 1 if successful else 0
    done = count >= cfg['knowledge_base']['recovery_success_count']
    db.execute('UPDATE kb_incidents SET good_count=%s,closed=CASE WHEN %s THEN now() ELSE NULL END WHERE id=%s',
               (count, done, inc['id']))
    if done:
        for chat in administrator_chats(db, cfg):
            incident_card(db, inc['id'], chat)
    return 'recovered' if done else 'checking'


def recovery_policy(cfg):
    kb = cfg["knowledge_base"]
    if source := source_policy(cfg):
        return store.digest(json.dumps([source, kb["recovery_probe_query"], kb["recovery_probe_document_id"],
                                       cfg["timeouts"]["knowledge_base_initial_seconds"]]))


def probe_recovery_source(cfg):
    policy = recovery_policy(cfg)
    kb = cfg["knowledge_base"]
    ok = False
    if policy:
        start = monotonic()
        try:
            items = search(cfg, {"question": kb["recovery_probe_query"]})
            ok = (any(item["document_id"] == kb["recovery_probe_document_id"] for item in items)
                  and monotonic() - start <= cfg["timeouts"]["knowledge_base_initial_seconds"])
        except (httpx.HTTPError, ValueError, TypeError, KeyError):
            pass
    return {"source": policy, "checked_at": datetime.now(UTC).isoformat(), "successful": ok}


def recover(db, cfg):
    policy = recovery_policy(cfg)
    if not policy:
        return "disabled"
    inc = db.execute("SELECT * FROM kb_incidents WHERE closed IS NULL FOR UPDATE").fetchone()
    if not inc:
        return "healthy"
    from . import source_mcp

    if source_mcp.enabled():
        import asyncio

        from . import domain_mcp

        try:
            result = asyncio.run(domain_mcp.call_tool("probe_knowledge", {}, {"probe_knowledge"},
                                 cfg["timeouts"]["knowledge_base_deadline_seconds"] + 2)).model_dump()
        except (ValueError, ExceptionGroup):
            current = store.config(db)
            if recovery_policy(current) == policy:
                record_probe(db, inc, False, current)
            return "unavailable"
    else:
        result = probe_recovery_source(cfg)
    current = store.config(db)
    if result["source"] != policy or recovery_policy(current) != policy:
        return "settings changed"
    return record_probe(db, inc, result["successful"], current)


def mark_late(query_id):
    with store.connect() as db:
        query = db.execute("UPDATE kb_queries SET state='late' WHERE id=%s AND state='pending' RETURNING case_id",
                           (query_id,)).fetchone()
        if not query:
            return
        incident = db.execute("""
            SELECT i.id FROM kb_incidents i JOIN kb_affected a ON a.incident=i.id
            WHERE i.closed IS NULL AND a.case_id=%s FOR UPDATE OF i
        """, (query['case_id'],)).fetchone()
        if incident:
            for chat in administrator_chats(db,store.config(db)):
                incident_card(db,incident['id'],chat)


def finish_late(query_id,future):
    from .routing import public,staff_text
    try:items=future.result()
    except Exception:items=[]
    with store.connect() as db:
        initial = db.execute('SELECT case_id FROM kb_queries WHERE id=%s',(query_id,)).fetchone()
        if not initial:
            return
        cfg = store.config(db)
        c=db.execute(f"SELECT c.* FROM cases c WHERE c.id=%s AND ({CASE_NOT_EXPIRED}) FOR UPDATE",
                     (initial['case_id'], *retention_parameters(cfg))).fetchone()
        if not c:
            return
        row=db.execute("SELECT * FROM kb_queries WHERE id=%s AND state IN ('pending','late') FOR UPDATE",(query_id,)).fetchone()
        if not row:
            return
        fragment = relevant(items, row["query"]) if current_source(cfg, row["query"]) else None
        selected=False
        last=db.execute("SELECT id,body FROM messages WHERE case_id=%s AND author='tourist' ORDER BY id DESC LIMIT 1",(c['id'],)).fetchone()
        if fragment and c['mode']!='closed' and last and (
            last['id']==row['turn_id'] or still_relevant(last['body'], fragment, row['query'])
        ):
            active = c["state"].get("chosen") or {}
            excerpt = public_excerpt(fragment)
            duplicate = excerpt and db.execute("""
                SELECT 1 FROM messages WHERE case_id=%s AND id>%s AND public
                    AND author IN ('ai','staff','admin') AND position(%s IN body)>0 LIMIT 1
            """, (c['id'], row['turn_id'], excerpt)).fetchone()
            if (excerpt and not duplicate and active.get("date") == row["query"]["departure"]
                    and active.get("route") == row["query"]["route"]):
                if c["owner"] and c["owner"] in set(cfg["staff"]["telegram_ids"]) | set(administrator_chats(db, cfg)):
                    staff_text(db,c['owner'],c['id'],excerpt,
                               [[{"text":"Основание ответа","callback_data":f"/kbsource {query_id}"}]])
                    selected=True
                elif not c["owner"]:
                    public(db,c,'ai',excerpt)
                    if c['mode'] == 'ai':
                        db.execute("""
                            UPDATE cases SET state=jsonb_set(state,'{handoff_addendum}',to_jsonb(%s::text))
                            WHERE id=%s
                        """, (excerpt, c['id']))
                    resolve_waiting_question(db,c,query_id,row['turn_id'],fragment,excerpt)
                    selected=True
        db.execute("UPDATE kb_queries SET state='done',completed=now(),selected=%s WHERE id=%s",(Jsonb(fragment) if selected else None,query_id))


def still_relevant(text, fragment, query):
    from .dialogue import ROUTES

    dates = set(re.findall(r'\b\d{4}-\d{2}-\d{2}\b', text))
    route_words = set(re.findall(r'\b\w+\b', text.casefold()))
    routes = {ROUTES[word] for word in route_words & ROUTES.keys()}
    expected_words = set(re.findall(r'\b\w+\b', query['route'].casefold()))
    expected_routes = {ROUTES[word] for word in expected_words & ROUTES.keys()}
    if (dates and dates != {query['departure']}) or not routes.issubset(expected_routes):
        return False
    return answers_followup(text, fragment, query['question'])


def source_policy(cfg):
    kb = cfg["knowledge_base"]
    if not kb["enabled"] or not kb["api_url"]:
        return None
    return store.digest(json.dumps([kb["api_url"], kb["contract"]], sort_keys=True))


def current_source(cfg, query):
    active = source_policy(cfg)
    return active is not None and query.get("_source_policy", active) == active


def begin(cfg, case, text):
    global _active_searches
    kb = cfg["knowledge_base"]
    policy = source_policy(cfg)
    if not policy:
        return None
    chosen = case["state"].get("chosen") or {}
    topic = topic_for(text)
    if not topic or not chosen.get("route") or not chosen.get("date"):
        return None
    query = {"question": topic, "route": chosen["route"], "departure": chosen["date"],
             "lang": case["lang"], "_source_policy": policy}
    started = monotonic()
    future = Future()
    with _search_lock:
        if _active_searches >= kb['max_concurrent_searches']:
            future.set_exception(httpx.PoolTimeout('Knowledge lookup capacity unavailable'))
            return query, future, started
        _active_searches += 1

    def run_search():
        global _active_searches
        try:
            items = search(cfg,query,allow_late=True)
            future.finished_at = monotonic()
            future.set_result(items)
        except Exception as error:
            future.set_exception(error)
        finally:
            with _search_lock:
                _active_searches -= 1

    Thread(target=run_search, name='viapol-knowledge-request', daemon=True).start()
    return query, future, started


def read_initial(cfg, pending):
    if pending is None:
        return None, False
    query, future, started = pending
    remaining = max(0, cfg["timeouts"]["knowledge_base_initial_seconds"] - (monotonic() - started))
    try:
        items = future.result(timeout=remaining)
        if getattr(future,'finished_at',started) - started > cfg['timeouts']['knowledge_base_initial_seconds']:
            return None, True
        return relevant(items, query), False
    except (TimeoutError, httpx.HTTPError, ValueError, KeyError, TypeError):
        return None, True


def persist(db, case, cfg, pending, fragment, delayed, answer_message, turn_id):
    if pending is None or not turn_id:
        return None
    query, future, started = pending
    ident = persist_observation(db, case, cfg, query, fragment, delayed, bool(not delayed and future.result()),
                                answer_message, turn_id)
    return watch_request(cfg, ident, future, started) if delayed else None


def persist_observation(db, case, cfg, query, fragment, delayed, probe_ok, answer_message, turn_id):
    ident = uuid.uuid4()
    if delayed:
        incident(db, case, cfg)
    elif probe_ok:
        inc = db.execute('SELECT * FROM kb_incidents WHERE closed IS NULL FOR UPDATE').fetchone()
        if inc:
            record_probe(db, inc, True, cfg)
    db.execute("""
        INSERT INTO kb_queries(id,case_id,turn_id,query,state,selected,answer_message)
        VALUES (%s,%s,%s,%s,%s,%s,%s)
    """, (ident,case["id"],turn_id,Jsonb(query),"pending" if delayed else "done",
          Jsonb(fragment) if fragment else None,answer_message))
    if fragment and (excerpt := public_excerpt(fragment)):
        resolve_waiting_question(db,case,ident,turn_id,fragment,excerpt)
    if fragment and case.get("owner"):
        from .routing import staff_text
        staff_text(db,case["owner"],case["id"],"Использованы дополнительные сведения.",
                   [[{"text":"Основание ответа","callback_data":f"/kbsource {ident}"}]])
    return ident


def watch_request(cfg, ident, future, started):
    def watch():
        remaining = max(0,cfg['timeouts']['knowledge_base_deadline_seconds'] - (monotonic() - started))
        deadline = Timer(remaining,mark_late,args=(ident,))
        deadline.daemon = True

        def finish(result):
            deadline.cancel()
            finish_late(ident,result)

        deadline.start()
        future.add_done_callback(finish)
    return watch


def staff_source(db, case, chat, raw):
    from .routing import staff_text

    row = db.execute("""
        SELECT id,selected,completed FROM kb_queries
        WHERE case_id=%s AND id::text=%s AND selected IS NOT NULL
    """, (case["id"], raw)).fetchone()
    if not row:
        staff_text(db, chat, case["id"], "Основание ответа недоступно.")
        return
    selected = row["selected"]
    staff_text(db, chat, case["id"], selected["title"] + "\n" + selected["text"],
               [[{"text": "Проверить актуальность", "callback_data": f"/kbcheck {row['id']}"}]])


def recheck(case_id, chat, reference):
    from .routing import staff_text

    with store.connect() as db:
        row = db.execute("""
            SELECT q.id,q.query,q.selected FROM kb_queries q JOIN topics t ON t.case_id=q.case_id
            WHERE q.id::text=%s AND q.case_id=%s AND t.staff_id=%s AND q.selected IS NOT NULL
        """, (reference,case_id,chat)).fetchone()
        cfg = store.config(db)
        if not row:
            return
        if not cfg["knowledge_base"]["enabled"]:
            staff_text(db,chat,case_id,"Не удалось подтвердить актуальность. Внешняя база знаний отключена.")
            return
        if not current_source(cfg, row["query"]):
            staff_text(db,chat,case_id,"Не удалось подтвердить актуальность. Подключение к источнику изменилось.")
            return
    try:
        items = search(cfg,row['query'])
        current = relevant([item for item in items if item['document_id'] == row['selected']['document_id']],row['query'])
        reason = 'Источник не вернул исходный фрагмент для этого выезда.'
    except (httpx.HTTPError, ValueError, TypeError, KeyError):
        current = None
        reason = 'Источник сейчас недоступен.'
    at = datetime.now(ZoneInfo(cfg['work_calendar']['timezone'])).strftime('%d.%m.%Y %H:%M %Z')
    with store.connect() as db:
        cfg = store.config(db)
        case = db.execute("SELECT * FROM cases WHERE id=%s FOR UPDATE", (case_id,)).fetchone()
        if not case or chat not in set(cfg['staff']['telegram_ids']) | set(administrator_chats(db,cfg)):
            return
        if not current_source(cfg, row["query"]):
            staff_text(db,chat,case_id,"Не удалось подтвердить актуальность. Подключение к источнику изменилось.")
            return
        if not current:
            staff_text(db,chat,case_id,f"{at}\nНе удалось подтвердить актуальность. {reason}")
        elif public_excerpt(current) == public_excerpt(row["selected"]):
            staff_text(db,chat,case_id,f"{at}\nФрагмент без изменений.")
        elif excerpt := public_excerpt(current):
            draft = store.message(db,case_id,'draft',excerpt,False,chat)
            db.execute('INSERT INTO kb_draft_sources VALUES (%s,%s)',(draft,row['id']))
            staff_text(db,chat,case_id,f"{at}\nФрагмент изменился.\n{current['text']}\n\nЧерновик уточнения:\n{excerpt}",
                       draft_buttons(draft))


def draft_buttons(draft):
    return [[{'text':'Редактировать черновик','callback_data':f'/kbedit {draft}'},
             {'text':'Отправить туристу','callback_data':f'/kbpublish {draft}'}]]


def edit_draft(db, case, chat, raw):
    from .routing import staff_text

    ident, _, text = raw.partition(' ')
    if not ident.isdecimal() or len(ident) > 18:
        return
    draft = db.execute("""
        SELECT m.id,m.body FROM messages m JOIN kb_draft_sources s ON s.message=m.id
        WHERE m.id=%s AND m.case_id=%s AND m.author='draft' AND m.actor=%s AND NOT m.public
    """,(int(ident),case['id'],chat)).fetchone()
    if not draft:
        return
    if not text.strip():
        staff_text(db,chat,case['id'],f"Чтобы изменить текст, отправьте в эту тему /kbedit {ident} Новый текст.")
        return
    cfg = store.config(db)
    if len(text) > cfg['transport']['message_characters']:
        staff_text(db,chat,case['id'],'Сократите черновик до одного сообщения.')
        return
    db.execute('UPDATE messages SET body=%s WHERE id=%s',(text.strip(),draft['id']))
    staff_text(db,chat,case['id'],'Черновик уточнения\n'+text.strip(),draft_buttons(draft['id']))


def publish_draft(db, case, chat, raw):
    from .routing import public, staff_text

    is_admin = chat in administrator_chats(db,store.config(db))
    if (case['owner'] != chat and not is_admin) or not raw.isdecimal() or len(raw)>18:
        return
    chosen = case['state'].get('chosen') or {}
    draft = db.execute("""
        UPDATE messages m SET author='draft_sent' FROM kb_draft_sources d JOIN kb_queries q ON q.id=d.query
        WHERE d.message=m.id AND m.id=%s AND m.case_id=%s AND m.author='draft' AND m.actor=%s AND NOT m.public
            AND q.query->>'route'=%s AND q.query->>'departure'=%s
        RETURNING m.body
    """,(int(raw),case['id'],chat,chosen.get('route'),chosen.get('date'))).fetchone()
    if draft:
        name = ('Viapol administrator' if is_admin else 'Viapol staff') if case['lang']=='en' else (
            'Администратор Виаполя' if is_admin else 'Сотрудник Виаполя')
        public(db,case,'admin' if is_admin else 'staff',name+' · '+draft['body'],actor=chat)
        staff_text(db,chat,case["id"],"Уточнение отправлено.")
