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
from tests.test_dialogue_graph import DAY, STAMP, observation
from tests.test_model_privacy import provider


@pytest.mark.parametrize("mode", ["fourth", "none", "foreign", "stale", "partial", "unknown", "blocked", "route", "incomplete"])
def test_evaluate_every_departure_before_shortlisting(monkeypatch, mode, caplog):
    cfg = store.local_defaults(include_local=False)
    cfg["models"]["primary"].update(name="dialogue", url="http://primary.invalid/v1")
    cfg["models"]["controller"].update(name="privacy")
    cfg["models"]["fallback"].update(name="reserve", url="http://fallback.invalid/v1")
    monkeypatch.setattr(privacy, "entity_spans", lambda *_: [])
    monkeypatch.setattr(source_mcp, "enabled", lambda: True)
    monkeypatch.setattr(catalog_workflow, "definitions", lambda _: [])
    base = observation().rows[0]
    rows = [base.model_copy(update={"url": f"https://viapol.by/{i}.htm", "key": str(i),
                                   "title": f"Программа {i}"}) for i in range(4)]
    batches = []

    def read(turn, name, args):
        if name == "read_catalog":
            return domain_mcp.CatalogResult(rows=rows, complete_sources=[base.source])
        last = args["url"] == rows[-1].url
        if mode == "route":
            line = "Обзорная экскурсия по Минску" if last else "Отправление из Минска"
        else:
            line = "Без посещения музеев" if last and mode != "none" else "Посещение музея"
        return domain_mcp.ProgramObservation.model_validate({
            "source": args["url"], "checked_at": STAMP, "cached": False,
            "data": {"title": "Экскурсия", "description": [line], "included": []}})

    monkeypatch.setattr(catalog_workflow, "read", read)
    text = "Музеи не предлагать"
    proposal = {"intent": "plan", "people": 2, "date_options": [{"start": DAY, "end": DAY}],
                "condition_edits": [{"op": "add", "kind": "forbidden", "description": "Посещение музеев"}]}

    if mode == "incomplete":
        proposal["departure_city"] = "Минск"
    if mode == "route":
        text = "Minsk city tour"
        proposal.pop("condition_edits")
        proposal["route"] = text

    def model(body):
        payload = json.loads(body["messages"][-1]["content"])
        if "claims" in payload:
            return json.dumps({"supported": True})
        if "registry" in payload:
            assert payload["registry"][0]["kind"] == "forbidden"
            return json.dumps({"supported": True, "duplicates": []})
        if "candidates" not in payload:
            return json.dumps(proposal)
        assert "viapol.by" not in str(payload)
        candidates = payload["candidates"]
        batches.append(candidates)
        result = []
        for i, candidate in enumerate(candidates):
            ref = candidate["ref"]
            quote = candidate["evidence"].splitlines()[-1]
            status = "confirmed" if "Без" in quote else "contradicted"
            if mode == "route":
                assert payload["conditions"][0]["description"] == text
                status = "confirmed" if "Обзорная" in quote else "unknown"
            if mode == "foreign":
                ref = candidates[0]["ref"]
            if mode == "stale":
                ref = "previous"
            if mode in ("partial", "unknown"):
                status = mode
            result.append({"ref": ref, "condition": 1, "status": status,
                           "quote": quote if status != "unknown" else ""})
        return json.dumps({"results": result})

    def controller(body):
        if mode == "blocked" and "Посещение музея" in body["messages"][-1]["content"]:
            return "BLOCK"
        return "SAFE"

    with provider(monkeypatch, verdict=controller, answer=model):
        result = dialogue.build_graph(None).invoke({
            "case_id": 1, "text": text, "lang": "ru", "cfg": cfg, "context_read": True,
            "model_messages": [(text, datetime.now(UTC))], "profile": {}})
    cards = result.get("cards", [])
    if mode == "incomplete":
        assert not cards and "музеев" in result["reply"] and "отправления" in result["reply"]
        return
    if mode == "blocked":
        assert not batches and not cards and result["primary_answer"] is False
        return
    from tests.test_model_privacy import audit_results
    if mode in ("fourth", "none"):
        assert "mandatory_conflict" in audit_results(caplog)
    if mode in ("unknown", "partial"):
        assert "unconfirmed" in audit_results(caplog)
    assert len(batches[0]) == 4
    if mode == "route":
        assert [card["url"] for card in cards] == [rows[3].url]
        assert result["profile"]["route"] == text
    elif mode == "fourth":
        assert [card["url"] for card in cards] == [rows[3].url]
        assert "Без посещения" in str(cards[0]["matches"])
    elif mode in ("partial", "unknown"):
        assert cards and all(card["matches"][0]["status"] == mode for card in cards)
        assert "уточн" in result["reply"]
        assert "важнее" not in result["reply"]
        assert "Посещение музеев" in result["reply"]
    else:
        assert not cards
        if mode == "none":
            assert "музеев" in result["reply"]


@pytest.mark.parametrize("channel", ["pwa", "widget", "telegram"])
def test_match_sources_survive_publication(client, tools, monkeypatch, channel):
    from tests.test_contextual_questions import install, state
    from tests.test_dialogue_graph import URL, channel_session

    ident, send = channel_session(client, channel, "ru")
    quote = "Участники сами лепят из глины."
    wishes = [{"op": "add", "kind": "preferred", "description": "Лепить самостоятельно"},
              {"op": "add", "kind": "required", "description": "Место для отдыха"}]

    def respond(role, payload):
        if "claims" in payload:
            return {"supported": True}
        if "registry" in payload:
            assert len(payload["registry"]) == 2
            return {"supported": True, "duplicates": []}
        if "candidates" in payload:
            candidate, = payload["candidates"]
            assert len(payload["conditions"]) == 2
            return {"results": [
                {"ref": candidate["ref"], "condition": 1, "status": "confirmed", "quote": quote},
                {"ref": candidate["ref"], "condition": 2, "status": "unknown", "quote": ""},
            ]}
        return {"intent": "plan", "people": 2, "condition_edits": wishes,
                "date_options": [{"start": DAY, "end": DAY}]}

    install(monkeypatch, respond)
    monkeypatch.setattr(domain_mcp, "catalog_for_period", lambda query: observation())
    monkeypatch.setattr(domain_mcp, "published_program", lambda query: domain_mcp.ProgramObservation.model_validate({
        "source": URL, "checked_at": STAMP, "cached": False,
        "data": {"title": "Несвиж", "description": [quote], "included": []}}))
    send(1, f"Нас двое, {DAY}, интересно самим лепить из глины. Нужны места для отдыха.")
    saved, answers = state(ident)
    option, = saved["options"]
    assert [m["status"] for m in option["matches"]] == ["confirmed", "unknown"]
    assert option["matches"][0]["source"] == URL
    assert quote in answers[-1] and "Место для отдыха" in answers[-1]


def test_continue_after_excluded_batch_and_hide_question(monkeypatch):
    from services.api.viapol import assessment, turn_limits

    cards = [{"url": f"https://viapol.by/{i}.htm", "date": DAY} for i in range(5)]
    details = {card["url"]: {"source": card["url"], "checked_at": STAMP, "cached": False,
                             "included": ["Музей" if i < 4 else "Без музея"]} for i, card in enumerate(cards)}
    request = [{"description": f"Условие {i}", "kind": "required"} for i in range(6)]
    batches = []

    def answer(settings, role, instruction, content):
        data = json.loads(content)
        batches.append(len(data["candidates"]))
        return json.dumps({"results": [
            {"ref": card["ref"], "condition": cond["id"], "quote": card["evidence"],
             "status": "confirmed" if "Без" in card["evidence"] else "contradicted"}
            for card in data["candidates"] for cond in data["conditions"]]})

    monkeypatch.setattr(dialogue, "_call_model", answer)
    monkeypatch.setattr(dialogue, "approved_fragments", lambda _, parts, **kw: parts)
    t = {"lang": "ru", "cfg": store.local_defaults(include_local=False), "text": "PRIVATE_SENTINEL",
         "profile": {}, "requested_results": ["program"]}
    with turn_limits.scope(t["cfg"]):
        found, limited = assessment.shortlist(t, cards, details, request)
    assert found == [cards[-1]] and not limited and batches == [4, 1]
    assert t["text"] not in str(assessment.wishes(t))


@pytest.mark.parametrize("stop", ["finishing", "last_call", "technical", "privacy"])
def test_do_not_discard_checked_departures_while_expanding_a_search(monkeypatch, stop):
    from services.api.viapol import assessment, turn_limits

    cfg = store.local_defaults(include_local=False)
    cards = [{"url": f"https://viapol.by/trip{i}.htm", "date": DAY} for i in range(5)]
    details = {c["url"]: {"source": c["url"], "checked_at": STAMP, "included": ["Парк"]} for c in cards}
    request = [{"description": f"Условие {i}", "condition_id": i + 1, "kind": "required"} for i in range(6)]
    batches = []

    def assess(turn, batch, evidence, requested, lines):
        batches.append(len(batch))
        if len(batches) > 1:
            if stop == "privacy":
                budget.block_privacy()
            return False
        for card in batch:
            card["matches"] = [item | {"status": "confirmed"} for item in requested]
        if stop == "finishing":
            budget.finish_at = 0
        if stop == "last_call":
            budget.used["models"] = budget.models - 1
        return True

    monkeypatch.setattr(assessment, "evaluate", assess)
    with turn_limits.scope(cfg) as budget:
        found, limited = assessment.shortlist({"cfg": cfg}, cards, details, request)
    assert batches == ([4] if stop in {"finishing", "last_call"} else [4, 1])
    assert limited and found == (None if stop == "privacy" else cards[:4])


@pytest.mark.parametrize("explicit", [False, True])
def test_comparison_needs_explicit_party_edit(monkeypatch, explicit):
    from tests.test_model_privacy import turn

    t = turn("en")
    text = "Compare these two departures https://viapol.by/1.htm https://viapol.by/2.htm"
    if explicit:
        text += " We are now two adults."
    t.update(profile={"people": 1, "adults": 1}, text=text, model_messages=[(text, datetime.now(UTC))])
    monkeypatch.setattr(privacy, "entity_spans", lambda *_: [])
    proposal = {"intent": "compare", "people": 2, "adults": 2, "party_change": explicit}
    with provider(monkeypatch, answer=json.dumps(proposal)):
        profile = dialogue.interpret_telegram(t)["profile"]
    assert profile["people"] == profile["adults"] == (2 if explicit else 1)


@pytest.mark.parametrize("question", [False, True])
def test_share_only_identical_program_evidence_within_one_search(monkeypatch, question):
    from services.api.viapol import assessment

    url = "https://viapol.by/park.htm"
    other = "https://viapol.by/trail.htm"
    cards = [{"url": link, "start_time": start, "date": f"2026-12-{day}"}
             for day, (link, start) in enumerate(
                 [(url, "09:00"), (other, "09:00"), (url, "09:00"), (url, "10:00")], 20)]
    details = {link: {"source": link, "checked_at": STAMP, "cached": False, "included": ["Прогулка"]}
               for link in (url, other)}
    request = [{"description": "Прогулка", "kind": "required", "question": question}]
    calls = []

    def answer(settings, role, instruction, content):
        rows = json.loads(content)["candidates"]
        calls.extend(rows)
        return json.dumps({"results": [{"ref": row["ref"], "condition": 1, "quote": 1,
                                        "status": "confirmed"} for row in rows]})

    monkeypatch.setattr(dialogue, "_call_model", answer)
    monkeypatch.setattr(dialogue, "approved_fragments", lambda _, parts, **kw: parts)
    t = {"lang": "ru", "cfg": store.local_defaults(include_local=False), "text": "Есть прогулка?"}
    found, limited = assessment.shortlist(t, cards, details, request)
    assert len(calls) == (4 if question else 3)
    assert not limited and found == cards
    for card in found:
        match, = card["matches"]
        assert match["source"] == card["url"] and match["date"] == card["date"]
    cards[0]["matches"][0]["status"] = "unknown"
    assert cards[2]["matches"][0]["status"] == "confirmed"


def test_comparison_avoids_placeholder_and_repeated_verified_answer():
    from services.api.viapol import questions

    answer = "Entry to the museum is included."
    turn = {"lang": "en", "model_messages": True}
    card = {"title": "Walk", "route": "Park"}
    details = {"included": ["Вход в музей"], "description": [answer]}
    text = questions.comparison_lines(turn, card, details, answer)
    assert "See the program details above" not in text and "Included: not stated" not in text
    assert text.count(answer) == 1


def test_refuse_semantic_repeat_even_without_a_departure_city(monkeypatch):
    from types import SimpleNamespace

    from services.api.viapol import assessment, clarifications

    turn = {"lang": "en", "profile": {}, "message_id": 3, "text": "I have no preference",
            "conversation": [SimpleNamespace(id=1, author="ai", body="Any special wishes?")]}
    proposal = clarifications.Proposal(missing=["activities"], question="What would you enjoy?")
    monkeypatch.setattr(dialogue, "approved_fragments", lambda _, parts, **kw: parts)

    def check(turn, instruction, content, validate):
        assert "Any special wishes?" in content and "I have no preference" in content
        return assessment.Verdict(supported=False)

    monkeypatch.setattr(assessment, "propose", check)
    assert not clarifications.relevant(turn, proposal)
