import json

import pytest

from services.api.viapol import assessment
from tests.test_selection_privacy import DIALOGUES


@pytest.mark.parametrize("ref", [1, 2, 3, 0, -1, True, "1"])
def test_reference_only_resolves_within_approved_passage(ref):
    line = "Демонстрация гончарного дела в <данные>."
    data = {"ref": "a5", "condition": 1, "status": "partial", "quote": ref}
    candidates = [{"ref": "a5", "evidence": line + "\nДругая услуга."}]
    conditions = [{"id": 1}]

    def resolve():
        finding = assessment.Finding.model_validate_json(json.dumps(data), strict=True)
        return assessment.check_matrix([finding], candidates, conditions)["a5"][1]

    if type(ref) is int and ref in (1, 2):
        result = resolve()
        assert result.quote == candidates[0]["evidence"].splitlines()[ref-1]
        card = {"matches": [result.model_dump() | {"description": "Слепить вазу", "kind": "required",
                                                  "cached": False}]}
        assert "<данные>" not in str(list(assessment.lines(card, "ru")))
    else:
        with pytest.raises(ValueError):
            resolve()


@pytest.mark.parametrize("ref", [1, "<данные>."])
def test_punctuation_after_redaction_is_not_evidence(ref):
    row = assessment.Finding(ref="a5", condition=1, status="confirmed", quote=ref)
    with pytest.raises(ValueError):
        assessment.check_matrix([row], [{"ref": "a5", "evidence": "<данные>."}], [{"id": 1}])


def test_replay_cases_include_acceptance_expectations():
    assert sum(len(d["turns"]) for d in DIALOGUES) == 38
    for d in DIALOGUES:
        assert d["channel"] in ("pwa", "widget", "telegram")
        assert len(d["expected"]) == len(d["turns"])
        assert all(e.get("answer") for e in d["expected"])


def test_clarification_uses_only_current_conditions(monkeypatch):
    from services.api.viapol import clarifications, dialogue
    from tests.test_model_privacy import turn

    t = turn("en")
    t.update(intent="plan", text="Can we go?", profile={"conditions": [
        {"id": 1, "source": "tourist", "kind": "required", "description": "No walking",
         "active": False, "created_by": 111, "changed_by": 222},
        {"id": 2, "source": "tourist", "kind": "preferred", "description": "Mostly indoors",
         "active": True, "created_by": 222},
    ]})

    def screen(turn, fragments):
        conditions = json.loads(fragments[1])["conditions"]
        assert conditions == [{"description": "Mostly indoors", "kind": "preferred"}]

    monkeypatch.setattr(dialogue, "approved_fragments", screen)
    clarifications.ask(t, "Missing party size")


def test_masked_condition_cannot_prove_a_match_or_expose_the_case():
    item = {"description": "<ID: 9> на природе", "kind": "required", "cached": False}
    row = assessment.Finding(ref="x", condition=1, status="confirmed", quote=1)
    found = assessment.check_matrix([row], [{"ref": "x", "evidence": "Отдых на природе"}],
                                    [item | {"id": 1}])["x"][1]
    assert found.status == "unknown" and not found.quote
    card = {"matches": [item | found.model_dump()]}
    assert "<ID" not in str(list(assessment.lines(card, "ru")))
    assert "<ID" not in str(assessment.unresolved([card], "ru"))


def test_out_of_budget_option_is_separate_from_recommendations():
    card = {"matches": [], "cost_estimate": {"status": "above_budget"}}
    assert "вне бюджета" in " ".join(assessment.lines(card, "ru")).lower()
    assert "over budget" in " ".join(assessment.lines(card, "en")).lower()


def test_linked_comparison_keeps_search_constraints_without_substituting_chosen(monkeypatch):
    from services.api.viapol import questions

    links = ["https://viapol.by/assembly/2.6.1.htm?t=30617", "https://viapol.by/assembly/2.6.10.htm?t=30729"]
    cards = [{"url": url, "title": "Test", "date": "2026-12-27"} for url in links]
    chosen = {"url": "https://viapol.by/other.htm"}
    profile = {"options": cards, "chosen": chosen, "earliest_departure": "10:00",
               "special_conditions": "No museums", "people": 1}

    def compare(db, bound, offer):
        assert bound["profile"]["earliest_departure"] == "10:00"
        assert bound["profile"]["special_conditions"] == "No museums"
        assert bound["profile"]["people"] == 1
        assert "chosen" not in bound["profile"]
        assert questions.comparison_cards(bound, offer) == cards

    monkeypatch.setattr(questions, "compare", compare)
    questions.compare_links(None, {"text": "Compare", "profile": profile}, profile, links)
    assert profile["chosen"] == chosen


@pytest.mark.parametrize("field", ["program_name", "route"])
def test_asking_about_a_different_named_program_preserves_search(monkeypatch, field):
    from datetime import UTC, datetime

    from services.api.viapol import (
        catalog_workflow,
        dialogue,
        domain_mcp,
        privacy,
        source_mcp,
    )
    from tests.test_dialogue_graph import STAMP, URL, observation
    from tests.test_model_privacy import provider, turn

    title = "Легенды старого Заславля"
    text = f"В программе «{title}» есть музей?"
    t = turn()
    other = {"title": "Обзорная экскурсия", "url": "https://viapol.by/other.htm"}
    t.update(text=text, context_read=True, model_messages=[(text, datetime.now(UTC))],
             profile={"route": "Минск", "options": [other]})
    monkeypatch.setattr(privacy, "entity_spans", lambda *_: [])
    monkeypatch.setattr(source_mcp, "enabled", lambda: True)
    monkeypatch.setattr(catalog_workflow, "definitions", lambda _: [])
    quote = "В программу входит Музей маляванки."
    reads = []

    def read(t, tool, args):
        reads.append(tool)
        if tool == "read_catalog":
            catalog = observation()
            catalog.rows[0].title = title
            return catalog
        assert args["url"] == URL
        return domain_mcp.ProgramObservation.model_validate({
            "source": URL, "checked_at": STAMP, "cached": False,
            "data": {"title": title, "description": [quote], "included": []}})

    def respond(body):
        data = json.loads(body["messages"][-1]["content"])
        if "claims" in data:
            return '{"supported":true}'
        if "candidates" in data:
            return json.dumps({"results": [{"ref": data["candidates"][0]["ref"], "condition": 1,
                                            "status": "confirmed", "quote": quote, "answer": quote}]})
        return json.dumps({"intent": "program", field: title})

    monkeypatch.setattr(catalog_workflow, "read", read)
    with provider(monkeypatch, answer=respond):
        result = dialogue.build_graph(None).invoke(t)
    assert reads == ["read_catalog", "read_program"]
    assert quote in result["reply"] and result["profile"]["route"] == "Минск"


def test_telegram_fixture_observes_answer_replacing_progress(monkeypatch):
    from tests.test_telegram_processes import Providers

    bot = Providers()
    monkeypatch.setattr(bot.changed, "wait_for", lambda predicate, timeout: predicate())
    status = bot.telegram("public", "sendMessage", {"chat_id": 101, "text": "Проверяю"})
    bot.telegram("public", "editMessageText", {"chat_id": 101, "message_id": status["message_id"],
                                             "text": "Сколько человек?"})
    assert len(bot.wait_for("public", 101, lambda m: "человек" in m["text"])) == 1


def test_pending_order_choice_does_not_block_search_or_change_chosen(monkeypatch):
    from datetime import UTC, datetime

    from services.api.viapol import dialogue, privacy
    from tests.test_model_privacy import provider, turn

    chosen = {"title": "Несвиж", "route": "Несвиж", "date": "2030-10-10"}
    pending = {"pending": True, "here": "Несвиж", "names": ["Несвиж", "Мир"]}
    text = "Поменяем направление поиска на Мир. Покажите выезды для двоих."
    t = turn()
    t.update(text=text, profile={"chosen": chosen, "tour_choice": pending, "people": 1},
             model_messages=[(text, datetime.now(UTC))])
    monkeypatch.setattr(privacy, "entity_spans", lambda *_: [])
    with provider(monkeypatch, answer=json.dumps({
        "intent": "plan", "route": "Мир", "people": 2, "requested_results": ["departures"],
    })):
        result = dialogue.interpret_telegram(t)
    assert result["intent"] == "plan"
    assert result["profile"]["people"] == 2 and result["profile"]["route"] == "Мир"
    assert result["profile"]["chosen"] == chosen and result["profile"]["tour_choice"] == pending


def test_unqualified_followup_after_a_new_search_is_not_about_the_old_order(monkeypatch):
    from services.api.viapol import questions

    old = {"title": "Мир", "date": "2030-10-10", "url": "https://viapol.by/1.htm"}
    new = {"title": "Город мастеров", "date": "2030-10-11", "url": "https://viapol.by/2.htm"}
    t = {"text": "Could we actually operate a loom or just watch?", "lang": "en",
         "model_messages": [("question", None)], "profile": {"chosen": old, "options": [new]}}
    monkeypatch.setattr(questions, "answer", lambda *args: "unqualified answer")
    monkeypatch.setattr(questions, "confirm", lambda turn, profile, cards, text: cards)
    assert questions.question(None, t) == [new, old]


@pytest.mark.parametrize("pending", [True, False])
def test_direct_card_in_separate_tour_still_rechecks_before_handoff(monkeypatch, pending):
    from services.api.viapol import clarifications
    from tests.test_confirm_departure import START, graph_turn, row

    monkeypatch.setattr(clarifications, "ask", lambda *args, **kw: {"reply": "Which tour?"})
    card = row(START) | {"title": "Музей ремёсел", "route": "Дудутки (экскурсия с обедом)"}
    choice = {"names": ["Dudutki"], "here": "Dudutki", "pending": pending}
    profile = {"tour_choice": choice, "options": [card], "people": 2, "route": "Дудутки"}
    result = graph_turn(monkeypatch, [card], profile, "pick:45")
    assert result.get("handoff") and not result["profile"]["tour_choice"]["pending"]
    assert not graph_turn(monkeypatch, [card | {"seats": "1"}], profile, "pick:45").get("handoff")
    if pending:
        for conflict in [{"chosen": row(START)}, {"tour_choice": choice | {"names": ["Dudutki", "Мир"]}}]:
            assert not graph_turn(monkeypatch, [card], profile | conflict, "pick:45").get("handoff")
        assert not graph_turn(monkeypatch, [card], profile, "pick:45", booking_confirmed=True).get("handoff")
