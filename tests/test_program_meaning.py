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
        assert result["reply_source"] == "primary"
    else:
        assert answer not in result["reply"] and result["primary_answer"] is False
    if mode == "promise":
        assert [c.get("correction") for c in calls if "candidates" in c] == [None, "unsupported_claim"]
        assert "unavailable" not in result["reply"].lower()
    assert len(calls) <= 5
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


@pytest.mark.parametrize("supported", [True, False])
def test_train_comparison_preserves_departure_times_and_rejects_connection_promise(monkeypatch, supported):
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
            return json.dumps({"supported": supported})
        assert payload["earliest_departure"] == "10:00"
        first, second = payload["candidates"]
        return json.dumps({"results": [
            {"ref": first["ref"], "condition": 1, "status": "contradicted", "quote": "09:00",
             "answer": "Too early for your train."},
            {"ref": second["ref"], "condition": 1, "status": "partial", "quote": "10:00",
             "answer": "The time fits but the transfer is unconfirmed." if supported
             else "The transfer is guaranteed."}]})

    with provider(monkeypatch, answer=model), turn_limits.scope(t["cfg"]):
        reply, source = questions.render_comparison(t, cards, None, details)
    assert source == ("primary" if supported else "api")
    assert "guaranteed" not in reply
    if supported:
        assert "Too early" in reply and "transfer is unconfirmed" in reply
    assert "09:00" in reply and "10:00" in reply


def test_recover_when_city_question_repeats_known_departure(monkeypatch, caplog):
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
    from tests.test_model_privacy import audit_results
    results = audit_results(caplog)
    assert results.index("no_novelty") < results.index("repair") < len(results) - 1
    assert result["reply_source"] == "primary"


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


@pytest.mark.parametrize("blocked", [False, True])
def test_masked_wording_needs_new_answer_and_fresh_verification(monkeypatch, blocked):
    from services.api.viapol import assessment, turn_limits
    from tests.test_model_privacy import turn

    t = turn("en")
    t.update(profile={})
    card = observation().rows[0].model_dump()
    quote = "Walking along the river."
    details = {URL: {"source": URL, "checked_at": STAMP, "included": [quote]}}
    first = "Riverside Quarter is a walking tour."
    clean = "The walk follows the river."
    attempts = []

    def screen(text, *_):
        return [(0, 17, "LOCATION")] if text == first else []

    def model(body):
        payload = json.loads(body["messages"][-1]["content"])
        assert first not in str(payload)
        if "claims" in payload:
            attempts.append("verify")
            assert clean in str(payload)
            return '{"supported":true}'
        attempts.append("answer")
        return json.dumps({"results": [{"ref": payload["candidates"][0]["ref"], "condition": 1,
                                        "quote": quote, "status": "confirmed",
                                        "answer": first if len(attempts) == 1 else clean}]})

    def controller(body):
        return "BLOCK" if blocked and "<данные>" in body["messages"][-1]["content"] else "SAFE"

    monkeypatch.setattr(privacy, "entity_spans", screen)
    with provider(monkeypatch, verdict=controller, answer=model), turn_limits.scope(t["cfg"]):
        result = assessment.explain(t, [card], details, "Where is the walk?")
    assert attempts == (["answer"] if blocked else ["answer", "answer", "verify"])
    assert result == (None if blocked else ([clean], "primary"))


@pytest.mark.parametrize("blocked", [False, True])
def test_redacted_question_may_only_be_regenerated_after_approval(monkeypatch, blocked):
    from services.api.viapol import clarifications, turn_limits
    from tests.test_model_privacy import turn

    t = turn("en")
    t.update(intent="clarify", profile={}, text="Hello", clarification=clarifications.Proposal(
        missing=["interest"], question="Would you like to discover Northern Quarter?"))
    fresh = "What sort of trip would you enjoy?"
    calls = []

    def respond(body):
        calls.append(body)
        assert "Northern Quarter" not in str(body)
        return json.dumps({"missing": ["interest"], "question": fresh})

    def controller(body):
        return "BLOCK" if blocked and "<данные>" in body["messages"][-1]["content"] else "SAFE"

    monkeypatch.setattr(privacy, "entity_spans", lambda text, *_: (
        [(text.index("Northern Quarter"), text.index("Northern Quarter") + 16, "LOCATION")] if "Northern Quarter" in text else []))
    with provider(monkeypatch, verdict=controller, answer=respond), turn_limits.scope(t["cfg"]):
        result = clarifications.ask(t, "Resolve interest")
    assert "Northern Quarter" not in result["reply"]
    assert len(calls) == (0 if blocked else 1)
    assert (result["reply"] == fresh) is not blocked
