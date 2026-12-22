from concurrent.futures import Future
from datetime import UTC, datetime, timedelta
from os import getenv
from time import monotonic
from uuid import uuid4

import httpx
import pytest
from psycopg.types.json import Jsonb

from services.api.viapol import knowledge, routing, store
from tests.test_telegram_isolation import client as client  # noqa: PLC0414 - pytest fixture


@pytest.fixture(scope='module')
def configured_source():
    url = getenv('VIAPOL_KNOWLEDGE_ACCEPTANCE_URL')
    if not url:
        yield None
        return
    login = getenv('VIAPOL_KNOWLEDGE_ACCEPTANCE_LOGIN')
    password = getenv('VIAPOL_KNOWLEDGE_ACCEPTANCE_PASSWORD')
    if not login or not password:
        pytest.fail('Configure test administrator authentication for the selected API')
    with httpx.Client(base_url=url.rstrip('/') + '/admin/', auth=(login,password), timeout=30) as api:
        result = api.get('config')
        assert result.status_code == 200
        yield api if result.json()['values']['knowledge_base']['enabled'] else None


@pytest.fixture(autouse=True)
def select_source(request, configured_source):
    if configured_source is not None and request.node.name != 'test_configured_provider_contract':
        pytest.skip('The selected API has enabled its configured knowledge source')


def test_configured_provider_contract(configured_source):
    if configured_source is None:
        pytest.skip('The real knowledge source has not been selected')
    result = configured_source.post('knowledge/probe')
    assert result.status_code == 200
    assert result.json()['matching_fragments'] > 0


def test_quick_fragment_and_source_failure(monkeypatch):
    request = {"question": "lunch", "route": "Nesvizh", "departure": "2032-06-01"}
    expected = {"document_id": "DOC-19", "title": "June.docx", "text": "Lunch is included.",
                "route": "Nesvizh", "departure": "2032-06-01"}
    def handler(_):
        return httpx.Response(200, json={"fragments": [
            expected | {"departure_date": "2032-06-02", "text": "Lunch is extra."},
            expected | {"departure_date": request["departure"]},
        ]})

    original_client = httpx.Client
    monkeypatch.setattr(knowledge.httpx, "Client", lambda **kwargs: original_client(
        transport=httpx.MockTransport(handler), **kwargs))
    cfg = store.local_defaults(include_local=False)
    cfg["knowledge_base"]["api_url"] = "http://source.invalid/search"
    future = Future()
    future.set_result(knowledge.search(cfg, request))
    assert knowledge.read_initial(cfg, (request, future, monotonic())) == (expected, False)
    future = Future()
    future.set_exception(httpx.ConnectError("test source unavailable"))
    assert knowledge.read_initial(cfg, (request, future, monotonic())) == (None, True)


def test_partial_menu_information_does_not_close_the_question():
    fragment = {'text':'Lunch is included.'}
    assert knowledge.completes_question('Is lunch included?', fragment)
    assert not knowledge.completes_question('Is lunch included and is there a dairy-free option?', fragment)
    assert not knowledge.completes_question('Can I order dairy-free lunch?', fragment)
    assert not knowledge.completes_question('What time is the meeting point?', {
        'text':'The meeting point is at the station. Lunch is at 12:00.',
    })
    assert knowledge.completes_question('What time is the meeting point?', {'text':'The meeting point is at 09:30.'})


@pytest.mark.parametrize(("followup", "expected"), [
    ("Is there a vegetarian option?", True),
    ("Can we pick a date for Mir instead?", False),
])
def test_late_result_rechecks_current_question_and_hides_document(client, followup, expected):
    query_id = uuid4()
    request = {"question": "lunch", "route": "Nesvizh", "departure": "2032-06-01"}
    fragment = {"document_id": "DOC-19", "title": "June.docx",
                "text": "Lunch includes a vegetarian option.\n[June.docx](https://docs.invalid/DOC-19) DOC-19",
                "route": request["route"], "departure": request["departure"]}
    with store.connect() as db:
        case = store.channel_case(db, "telegram", "100", "en")
        case_id = case["id"]
        cfg = store.config(db)
        cfg["knowledge_base"].update(enabled=True, api_url="http://source.invalid/search")
        db.execute("UPDATE settings SET value=%s", (Jsonb(cfg),))
        db.execute("UPDATE cases SET state=%s WHERE id=%s", (Jsonb({"chosen": {
            "date": request["departure"], "route": request["route"],
        }}), case_id))
        turn = store.message(db, case_id, "tourist", "Is lunch included?")
        store.message(db, case_id, "tourist", followup)
        db.execute("INSERT INTO kb_queries(id,case_id,turn_id,query,state) VALUES(%s,%s,%s,%s,'pending')",
                   (query_id, case_id, turn, Jsonb(request)))
    result = Future()
    result.set_result([fragment])
    knowledge.finish_late(query_id, result)
    knowledge.finish_late(query_id, result)
    with store.connect() as db:
        messages = db.execute("SELECT body FROM messages WHERE case_id=%s AND author='ai'", (case_id,)).fetchall()
        source = db.execute("SELECT selected FROM kb_queries WHERE id=%s", (query_id,)).fetchone()
    assert messages == ([{"body": "Lunch includes a vegetarian option."}] if expected else [])
    assert source["selected"] == (fragment if expected else None)


def test_late_knowledge_does_not_postpone_inactivity_handoff(client):
    from services.api.viapol import jobs, routing

    query_id = uuid4()
    request = {"question": "lunch", "route": "Nesvizh", "departure": "2032-06-01"}
    state = {"phone": "+375 00 000 00 00", "chosen": {
        "date": request["departure"], "route": request["route"],
        "title": "Nesvizh", "price": "100 BYN", "seats": "6",
    }}
    with store.connect() as db:
        case = store.channel_case(db, "telegram", "100", "en")
        case_id = case["id"]
        cfg = store.config(db)
        cfg["team"]["administrator_telegram_ids"] = [800]
        cfg["knowledge_base"].update(enabled=True, api_url="http://source.invalid/search")
        db.execute("UPDATE settings SET value=%s", (Jsonb(cfg),))
        store.sync_staff(db, cfg)
        db.execute("UPDATE cases SET last_tourist=now()-interval '61 minutes' WHERE id=%s", (case_id,))
        tourist = store.message(db, case_id, "tourist", "Is lunch included?")
        db.execute("UPDATE messages SET created_at=now()-interval '61 minutes' WHERE id=%s", (tourist,))
        db.execute("INSERT INTO kb_queries(id,case_id,turn_id,query,state) VALUES(%s,%s,%s,%s,'pending')",
                   (query_id, case_id, tourist, Jsonb(request)))
        db.execute("ALTER TABLE messages ALTER COLUMN created_at SET DEFAULT now()-interval '60 minutes'")
        from services.api.viapol import delivery

        answer = routing.publish_turn(db, case, "Is lunch included?", cfg, {
            "profile": state, "reply": "Are there any dietary restrictions?", "asks_tourist": True,
        })
        delivery.record_public_delivery(db, answer, db.execute(
            "SELECT created_at FROM messages WHERE id=%s", (answer,)
        ).fetchone()["created_at"])
        db.execute("ALTER TABLE messages ALTER COLUMN created_at SET DEFAULT now()-interval '15 minutes'")

    fragment = request | {"document_id": "DOC-19", "title": "June menu",
                          "text": "Lunch includes a vegetarian option."}
    result = Future()
    result.set_result([fragment])
    knowledge.finish_late(query_id, result)
    with store.connect() as db:
        db.execute("ALTER TABLE messages ALTER COLUMN created_at SET DEFAULT now()")
        messages = db.execute("SELECT body, primary_answer FROM messages WHERE author='ai' ORDER BY id").fetchall()
        assert messages == [
            {"body": "Are there any dietary restrictions?", "primary_answer": True},
            {"body": fragment["text"], "primary_answer": False},
        ]
        cfg["handoff"]["tourist_inactivity_minutes"] = 120
        db.execute("UPDATE settings SET value=%s", (Jsonb(cfg),))
        assert jobs.run(db, "inactivity") == 1
        assert jobs.run(db, "inactivity") == 0
        assert db.execute("SELECT count(*) AS n FROM transfers WHERE case_id=%s", (case_id,)).fetchone()["n"] == 1
        summary = db.execute("SELECT args->>'text' AS text FROM outbox WHERE transfer IS NOT NULL").fetchone()
        assert fragment["text"] in summary["text"]


def test_disabling_knowledge_discards_the_completed_request(client):
    request = {"question": "lunch", "route": "Nesvizh", "departure": "2032-06-01"}
    query_id = uuid4()
    with store.connect() as db:
        case_id = store.channel_case(db, "telegram", "105", "en")["id"]
        state = {"chosen": {"date": request["departure"], "route": request["route"]}}
        db.execute("UPDATE cases SET state=%s WHERE id=%s", (Jsonb(state), case_id))
        tourist = store.message(db, case_id, "tourist", "Is lunch included?")
        request["_source_policy"] = "policy-at-start"
        db.execute("INSERT INTO kb_queries(id,case_id,turn_id,query,state) VALUES(%s,%s,%s,%s,'pending')",
                   (query_id, case_id, tourist, Jsonb(request)))

    result = Future()
    result.set_result([{"document_id": "DOC-19", "title": "June menu", "route": "Nesvizh",
                        "departure": "2032-06-01", "text": "Lunch includes a vegetarian option."}])
    knowledge.finish_late(query_id, result)
    with store.connect() as db:
        assert db.execute("SELECT state,selected FROM kb_queries WHERE id=%s", (query_id,)).fetchone() == {
            "state": "done", "selected": None,
        }
        assert db.execute("SELECT 1 FROM messages WHERE case_id=%s AND author='ai'", (case_id,)).fetchone() is None


def test_incident_edits_the_existing_administrator_message(client):
    with store.connect() as db:
        cfg = store.config(db)
        cfg["team"]["administrator_telegram_ids"] = [800]
        db.execute("UPDATE settings SET value=%s", (Jsonb(cfg),))
        first = store.channel_case(db, "telegram", "100", "en")
        second = store.channel_case(db, "telegram", "101", "ru")
        knowledge.incident(db, first, cfg)
        command = db.execute("SELECT id FROM outbox WHERE target=800").fetchone()
        knowledge.acknowledge_incident(db, command['id'], 70)
        knowledge.incident(db, second, cfg)
        knowledge.incident(db, second, cfg)
        for expected in ("checking", "recovered"):
            incident = db.execute("SELECT * FROM kb_incidents").fetchone()
            assert knowledge.record_probe(db, incident, True, cfg) == expected
        commands = db.execute("SELECT method,args FROM outbox WHERE target=800 ORDER BY id").fetchall()
    assert [command['method'] for command in commands] == ['sendMessage', 'editMessageText', 'editMessageText']
    assert all(command['args']['message_id'] == 70 for command in commands[1:])
    assert "Затронуто обращений: 2" in commands[-1]['args']['text']
    assert "Работа восстановлена" in commands[-1]['args']['text']


def test_resolved_question_updates_both_topics_and_corrected_deadline_uses_original(client):
    query_id, transfer_id = uuid4(), uuid4()
    question = 'Is lunch included?'
    checked = {'route':'Nesvizh','date':'2032-06-01','title':'Nesvizh','seats':'5','price':'180 BYN'}
    state = {'chosen':checked,'route':'Nesvizh'}
    opened = datetime.now(UTC) - timedelta(minutes=25)
    due_at = opened + timedelta(hours=1)
    with store.connect() as db:
        cfg = store.config(db)
        cfg["knowledge_base"].update(enabled=True, api_url="http://source.invalid/search")
        db.execute("UPDATE settings SET value=%s", (Jsonb(cfg),))
        case_id = store.channel_case(db, 'telegram', '103', 'en')['id']
        db.execute("UPDATE cases SET mode='waiting',state=%s WHERE id=%s", (Jsonb(state),case_id))
        db.execute("INSERT INTO staff(chat) VALUES(701),(702)")
        db.execute("""INSERT INTO transfers(id,case_id,opened,requested,due_at,revision)
                      VALUES(%s,%s,%s,%s,%s,1)""",
                   (transfer_id,case_id,opened,question,due_at))
        db.execute("INSERT INTO tasks(case_id,staff_id,kind) VALUES(%s,701,'reply'),(%s,702,'reply')", (case_id,case_id))
        db.execute("INSERT INTO transfer_recipients VALUES(%s,701),(%s,702)", (transfer_id,transfer_id))
        turn_id = store.message(db,case_id,'tourist',question)
        query = {'question':'lunch','route':checked['route'],'departure':checked['date']}
        db.execute("INSERT INTO kb_queries(id,case_id,turn_id,query,state) VALUES(%s,%s,%s,%s,'pending')",
                   (query_id,case_id,turn_id,Jsonb(query)))
    result = Future()
    result.set_result([{'document_id':'ref','title':'source','text':'Lunch is included.',
                        'route':checked['route'],'departure':checked['date']}])
    knowledge.finish_late(query_id,result)
    knowledge.finish_late(query_id,result)
    with store.connect() as db:
        notices = db.execute("""SELECT target FROM outbox WHERE case_id=%s AND bot='staff'
                                AND args->>'text' LIKE 'Вопрос решён%%' ORDER BY target""", (case_id,)).fetchall()
        assert notices == [{'target':701},{'target':702}]
        assert db.execute("SELECT 1 FROM tasks WHERE closed IS NULL").fetchone() is None
        assert db.execute("SELECT outcome FROM transfers WHERE id=%s", (transfer_id,)).fetchone() == {
            "outcome": "assistant_resolved",
        }
        case = db.execute('SELECT * FROM cases WHERE id=%s FOR UPDATE', (case_id,)).fetchone()
        assert case['mode'] == 'ai'
        corrected = 'I meant whether there is a dairy-free lunch?'
        routing.publish_turn(db,case,corrected,cfg,{
            'profile':state,'reply':'Staff will check the menu.','handoff':True,'handoff_request':corrected,
        })
        latest = db.execute('SELECT basis_at,due_at FROM transfers WHERE id<>%s', (transfer_id,)).fetchone()
        extra = timedelta(minutes=cfg['handoff']['reopened_question_extra_minutes'])
        assert latest == {'basis_at':due_at,'due_at':due_at+extra}
        assert db.execute("SELECT corrected_at FROM assistant_resolutions WHERE transfer=%s",
                          (transfer_id,)).fetchone()["corrected_at"] is not None


def test_source_recheck_keeps_original_and_sends_edited_correction_once(client, monkeypatch):
    query_id = uuid4()
    departure = {'route':'Nesvizh','date':'2032-06-01'}
    original = {'document_id':'ref','title':'source','text':'The meeting time is 09:00.',
                'route':departure['route'],'departure':departure['date']}
    query = {'question':'meeting time','route':departure['route'],'departure':departure['date']}
    with store.connect() as db:
        cfg = store.config(db)
        cfg['staff']['telegram_ids'] = [700]
        cfg["knowledge_base"].update(enabled=True, api_url="http://source.invalid/search")
        db.execute('UPDATE settings SET value=%s', (Jsonb(cfg),))
        db.execute('INSERT INTO staff(chat) VALUES(700)')
        case_id = store.channel_case(db,'telegram','103','en')['id']
        db.execute("UPDATE cases SET mode='human',owner=700,state=%s WHERE id=%s", (Jsonb({'chosen':departure}),case_id))
        db.execute('INSERT INTO topics(staff_id,case_id,thread) VALUES(700,%s,300)', (case_id,))
        turn = store.message(db,case_id,'tourist','What is the meeting time?')
        db.execute("""INSERT INTO kb_queries(id,case_id,turn_id,query,state,selected)
                      VALUES(%s,%s,%s,%s,'done',%s)""", (query_id,case_id,turn,Jsonb(query),Jsonb(original)))
    monkeypatch.setattr(knowledge, 'search', lambda cfg, body: [
        original | {'document_id':'unrelated','text':'The meeting time is 09:15.'},
        original | {'text':'The meeting time is 09:30.'},
    ])
    knowledge.recheck(case_id,700,str(query_id))
    with store.connect() as db:
        case = db.execute('SELECT * FROM cases WHERE id=%s FOR UPDATE', (case_id,)).fetchone()
        draft = db.execute('SELECT message FROM kb_draft_sources').fetchone()['message']
        assert db.execute("SELECT 1 FROM messages WHERE public AND author='staff'").fetchone() is None
        assert db.execute('SELECT selected FROM kb_queries WHERE id=%s', (query_id,)).fetchone()['selected'] == original
        knowledge.edit_draft(db,case,700,f'{draft} Please arrive at 09:30.')
        knowledge.publish_draft(db,case,700,str(draft))
        knowledge.publish_draft(db,case,700,str(draft))
        assert db.execute("SELECT body FROM messages WHERE public AND author='staff'").fetchall() == [
            {'body':'Viapol staff · Please arrive at 09:30.'},
        ]
