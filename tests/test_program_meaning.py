import json
from datetime import UTC, datetime

import pytest

from services.api.viapol import (
    catalog_workflow,
    dialogue,
    domain_mcp,
    privacy,
    source_mcp,
    store,
)
from tests.test_case_context import client as client  # noqa: PLC0414
from tests.test_case_context import tools as tools  # noqa: PLC0414
from tests.test_contextual_questions import install, state
from tests.test_dialogue_graph import STAMP, URL, channel_session, observation
from tests.test_model_privacy import provider


@pytest.mark.parametrize("mode", ["en", "ru", "promise", "wrong", "blocked"])
def test_semantic_answer_requires_support(monkeypatch, mode):
    cfg = store.local_defaults(include_local=False)
    cfg["models"]["primary"].update(name="dialogue", url="http://primary.invalid/v1")
    cfg["models"]["controller"].update(name="privacy")
    cfg["models"]["fallback"].update(name="reserve", url="http://fallback.invalid/v1")
    monkeypatch.setattr(privacy, "entity_spans", lambda *_: [])
    monkeypatch.setattr(source_mcp, "enabled", lambda: True)
    monkeypatch.setattr(catalog_workflow, "definitions", lambda _: [])
    quote = "Гончар демонстрирует работу на круге."
    monkeypatch.setattr(catalog_workflow, "read", lambda *_: domain_mcp.ProgramObservation.model_validate({
        "source": URL, "checked_at": STAMP, "cached": False,
        "data": {"title": "Несвиж", "description": ["Встреча группы.", quote], "included": []}}))
    text = "Смогу сам сделать вазу?" if mode == "ru" else "Can I make a vase myself?"
    answer = ("Гончар показывает работу. Участие гостей не подтверждено." if mode == "ru"
              else "The potter demonstrates the craft. Hands-on participation is unconfirmed.")
    if mode == "promise":
        answer = "Every guest can make a vase."
    calls = []

    def model(body):
        data = json.loads(body["messages"][-1]["content"])
        calls.append(data)
        if "candidates" in data:
            return json.dumps({"results": [{"condition": 1, "ref": data["candidates"][0]["ref"],
                                            "status": "partial", "quote": "invented" if mode == "wrong" else quote,
                                            "answer": answer}]})
        if "claims" in data:
            return json.dumps({"supported": mode != "promise"})
        return json.dumps({"intent": "program", "program_detail": "вазу" if mode == "ru" else "vase"})

    def controller(body):
        return "BLOCK" if mode == "blocked" and quote in body["messages"][-1]["content"] else "SAFE"

    with provider(monkeypatch, verdict=controller, answer=model):
        result = dialogue.build_graph(None).invoke({
            "case_id": 1, "text": text, "lang": "ru" if mode == "ru" else "en", "cfg": cfg, "context_read": True,
            "model_messages": [(text, datetime.now(UTC))], "profile": {"chosen": observation().rows[0].model_dump()}})
    if mode in ("en", "ru"):
        assert answer in result["reply"] and result["answer_basis"]["program"] == URL
    else:
        assert answer not in result["reply"] and result["primary_answer"] is False
    assert len(calls) <= 4
    if mode == "blocked":
        assert len(calls) == 1


def test_failed_clarification_does_not_spend_contact_offer(client, tools, monkeypatch):
    ident, send = channel_session(client, "widget", "ru")
    install(monkeypatch, lambda *_: {"intent": "clarify", "clarification": {
        "missing": ["contact"], "question": "Какой у вас телефон?"}})
    send(1, "Нужна экскурсия")
    profile, replies = state(ident)
    assert "недоступен" in replies[-1]
    assert "номер для звонка" not in replies[-1] and not profile.get("contact_offered")


def test_train_comparison_preserves_departure_times_and_rejects_connection_promise(monkeypatch):
    from services.api.viapol import questions, turn_limits
    from tests.test_model_privacy import turn

    t = turn("en")
    text = "My train arrives at 09:15. Compare the two departures, no earlier than 10:00."
    t.update(intent="compare", context_read=True, text=text, model_messages=[(text, datetime.now(UTC))],
             profile={"earliest_departure": "10:00"})
    cards = [observation().rows[0].model_dump() | {"start_time": value} for value in ("09:00", "10:00")]
    details = {URL: {"source": URL, "checked_at": STAMP, "included": ["City walk"]}}
    monkeypatch.setattr(privacy, "entity_spans", lambda *_: [])

    def model(body):
        payload = json.loads(body["messages"][-1]["content"])
        if "claims" in payload:
            return '{"supported":true}'
        assert payload["earliest_departure"] == "10:00"
        first, second = payload["candidates"]
        return json.dumps({"results": [
            {"ref": first["ref"], "condition": 1, "status": "contradicted", "quote": "09:00",
             "answer": "Too early for your train."},
            {"ref": second["ref"], "condition": 1, "status": "partial", "quote": "10:00",
             "answer": "The time fits but the transfer is unconfirmed."}]})

    with provider(monkeypatch, answer=model), turn_limits.scope(t["cfg"]):
        reply = questions.render_comparison(t, cards, None, details)
    assert "Too early" in reply and "transfer is unconfirmed" in reply
    assert "09:00" in reply and "10:00" in reply


def test_recover_when_city_question_repeats_known_departure(monkeypatch):
    from services.api.viapol import clarifications, turn_limits
    from tests.test_model_privacy import turn

    t = turn()
    t.update(intent="clarify", profile={"departure_city": "Минск"},
             clarification=clarifications.Proposal(missing=["initial location"], question="Откуда стартуете?"))
    monkeypatch.setattr(privacy, "entity_spans", lambda *_: [])
    replies = iter([{"supported": False}, {"missing": ["day"], "question": "Когда поедете?"}, {"supported": True}])
    with provider(monkeypatch, answer=lambda body: json.dumps(next(replies))), turn_limits.scope(t["cfg"]):
        result = clarifications.ask(t, "Resolve travel plans")
    assert result["reply"] == "Когда поедете?"


@pytest.mark.parametrize("supported", [True, False])
def test_english_visitor_sees_only_verified_service_translation(monkeypatch, supported):
    from services.api.viapol import assessment, turn_limits
    from tests.test_model_privacy import turn

    t = turn("en")
    t.update(profile={"interests": ["Hands-on crafts"]})
    card = observation().rows[0].model_dump()
    quote = "Гости мастерской лепят из глины."
    translation = "Visitors shape clay themselves."
    details = {URL: {"source": URL, "checked_at": STAMP, "cached": False, "included": [quote]}}
    monkeypatch.setattr(privacy, "entity_spans", lambda *_: [])

    def model(body):
        payload = json.loads(body["messages"][-1]["content"])
        if "claims" in payload:
            return json.dumps({"supported": supported})
        return json.dumps({"results": [{"ref": payload["candidates"][0]["ref"],
                                        "condition": 1, "quote": quote, "status": "confirmed", "answer": translation}]})

    with provider(monkeypatch, answer=model), turn_limits.scope(t["cfg"]):
        cards, limited = assessment.shortlist(t, [card], details, assessment.wishes(t))
    assert not limited
    visible = " ".join(assessment.lines(cards[0], "en"))
    assert (translation in visible) == supported and quote not in visible
