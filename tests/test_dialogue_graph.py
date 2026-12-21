"""Follow a validated proposal through the common graph and the MCP boundary."""

import json
from uuid import uuid4

import pytest
from psycopg.types.json import Jsonb

from services.api.viapol import dialogue, domain_mcp, store
from tests.test_case_context import client as client  # noqa: PLC0414
from tests.test_case_context import tools as tools  # noqa: PLC0414
from tests.test_model_privacy import configure_telegram_models
from tests.test_telegram_isolation import update
from tests.test_web_journey import new_session

DAY = "2032-01-03"
URL = "https://viapol.by/nesvizh.htm"
STAMP = "2031-12-25T11:00:00+03:00"


def observation(day=DAY, seats="2"):
    return domain_mcp.CatalogResult.model_validate({"rows": [{
        "key": "7", "title": "Несвиж", "url": URL, "date": day, "seats": seats,
        "price": "180 BYN", "cached": False, "source": URL, "checked": STAMP, "route": "Несвиж",
    }], "complete_sources": [URL]})


def channel_session(client, channel, lang):
    if channel == "telegram":
        with store.connect() as db:
            ident = store.channel_case(db, channel, "51", lang)["id"]

        def send(number, text):
            assert client.post("/internal/telegram/public/updates", json=update(number, 51, text)).is_success
    else:
        ident, headers = new_session(client, channel, lang)

        def send(number, text):
            assert client.post("/v1/messages", headers=headers, json={
                "case": ident, "lang": lang, "text": text, "operation": str(uuid4()),
            }).is_success
    return ident, send


@pytest.mark.parametrize("channel", ["telegram", "pwa", "widget"])
@pytest.mark.parametrize("lang", ["ru", "en"])
def test_one_graph_from_discovery_to_published_answer(client, tools, monkeypatch, channel, lang):
    configure_telegram_models()
    ident, send = channel_session(client, channel, lang)
    with store.connect() as db:
        db.execute("UPDATE cases SET state=%s WHERE id=%s",
                   (Jsonb({"chosen": {"url": URL, "title": "Несвиж", "route": "Несвиж"}}), ident))
    events = []
    flows = []
    invoke = dialogue._PrivateGraph.invoke
    call_tool = domain_mcp.call_tool

    def trace(self, turn):
        result = invoke(self, turn)
        flows.append(result["agenda"])
        return result

    async def call(name, args, *rest, **kw):
        events.append(name)
        return await call_tool(name, args, *rest, **kw)

    def model(settings, role, instruction, content):
        if role == "controller":
            return "SAFE"
        payload = json.loads(content)
        assert {"read_catalog", "read_program"} <= {tool["name"] for tool in payload["available_tools"]}
        events.append("plan")
        return json.dumps({"intent": "plan", "requested_results": ["program", "availability"],
                           "people": 2, "date_options": [{"start": DAY, "end": DAY}],
                           "tasks": [{"id": "places", "tool": "read_catalog", "arguments": {"start": DAY, "end": DAY}},
                                     {"id": "details", "tool": "read_program", "arguments": {"url": URL}}]})

    monkeypatch.setattr(dialogue._PrivateGraph, "invoke", trace)
    monkeypatch.setattr(domain_mcp, "call_tool", call)
    monkeypatch.setattr(dialogue, "_call_model", model)
    monkeypatch.setattr(dialogue.privacy, "entity_spans", lambda *args: [])
    monkeypatch.setattr(domain_mcp, "catalog_for_period", lambda query: observation())
    monkeypatch.setattr(domain_mcp, "published_program", lambda query: domain_mcp.ProgramObservation.model_validate({
        "source": URL, "checked_at": STAMP, "cached": False,
        "data": {"title": "Несвиж", "included": ["Admission included"], "description": []},
    }))
    send(1, "Что входит и есть ли два места 2032-01-03?" if lang == "ru" else "What is included and are there two seats on 2032-01-03?")
    assert events[:2] == ["read_case_context", "plan"]
    assert set(events[2:-1]) == {"read_program", "read_catalog"}
    assert events[-1] == "update_case_context"
    flow, = flows
    assert flow.request and flow.context and flow.channel == channel
    assert set(flow.completed) == {"details", "places"} and not flow.pending
    assert flow.sources["details"] == [(URL, STAMP)]
    assert flow.next_step == "publish"
    with store.connect() as db:
        assert db.execute("SELECT count(*) AS n FROM messages WHERE author='ai' AND primary_answer").fetchone()["n"] == 1


def test_confirmed_departure_published_once_if_description_expires(client, tools, monkeypatch):
    from threading import Event

    from services.api.viapol import agenda, turn_limits

    configure_telegram_models()
    ident, send = channel_session(client, "telegram", "ru")
    with store.connect() as db:
        db.execute("UPDATE cases SET state=%s WHERE id=%s",
                   (Jsonb({"chosen": {"url": URL, "title": "Несвиж", "route": "Несвиж"}}), ident))
    received = Event()
    receive = agenda.Agenda.receive
    call_tool = domain_mcp.call_tool

    def observe(flow):
        key = receive(flow)
        if flow.tasks[key].tool == "read_catalog":
            received.set()
        return key

    async def call(name, args, *rest, **kw):
        if name == "read_program":
            assert received.wait(5)
            raise turn_limits.Reached()
        return await call_tool(name, args, *rest, **kw)

    def model(settings, role, instruction, content):
        if role == "controller":
            return "SAFE"
        return json.dumps({"intent": "program_availability", "people": 2, "date_options": [{"start": DAY, "end": DAY}]})

    monkeypatch.setattr(agenda.Agenda, "receive", observe)
    monkeypatch.setattr(dialogue, "_call_model", model)
    monkeypatch.setattr(dialogue.privacy, "entity_spans", lambda *args: [])
    monkeypatch.setattr(domain_mcp, "catalog_for_period", lambda _: observation())
    monkeypatch.setattr(domain_mcp, "call_tool", call)
    send(1, "Что входит и есть ли два места на субботу?")
    with store.connect() as db:
        answer, = db.execute("SELECT body FROM messages WHERE case_id=%s AND primary_answer", (ident,))
        assert DAY in answer["body"] and "не удалось" in answer["body"]
        card, = db.execute("""
            SELECT o.args,c.state,c.selection_version,o.selection_version AS delivered_version
            FROM outbox o JOIN cases c ON c.id=o.case_id
            WHERE o.case_id=%s AND o.bot='public' AND o.args ? 'published_card'
        """, (ident,))
        option, = card["state"]["options"]
        assert card["delivered_version"] == card["selection_version"]
        assert option["date"] == DAY and option["key"] == card["args"]["published_card"]["key"]
        assert card["args"]["reply_markup"]["inline_keyboard"][0][0]["callback_data"] == "pick:" + option["key"]


def test_revised_date_keeps_the_description_but_not_old_availability(client, tools, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    configure_telegram_models()
    ident, send = channel_session(client, "telegram", "ru")
    with store.connect() as db:
        db.execute("UPDATE cases SET state=%s WHERE id=%s",
                   (Jsonb({"chosen": {"url": URL, "title": "Несвиж", "route": "Несвиж"}}), ident))
    waiting, release = Event(), Event()
    days, programs = [], []
    revised = "2032-01-10"

    def model(settings, role, instruction, content):
        if role == "controller":
            return "SAFE"
        correcting = revised in content
        day = revised if correcting else DAY
        return json.dumps({"intent": "plan" if correcting else "program_availability", "same_search": True,
                           "people": 2, "date_options": [{"start": day, "end": day}]})

    def catalogue(query):
        days.append(query.start)
        if query.start == DAY:
            waiting.set()
            assert release.wait(10)
        return observation(query.start, "2" if query.start == DAY else "1")

    def program(query):
        programs.append(query.url)
        return domain_mcp.ProgramObservation.model_validate({
            "source": URL, "checked_at": STAMP, "cached": False,
            "data": {"title": "Несвиж", "included": ["Admission included"], "description": []},
        })

    monkeypatch.setattr(dialogue, "_call_model", model)
    monkeypatch.setattr(dialogue.privacy, "entity_spans", lambda *args: [])
    monkeypatch.setattr(domain_mcp, "catalog_for_period", catalogue)
    monkeypatch.setattr(domain_mcp, "published_program", program)
    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(send, 1, "Что входит в Несвиж и есть ли 2 места 2032-01-03?")
        try:
            assert waiting.wait(8)
            send(2, "Перенесите на " + revised)
        finally:
            release.set()
        future.result(timeout=15)
    assert days == [DAY, revised] and programs == [URL]
    with store.connect() as db:
        answers = db.execute("SELECT body FROM messages WHERE primary_answer AND author='ai'").fetchall()
        assert len(answers) == 1 and revised in answers[0]["body"] and DAY not in answers[0]["body"]
        assert not db.execute("SELECT 1 FROM outbox WHERE args ? 'published_card'").fetchone()


def test_dependencies_release_a_ready_task_while_an_unrelated_read_is_pending():
    from threading import Event

    from services.api.viapol.agenda import Agenda

    flow = Agenda.start({"cfg": {}})
    slow = flow.add("read_comparison", {"url": "https://example.org"})
    early = flow.add("read_catalog", {})
    later = flow.add("read_program", {"url": URL}, [early.id])
    blocked = Event()
    started = []

    def execute(task):
        started.append(task.id)
        if task == slow:
            assert blocked.wait(4)
        return task.id

    try:
        flow.dispatch(execute)
        assert flow.receive() == early.id
        assert later.id not in started
        flow.dispatch(execute)
        assert flow.receive() == later.id
        assert slow.id in flow.pending
    finally:
        blocked.set()
        flow.close()


def test_combined_reply_to_telegram_card_uses_its_program_and_early_progress(client, tools, monkeypatch):
    from services.api.viapol import routing

    configure_telegram_models()
    with store.connect() as db:
        case = store.channel_case(db, "telegram", "51", "ru")
        card = dialogue._option(observation().rows[0].model_dump())
        routing.publish_turn(db, case, "", store.config(db), {"profile": {"options": [card], "contact_offered": True},
                                                            "reply": "Выезд", "cards": [card.copy()]})
    base = "/internal/telegram/public"
    for ident in (41, 42):
        cmd = client.post(base + "/next").json()
        receipt = {"lease": cmd["lease"], "message_id": ident}
        assert client.post(f"{base}/{cmd['id']}/begin", json=receipt).json()["send"]
        assert client.post(f"{base}/{cmd['id']}/ack", json=receipt).json()["sent"]
    observed = []

    def model(settings, role, instruction, content):
        if role == "controller":
            return "SAFE"
        with store.connect() as db:
            observed.append(db.execute("SELECT phase FROM inbox WHERE NOT done").fetchone()["phase"])
        return json.dumps({"intent": "program_availability", "people": 2, "date_options": [{"start": DAY, "end": DAY}]})

    monkeypatch.setattr(dialogue, "_call_model", model)
    monkeypatch.setattr(dialogue.privacy, "entity_spans", lambda *args: [])
    monkeypatch.setattr(domain_mcp, "catalog_for_period", lambda _: observation())
    monkeypatch.setattr(domain_mcp, "published_program", lambda query: domain_mcp.ProgramObservation.model_validate({
        "source": query.url, "checked_at": STAMP, "cached": False,
        "data": {"title": "Несвиж", "included": ["Входной билет включён"], "description": []},
    }))
    incoming = update(501, 51, "Что входит и есть ли два места на субботу?")
    incoming["message"]["reply_to_message"] = {"message_id": 42}
    client.post(base + "/updates", json=incoming).raise_for_status()
    assert observed == ["searching"]
    with store.connect() as db:
        body = db.execute("""
            SELECT body FROM messages WHERE author='ai' AND primary_answer ORDER BY id DESC LIMIT 1
        """).fetchone()["body"]
        assert DAY in body and "Входной билет включён" in body and "хватает" in body
