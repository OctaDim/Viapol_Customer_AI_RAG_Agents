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
    tool_plan,
)
from tests.test_dialogue_graph import DAY, STAMP, URL, observation
from tests.test_model_privacy import provider


@pytest.mark.parametrize("goals", [["departures", "program"], ["departures", "availability", "program"]])
def test_search_plans_details_after_catalogue(monkeypatch, goals):
    cfg = store.local_defaults(include_local=False)
    cfg["models"]["primary"].update(name="dialogue", url="http://primary.invalid/v1")
    cfg["models"]["controller"].update(name="privacy")
    cfg["models"]["fallback"].update(name="reserve", url="http://fallback.invalid/v1")
    monkeypatch.setattr(privacy, "entity_spans", lambda *_: [])
    monkeypatch.setattr(source_mcp, "enabled", lambda: True)
    definitions = [{"name": name, "inputSchema": domain_mcp.TOOLS[name][0].model_json_schema()}
                   for name in tool_plan.DIALOGUE]
    monkeypatch.setattr(catalog_workflow, "definitions", lambda _: definitions)
    reads = []

    def read(turn, name, arguments):
        reads.append(name)
        if name == "read_catalog":
            return observation()
        assert name == "read_program" and arguments == {"url": URL}
        return domain_mcp.ProgramObservation.model_validate({
            "source": URL, "checked_at": STAMP, "cached": False,
            "data": {"title": "Несвиж", "included": ["Мастер-класс по лепке"], "description": []}})

    monkeypatch.setattr(catalog_workflow, "read", read)
    proposal = {"intent": "plan", "people": 2, "requested_results": goals,
                "date_options": [{"start": DAY, "end": DAY}],
                "tasks": [{"id": "departures", "tool": "read_catalog", "arguments": {}},
                          {"id": "details", "tool": "read_program",
                           "arguments": {"url": URL}, "depends_on": ["departures"]}]}
    text = "Подберите выезды и объясните, где можно поработать с глиной"
    def model(body):
        payload = json.loads(body["messages"][-1]["content"])
        if "candidates" not in payload:
            return json.dumps(proposal)
        return json.dumps({"results": [{"ref": payload["candidates"][0]["ref"], "condition": 1,
                                        "status": "partial", "quote": "Мастер-класс по лепке"}]})

    with provider(monkeypatch, answer=model):
        result = dialogue.build_graph(None).invoke({
            "case_id": 1, "text": text, "lang": "ru", "cfg": cfg, "context_read": True,
            "model_messages": [(text, datetime.now(UTC))], "profile": {}})
    assert reads == ["read_catalog", "read_program"]
    assert result["cards"][0]["date"] == DAY
    assert result["card_evidence"][URL]["included"] == ["Мастер-класс по лепке"]
    assert result["agenda"].sources["details"] == [(URL, STAMP)]
    assert not result["agenda"].pending


@pytest.mark.parametrize(("args", "deps", "code"), [
    ({"start": 1}, [], "argument_rejected"),
    ({}, ["self"], "dependency_rejected"),
    ({"end": "2032-01-04"}, [], "business_rejected"),
])
def test_distinct_rejection_codes(args, deps, code):
    from services.api.viapol import telegram_intent

    rejection = []
    proposal = {"intent": "plan", "date_options": [{"start": DAY, "end": DAY}],
                "tasks": [{"id": "self", "tool": "read_catalog", "arguments": args, "depends_on": deps}]}
    definitions = [{"name": "read_catalog", "inputSchema": domain_mcp.TOOLS["read_catalog"][0].model_json_schema()}]
    assert telegram_intent.apply(json.dumps(proposal), {}, datetime.now(UTC).date(), {},
                                 definitions=definitions, rejection=rejection) is None
    assert rejection == [code]


def test_comparison_uses_parallel_reads_for_identified_links(monkeypatch):
    from threading import Barrier

    from tests.test_model_privacy import turn

    state = turn("en")
    links = [URL, "https://viapol.by/other.htm"]
    cards = [{"url": url, "date": DAY, "title": f"Day trip {index}"} for index, url in enumerate(links)]
    text = "Compare these two departures " + " ".join(links)
    state.update(text=text, profile={"options": cards, "people": 1},
                 model_messages=[(text, datetime.now(UTC))], context_read=True)
    monkeypatch.setattr(privacy, "entity_spans", lambda *_: [])
    monkeypatch.setattr(source_mcp, "enabled", lambda: True)
    monkeypatch.setattr(catalog_workflow, "definitions", lambda _: [])
    monkeypatch.setattr(dialogue.company_facts, "read", lambda _: [])
    barrier = Barrier(2, timeout=3)

    def read(turn, name, arguments):
        assert name == "read_program"
        barrier.wait()
        return domain_mcp.ProgramObservation.model_validate({
            "source": arguments["url"], "checked_at": STAMP, "cached": False,
            "data": {"title": "Day trip", "included": [], "description": []}})

    monkeypatch.setattr(catalog_workflow, "read", read)
    with provider(monkeypatch, answer='{"intent":"compare"}'):
        result = dialogue.build_graph(None).invoke(state)
    assert result["profile"]["people"] == 1
    assert {source for sources in result["agenda"].sources.values() for source, _ in sources} == set(links)
    assert not result["agenda"].pending
