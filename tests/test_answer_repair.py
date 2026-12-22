"""AE179. Bind a rejected statement and its replacement to the same departure."""
import json

import pytest
from psycopg.types.json import Jsonb

from services.api.viapol import (
    assessment,
    dialogue,
    privacy,
    programs,
    store,
    turn_limits,
)
from tests.test_dialogue_graph import STAMP, URL, observation
from tests.test_model_privacy import audit_results, openai_turn, provider, turn
from tests.test_telegram_isolation import client as client  # noqa: PLC0414


@pytest.mark.parametrize("recover", [True, False])
def test_keep_independent_parts_and_recheck_whole_answer(monkeypatch, caplog, recover):
    t = turn("en")
    t["profile"] = {}
    card = observation().rows[0].model_dump()
    details = {URL: {"source": URL, "checked_at": STAMP, "included": ["Lunch is included."],
                     "description": ["A potter demonstrates the process."]}}
    monkeypatch.setattr(privacy, "entity_spans", lambda *_: [])
    accepted = "Lunch is included."
    unsupported = "You will make your own vase."
    fixed = "A demonstration is listed. Hands-on participation is unconfirmed."
    requests = []
    checks = []

    def respond(body):
        data = json.loads(body["messages"][-1]["content"])
        if "claims" in data:
            rows = data["claims"][0]["statements"]
            checks.append([row["answer"] for row in rows])
            if unsupported in checks[-1]:
                return json.dumps({"supported": False, "issues": [
                    {"ref": rows[-1]["ref"], "part": 2, "condition": 1, "reason": "promise"}]})
            return '{"supported":true}'
        requests.append(data)
        ref = data["candidates"][0]["ref"]
        first = {"ref": ref, "condition": 1, "part": 1, "quote": accepted, "status": "confirmed", "answer": accepted}
        second = first | {"part": 2, "quote": "A potter demonstrates the process.", "status": "partial",
                          "answer": fixed if recover and len(requests) > 1 else unsupported}
        return json.dumps({"results": [first, second] if len(requests) == 1 else [second]})

    with provider(monkeypatch, answer=respond) as calls, turn_limits.scope(t["cfg"]) as budget:
        result = assessment.explain(t, [card], details, "Is lunch included and can I try pottery?")
        assert 3 <= budget.used["models"] <= 8
    assert result and result[1] == "primary"
    answer = result[0][0]
    assert accepted in answer and unsupported not in answer
    assert (fixed in answer) == recover
    assert checks[0] == [accepted, unsupported]
    assert checks[-1] == ([accepted, fixed] if recover else [accepted])
    assert "promise" in audit_results(caplog) and "repair" in audit_results(caplog)
    assert all("promise" in str(item["correction"]) and unsupported not in str(item) for item in requests[1:])
    assert all(body["model"] != "reserve" for _, _, body in calls)


def test_repair_rejects_invented_field_and_only_exposes_known_type(monkeypatch):
    monkeypatch.setattr(privacy, "entity_spans", lambda *_: [])
    responses = iter(['{"intent":"plan","people":"two"}', '{"intent":"plan","arbitrary_field":0}',
                      '{"intent":"plan","people":2}'])
    with provider(monkeypatch, answer=lambda _: next(responses)) as calls:
        result = dialogue.interpret_telegram(openai_turn())
    assert result["profile"]["people"] == 2
    repairs = [json.loads(body["messages"][-1]["content"])["correction"] for _, _, body in calls[-2:]]
    assert repairs[0] == {"reason": "wrong_type", "field": "people", "expected": "integer"}
    assert "arbitrary_field" not in str(repairs)


def test_newer_program_revision_invalidates_prepared_answer(client):
    with store.connect() as db:
        db.execute("INSERT INTO program_snapshots VALUES (%s,%s,%s)", (URL, STAMP, Jsonb({"title": "Old"})))
        turn = {"program_versions": {URL: STAMP}}
        assert programs.current_versions(db, turn)
        assert not programs.current_versions(db, {"program_versions": {URL + "missing": STAMP}})
        db.execute("UPDATE program_snapshots SET checked=checked+interval '1 second', data=%s WHERE url=%s",
                   (Jsonb({"title": "New"}), URL))
        assert not programs.current_versions(db, turn)


def test_unconfirmed_claim_reloads_exact_program_once(monkeypatch):
    from services.api.viapol import agenda, catalog_workflow, domain_mcp

    t = turn("en")
    t.update(profile={}, context_read=True, agenda=agenda.Agenda.start(t))
    card = observation().rows[0].model_dump()
    t["agenda"].evidence["programs"] = {URL: "program"}
    data = {"source": URL, "checked_at": STAMP, "included": [], "description": ["Old walk."]}
    monkeypatch.setattr(privacy, "entity_spans", lambda *_: [])
    reads = []

    def refresh(turn, name, arguments):
        reads.append((name, arguments))
        return domain_mcp.ProgramObservation.model_validate({
            "source": URL, "checked_at": "2031-12-25T12:00:00+03:00", "cached": False, "snapshot": True,
            "data": {"title": "Trip", "description": ["Walking is optional."], "included": []}})

    def respond(body):
        payload = json.loads(body["messages"][-1]["content"])
        if "claims" in payload:
            claim = payload["claims"][0]["statements"][0]
            if "optional" in claim["answer"]:
                return '{"supported":true}'
            return json.dumps({"supported": False, "issues": [
                {"ref": claim["ref"], "condition": 1, "part": 1, "reason": "unconfirmed"}]})
        candidate = payload["candidates"][0]
        fresh = "Walking is optional." in candidate["evidence"]
        return json.dumps({"results": [{"ref": candidate["ref"], "condition": 1,
            "status": "confirmed" if fresh else "unknown", "quote": 2 if fresh else "",
            "answer": "Walking is optional." if fresh else "Not specified."}]})

    monkeypatch.setattr(catalog_workflow, "read", refresh)
    with provider(monkeypatch, answer=respond), turn_limits.scope(t["cfg"]):
        result = assessment.explain(t, [card], {URL: data}, "Can I skip the walk?")
    assert reads == [("read_program", {"url": URL})]
    assert result == (["Walking is optional."], "primary")
    assert list(t["agenda"].program_snapshots) == [URL]
    assert t["agenda"].program_snapshots[URL].checked_at == "2031-12-25T12:00:00+03:00"


def test_rejected_card_claim_can_be_corrected_before_ranking(monkeypatch):
    t = turn("en")
    t["profile"] = {"interests": ["Pottery"]}
    card = observation().rows[0].model_dump()
    quote = "A demonstration is listed."
    details = {URL: {"source": URL, "checked_at": STAMP, "cached": False, "description": [quote]}}
    monkeypatch.setattr(privacy, "entity_spans", lambda *_: [])
    calls = []

    def respond(body):
        payload = json.loads(body["messages"][-1]["content"])
        if "claims" in payload:
            return json.dumps({"supported": len(calls) > 1})
        calls.append(payload)
        return json.dumps({"results": [{"condition": 1, "ref": payload["candidates"][0]["ref"],
            "status": "partial", "quote": quote, "answer": quote if len(calls) > 1 else "You will make a vase."}]})

    with provider(monkeypatch, answer=respond), turn_limits.scope(t["cfg"]):
        cards, _ = assessment.shortlist(t, [card], details, assessment.wishes(t))
    assert cards[0]["matches"][0]["answer"] == quote
    assert len(calls) == 2 and calls[-1]["correction"] == "unsupported_claim"


def test_concurrent_reader_can_only_advance_timestamp_of_identical_content(client):
    from services.api.viapol import agenda, domain_mcp, handoff_mcp

    case = {"id": 1, "assignment_version": 1, "selection_version": 1, "mode": "ai", "state": {}}
    item = {"seq": "1", "bot": "web", "attempt_id": "attempt"}
    flow = agenda.Agenda.start(turn("en"))
    record = domain_mcp.ProgramObservation.model_validate({
        "source": URL, "checked_at": STAMP, "cached": False, "snapshot": True,
        "data": {"title": "Trip", "description": ["Walking optional."], "included": ["Lunch"]}})
    flow.completed["read_program"] = record
    _, staged = handoff_mcp.prepare(case, item, {"agenda": flow}, False, None, None, False)
    with store.connect() as db:
        db.execute("INSERT INTO program_snapshots VALUES (%s,%s,%s)", (URL, STAMP, Jsonb(record.data.model_dump())))
        assert programs.current_versions(db, staged.turn)
        db.execute("UPDATE program_snapshots SET checked=checked+interval '1 second'")
        assert programs.current_versions(db, staged.turn)
        db.execute("UPDATE program_snapshots SET data=jsonb_set(data,'{included}','[]')")
        assert not programs.current_versions(db, staged.turn)
        db.execute("UPDATE program_snapshots SET checked=%s", (STAMP,))
        assert not programs.current_versions(db, staged.turn)
        db.execute("UPDATE program_snapshots SET checked=checked-interval '1 second',data=%s",
                   (Jsonb(record.data.model_dump()),))
        assert not programs.current_versions(db, staged.turn)
