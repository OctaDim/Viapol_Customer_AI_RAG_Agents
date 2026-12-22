"""AE189. Keep unfinished work independent of queue receipts and UI language."""
from datetime import UTC, datetime

import pytest
from psycopg.types.json import Jsonb

from services.api.viapol import domain_mcp, ingress, store, turn_limits
from tests.test_case_context import client as client  # noqa: PLC0414
from tests.test_case_context import tools as tools  # noqa: PLC0414
from tests.test_contextual_questions import install
from tests.test_dialogue_graph import DAY, channel_session, observation
from tests.test_telegram_isolation import update

INITIAL = {"duration_days": 1, "start": DAY, "end": DAY, "people": 2,
           "options": [observation().rows[0].model_dump()]}
EDIT = {"intent": "plan", "clear": ["duration_days"], "requested_results": ["departures"]}
AGAIN = {"intent": "plan", "resume_request": 1, "message_language": "en"}


def setup_case(client, monkeypatch, answers):
    install(monkeypatch, lambda *_: answers.pop(0))
    ident, send = channel_session(client, "telegram", "ru")
    with store.connect() as db:
        db.execute("UPDATE cases SET state=%s WHERE id=%s", (Jsonb(INITIAL), ident))
    return ident, send


def snapshot(ident):
    with store.connect() as db:
        case = db.execute("SELECT * FROM cases WHERE id=%s", (ident,)).fetchone()
        events = [r["event"] for r in db.execute(
            "SELECT event FROM inbox WHERE case_id=%s AND work_text IS NOT NULL ORDER BY created_at", (ident,))]
        return case, events


def test_crash_after_ack_preserves_edit_and_recovery_does_not_reapply_it(client, tools, monkeypatch):
    answers = [EDIT, EDIT | {"people": 9}]
    ident, _ = setup_case(client, monkeypatch, answers)
    with store.connect() as db:
        ingress.accept(db, "public", update(1, 51, "Уберите ограничение длительности"))
    initial, queued = snapshot(ident)
    item = ingress.claim("public", stream="51")
    original = domain_mcp.call_tool

    async def interrupt(name, *args, **kwargs):
        if name == "read_catalog":
            raise ConnectionError()
        return await original(name, *args, **kwargs)

    monkeypatch.setattr(domain_mcp, "call_tool", interrupt)
    with pytest.raises(ConnectionError):
        ingress.execute(item)
    case, running = snapshot(ident)
    assert "duration_days" not in case["state"]
    assert queued[0]["work"]["state"] == "waiting"
    assert running[0]["work"]["state"] == "running"
    assert running[0]["work"]["changed"] == ["duration_days"]
    assert case["selection_version"] == initial["selection_version"] + 1
    ingress.fail(item)
    assert snapshot(ident)[1][0]["work"]["state"] == "interrupted"
    monkeypatch.setattr(domain_mcp, "call_tool", original)
    monkeypatch.setattr(domain_mcp, "catalog_for_period", lambda _: observation())
    with store.connect() as db:
        db.execute("UPDATE inbox SET next_attempt=NULL")
    assert ingress.process_one("public", stream="51")["processed"]
    restored, events = snapshot(ident)
    assert events[0]["work"]["state"] == "completed"
    assert events[0]["work"]["changed"] == ["duration_days"]
    assert len(answers) == 1 and restored["state"]["people"] == 2
    assert restored["selection_version"] == case["selection_version"]
    assert events[0]["dialogue_usage"]["reads"] > running[0]["dialogue_usage"]["reads"]
    with store.connect() as db:
        assert db.execute("SELECT count(*) n FROM messages WHERE body LIKE 'Снял ограничение%%'").fetchone()["n"] == 1


@pytest.mark.parametrize("replace", [True, False])
def test_new_question_then_retry_or_change_dates(client, tools, monkeypatch, replace):
    day = "2032-02-01"
    next_step = {"intent": "plan", "date_options": [{"start": day, "end": day}]} if replace else AGAIN
    ident, send = setup_case(client, monkeypatch, [EDIT, {"intent": "company"}, next_step])
    calls = []
    original = domain_mcp.call_tool

    async def interrupt(name, *args, **kwargs):
        if name == "read_catalog":
            calls.append(name)
            if len(calls) == 1:
                raise turn_limits.Reached()
        return await original(name, *args, **kwargs)

    monkeypatch.setattr(domain_mcp, "call_tool", interrupt)
    monkeypatch.setattr(domain_mcp, "catalog_for_period", lambda _: observation(day if replace else DAY))
    send(1, "Снимите ограничение по длительности")
    send(2, "Расскажите о компании")
    case, events = snapshot(ident)
    assert len(calls) == 1 and "duration_days" not in case["state"]
    assert events[0]["work"]["state"] == "interrupted"
    assert events[1]["work"]["state"] == "completed"
    send(3, "Поедем 1 февраля" if replace else "Please try again.")
    final, events = snapshot(ident)
    assert len(calls) == 2
    assert events[0]["work"]["state"] == ("cancelled" if replace else "completed")
    assert events[2]["work"]["state"] == "completed"
    assert events[2]["work"]["origin"] == events[2 if replace else 0]["public_input_id"]
    assert final["state"]["start"] == (day if replace else DAY)
    assert final["selection_version"] == case["selection_version"] + int(replace)
    assert events[0]["dialogue_usage"] != events[2]["dialogue_usage"]
    if not replace:
        assert final["state"]["communication_lang"] == "en"


def test_partial_program_does_not_repeat_description_when_only_seats_remain(client, tools, monkeypatch):
    from threading import Event

    from services.api.viapol import agenda
    from tests.test_dialogue_graph import STAMP, URL

    ident, send = setup_case(client, monkeypatch, [{"intent": "program_availability"}, AGAIN])
    with store.connect() as db:
        db.execute("UPDATE cases SET state=state || %s WHERE id=%s",
                   (Jsonb({"chosen": INITIAL["options"][0]}), ident))
    original = domain_mcp.call_tool
    receive = agenda.Agenda.receive
    seen = Event()
    calls = []

    def observe(flow):
        key = receive(flow)
        if flow.tasks[key].tool == "read_program":
            seen.set()
        return key

    async def interrupt(name, *args, **kwargs):
        calls.append(name)
        if name == "read_catalog" and calls.count(name) == 1:
            assert seen.wait(5)
            raise turn_limits.Reached()
        return await original(name, *args, **kwargs)

    monkeypatch.setattr(agenda.Agenda, "receive", observe)
    monkeypatch.setattr(domain_mcp, "call_tool", interrupt)
    monkeypatch.setattr(domain_mcp, "catalog_for_period", lambda _: observation())
    monkeypatch.setattr(domain_mcp, "published_program", lambda _: domain_mcp.ProgramObservation.model_validate({
        "source": URL, "checked_at": STAMP, "cached": False,
        "data": {"title": "Несвиж", "included": ["Входной билет включён"], "description": []}}))
    send(1, "Что входит и хватит ли нам мест?")
    first = snapshot(ident)[1][0]["work"]
    assert first["state"] == "partial" and first["parts"] == {"program": "completed", "availability": "partial"}
    send(2, "Please try again")
    case, events = snapshot(ident)
    assert calls.count("read_program") == 1 and calls.count("read_catalog") == 2
    assert case["state"]["options"][0]["url"] == URL
    assert all(event["work"]["state"] == "completed" for event in events)
    with store.connect() as db:
        answer = db.execute("SELECT body FROM messages WHERE id=%s", (events[-1]["work"]["published"][-1],)).fetchone()
    assert DAY in answer["body"] and "Входной билет" not in answer["body"]


def test_retry_cannot_inject_an_edit_or_reopen_completed_work(client, tools, monkeypatch):
    ident, send = setup_case(client, monkeypatch, [EDIT, *[AGAIN | {"people": 9}] * 4])
    monkeypatch.setattr(domain_mcp, "catalog_for_period", lambda _: observation())
    send(1, "Снимите ограничение")
    send(2, "Проверьте ещё раз")
    case, events = snapshot(ident)
    assert case["state"]["people"] == 2 and events[0]["work"]["state"] == "completed"
    assert events[1]["work"]["state"] == "interrupted"


def test_structured_retry_with_new_conditions_is_rejected():
    from services.api.viapol import unfinished

    work = unfinished.Work(origin=1, state="interrupted", parts={"departures": "interrupted"},
                           selection=1, assignment=1)
    turn = {"profile": INITIAL, "unfinished": [unfinished.Pending(work=work, question="Previous question")]}
    assert not unfinished.resume(turn, {"intent": "plan", "resume_request": 1, "profile": INITIAL | {"people": 8}})


def test_answer_to_group_question_returns_to_selected_departure(monkeypatch):
    from services.api.viapol import catalog_workflow, dialogue, privacy, source_mcp
    from tests.test_model_privacy import provider, turn

    t = turn()
    t.update(profile={"options": INITIAL["options"], "pending_clarification": {
        "missing": ["people"], "departure_key": "7", "task": "choose", "question": "Сколько вас?"}},
        context_read=True, text="Нас двое", model_messages=[("Нас двое", datetime.now(UTC))])
    monkeypatch.setattr(privacy, "entity_spans", lambda *_: [])
    monkeypatch.setattr(source_mcp, "enabled", lambda: True)
    monkeypatch.setattr(catalog_workflow, "definitions", lambda _: [])
    with provider(monkeypatch, answer='{"intent":"plan","people":2}'):
        result = dialogue.build_graph(None).invoke(t)
    assert result["profile"]["people"] == 2
    assert not result.get("handoff") and result["actions"][0]["action"] == "pick:7"
    assert DAY in result["reply"]


def test_controller_failure_does_not_reopen_old_reads(client, tools, monkeypatch):
    from services.api.viapol import dialogue

    ident, send = setup_case(client, monkeypatch, [EDIT])
    original = domain_mcp.call_tool
    reads = []

    async def interrupt(name, *args, **kwargs):
        if name == "read_catalog":
            reads.append(name)
            raise turn_limits.Reached()
        return await original(name, *args, **kwargs)

    monkeypatch.setattr(domain_mcp, "call_tool", interrupt)
    send(1, "Уберите ограничение по длительности")
    monkeypatch.setattr(dialogue, "_controllers_approve", deny)
    send(2, "Попробуйте ещё раз")
    _, events = snapshot(ident)
    assert reads == ["read_catalog"]
    assert [event["work"]["state"] for event in events] == ["interrupted", "interrupted"]


async def deny(*args, **kwargs):
    return False


@pytest.mark.parametrize("allowed", [False, True])
def test_retry_gate_precedes_interpretation_and_catalogue(client, tools, monkeypatch, allowed):
    from services.api.viapol import dialogue

    answers = [EDIT, AGAIN]
    ident, send = setup_case(client, monkeypatch, answers)
    original = domain_mcp.call_tool
    controls, reads = [], []

    async def interrupt(name, *args, **kwargs):
        if name == "read_catalog":
            reads.append(name)
            if len(reads) == 1:
                raise turn_limits.Reached()
        return await original(name, *args, **kwargs)

    async def controller(*args, **kwargs):
        controls.append(allowed)
        return allowed

    monkeypatch.setattr(domain_mcp, "call_tool", interrupt)
    monkeypatch.setattr(domain_mcp, "catalog_for_period", lambda _: observation())
    send(1, "Уберите ограничение по длительности")
    assert answers == [AGAIN] and len(reads) == 1
    monkeypatch.setattr(dialogue, "_controllers_approve", controller)
    send(2, "Please try again")
    assert controls and len(reads) == 1 + int(allowed)
    assert answers == ([] if allowed else [AGAIN])
    assert snapshot(ident)[1][-1]["work"]["state"] == ("completed" if allowed else "interrupted")
