"""AE178. Explore published departures without inventing missing preferences."""
import json
from datetime import UTC, datetime

import pytest

from services.api.viapol import (
    catalog_workflow,
    dialogue,
    domain_mcp,
    pricing,
    privacy,
    source_mcp,
    store,
)
from tests.test_case_context import client as client  # noqa: PLC0414
from tests.test_case_context import tools as tools  # noqa: PLC0414
from tests.test_contextual_questions import install, state
from tests.test_dialogue_graph import DAY, STAMP, URL, channel_session, observation
from tests.test_model_privacy import provider

BUDGET = {"amount": "190", "currency": "BYN", "basis": None}


@pytest.mark.parametrize("people, status", [(1, "within_budget"), (2, "unknown"), (None, "unknown")])
def test_single_traveller_budget_does_not_establish_a_basis(people, status):
    profile = {"budget": BUDGET.copy(), "people": people}
    card = {"price": "180 BYN", "price_basis": "person"}
    estimate = pricing.estimate(card, profile)
    assert estimate["status"] == status
    assert profile["budget"]["basis"] is None and estimate["budget"]["basis"] is None


@pytest.mark.parametrize("mode", ["open", "refused", "solo", "new_party", "known"])
def test_open_trip_uses_catalog_before_unhelpful_question(monkeypatch, mode):
    cfg = store.local_defaults(include_local=False)
    cfg["models"]["primary"].update(name="dialogue", url="http://primary.invalid/v1")
    cfg["models"]["controller"].update(name="privacy")
    monkeypatch.setattr(privacy, "entity_spans", lambda *_: [])
    monkeypatch.setattr(source_mcp, "enabled", lambda: True)
    monkeypatch.setattr(catalog_workflow, "definitions", lambda _: [])
    base = observation().rows[0]
    rows = [base.model_copy(update={
        "url": f"https://viapol.by/{i}.htm", "key": str(i), "title": f"Маршрут {i}",
        "date": f"2032-01-0{i + 3}", "duration_days": 1 if i < 3 else 3,
        "price": f"{price} BYN", "price_basis": "person",
    }) for i, price in enumerate([180, 180, 180, 340])]
    reads = []

    def read(t, name, args):
        reads.append(name)
        if name == "read_catalog":
            return domain_mcp.CatalogResult(rows=rows, complete_sources=[base.source])
        return domain_mcp.ProgramObservation.model_validate({
            "source": args["url"], "checked_at": STAMP, "cached": False,
            "data": {"title": "Поездка", "description": [], "included": ["Входной билет"]}})

    monkeypatch.setattr(catalog_workflow, "read", read)
    previous = {"missing": ["интересы"], "question": "Что хотели бы увидеть?", "task": "plan"}
    profile = {}
    intent = {"intent": "plan", "requested_results": ["departures"]}
    if mode in {"refused", "known"}:
        profile["pending_clarification"] = previous
        intent["clarification"] = {"missing": ["впечатления"], "question": "Что вам интересно посмотреть?"}
        if mode == "refused":
            intent["declined_clarification"] = True
    if mode in {"solo", "new_party"}:
        profile.update(people=1, budget=BUDGET.copy(), start=DAY)
        if mode == "new_party":
            intent.update(people=2, party_change=True)
    calls = []

    def respond(body):
        payload = json.loads(body["messages"][-1]["content"])
        calls.append(payload)
        if len(calls) == 1:
            return json.dumps(intent)
        if "candidates" in payload:
            assert all("Входной билет" in item["evidence"] for item in payload["candidates"])
            return json.dumps({"results": [
                {"ref": item["ref"], "condition": 1, "status": "confirmed", "quote": 2,
                 "answer": "Входной билет уже входит в стоимость."}
                for item in payload["candidates"]]})
        if "claims" in payload:
            return '{"supported":true}'
        if "task" in payload:
            return json.dumps({"missing": ["budget_basis"], "question": "Это на человека или на всех?"})
        return '{"supported":false}'

    text = "Можно сначала посмотреть предложения?"
    with provider(monkeypatch, answer=respond):
        result = dialogue.build_graph(None).invoke({
            "case_id": 1, "text": text, "lang": "ru", "cfg": cfg, "context_read": True,
            "model_messages": [(text, datetime.now(UTC))], "profile": profile})
    saved = result["profile"]
    assert reads and reads[0] == "read_catalog"
    assert previous["question"] not in result["reply"] and "интересно посмотреть" not in result["reply"]
    if mode == "new_party":
        assert saved["people"] == 2 and saved["budget"] == BUDGET
        assert "на человека" in result["reply"] and "на всех" in result["reply"]
        return
    cards = result["cards"]
    assert 1 <= len(cards) <= 3
    assert "pending_clarification" not in saved
    if mode == "solo":
        assert saved["budget"] == BUDGET and cards[0]["cost_estimate"]["status"] == "within_budget"
        assert "на всех" not in result["reply"]
    else:
        assert not {"people", "start", "duration_days", "budget", "route"}.intersection(saved)
        assert len({card["price"] for card in cards}) > 1
        assert len({card["duration_days"] for card in cards}) > 1
        assert "read_program" in reads
        assert result["reply"].count("Входной билет уже входит в стоимость.") == 1
        assert result["reply_source"] == "primary" and any("claims" in call for call in calls)



def test_semantic_novelty_includes_prior_question_and_answer(monkeypatch):
    from services.api.viapol import clarifications
    from tests.test_model_privacy import turn

    t = turn()
    t.update(profile={"pending_clarification": {"missing": ["тематика"], "question": "Что вас увлекает?"}},
             text="Я пока не решил.")
    monkeypatch.setattr(privacy, "entity_spans", lambda *_: [])
    proposal = clarifications.Proposal(missing=["досуг"], question="Какие у вас интересы?")
    with provider(monkeypatch, answer='{"supported":false}') as calls:
        assert not clarifications.relevant(t, proposal)
    request = calls[-1][2]["messages"][-1]["content"]
    assert all(value in request for value in (t["text"], "Что вас увлекает?", proposal.question))


def test_choice_without_group_does_not_start_transfer(monkeypatch):
    from tests.test_model_privacy import turn

    t = turn()
    t.update(profile={"options": [{"key": "first", "title": "Тур", "date": DAY}]}, text="pick:first")
    monkeypatch.setattr(privacy, "entity_spans", lambda *_: [])
    monkeypatch.setattr(catalog_workflow, "recheck", lambda *_: pytest.fail("Unbound handoff"))
    monkeypatch.setattr(source_mcp, "enabled", lambda: True)
    with provider(monkeypatch, answer='{"missing":["people"],"question":"Сколько человек поедет?"}'):
        result = dialogue.build_graph(None).invoke(t)
    assert not result.get("handoff") and result["asks_tourist"]
    assert result["profile"]["pending_clarification"]["departure_key"] == "first"


@pytest.mark.parametrize("channel", ["widget", "pwa", "telegram"])
def test_open_search_survives_both_mcp_levels_and_publication(client, tools, monkeypatch, channel):
    ident, send = channel_session(client, channel, "ru")

    def respond(role, data):
        if "claims" in data:
            return {"supported": True}
        if "candidates" in data:
            return {"results": [{"ref": data["candidates"][0]["ref"], "condition": 1,
                                 "quote": 2, "status": "confirmed", "answer": "Входной билет включён."}]}
        return {"intent": "plan", "requested_results": ["departures"], "declined_clarification": True}

    install(monkeypatch, respond)
    monkeypatch.setattr(domain_mcp, "catalog_for_period", lambda _: observation())
    monkeypatch.setattr(domain_mcp, "published_program", lambda _: domain_mcp.ProgramObservation.model_validate({
        "source": URL, "checked_at": STAMP, "cached": False,
        "data": {"title": "Несвиж", "included": ["Входной билет"], "description": []}}))
    send(1, "Даты пока не знаю, покажите, куда можно поехать.")
    saved, replies = state(ident)
    assert saved["options"][0]["date"] == DAY
    assert not {"start", "end", "people", "route"}.intersection(saved)
    assert "Входной билет включён." in replies[0]


@pytest.mark.parametrize(("price", "expected"), [("90 BYN", False), ("180 BYN", True),
                                                ("200 BYN", False), ("100 USD", False)])
def test_budget_question_only_if_interpretation_changes_affordability(price, expected):
    p = {"budget": BUDGET.copy(), "people": 2}
    assert pricing.basis_matters(p, [{"price": price, "price_basis": "person"}]) is expected


def test_diversity_preserves_mandatory_conditions():
    source = {"url": URL, "price": "100 BYN", "date": DAY}
    confirmed = {"status": "confirmed", "kind": "required"}
    matches = [source | {"matches": [confirmed], "key": i} for i in range(3)]
    backup = {"url": "https://viapol.by/other.htm", "date": "2032-01-08", "price": "90 BYN",
              "matches": [confirmed | {"status": "unknown"}]}
    assert dialogue.diverse_options([*matches, backup], 3) == matches
