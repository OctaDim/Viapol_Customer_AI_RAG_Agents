"""AE165–168. Exercise limits at the actual model and MCP boundaries."""

import tomllib
from threading import Event

import pytest
from psycopg.types.json import Jsonb

from services.api.viapol import admin_settings, domain_mcp, ingress, store
from services.api.viapol.agenda import Agenda
from tests.test_admin_lifecycle import CHIEF
from tests.test_admin_lifecycle import panel as panel  # noqa: PLC0414
from tests.test_case_context import client as client  # noqa: PLC0414
from tests.test_case_context import tools as tools  # noqa: PLC0414
from tests.test_contextual_questions import install, state
from tests.test_departure_verification import setup
from tests.test_dialogue_graph import DAY, STAMP, URL, channel_session, observation

DEFAULTS = {"dialogue_mcp_calls": 12, "dialogue_model_calls": 4, "dialogue_parallel_reads": 4,
            "dialogue_repeats": 1}


def configure(**values):
    with store.connect() as db:
        cfg = store.config(db)
        cfg["itinerary"].update(values)
        db.execute("UPDATE settings SET value=%s", (Jsonb(cfg),))


def test_limits_import_export_and_persistence(panel):
    config = panel.get("/admin/config", auth=CHIEF).raise_for_status().json()
    assert DEFAULTS.items() <= config["values"]["itinerary"].items()
    changes = dict(zip(DEFAULTS, [7, 3, 2, 0], strict=True))
    body = {"revision": config["revision"], "replace": False,
            "text": "[itinerary]\n" + "\n".join(f"{key} = {value}" for key, value in changes.items())}
    pre = panel.post("/admin/preview", auth=CHIEF, json=body).raise_for_status().json()
    body.update(password=CHIEF[1], preview=pre["preview"])
    panel.post("/admin/apply", auth=CHIEF, json=body).raise_for_status()
    exported = tomllib.loads(panel.get("/admin/export", auth=CHIEF).raise_for_status().text)
    assert changes.items() <= exported["itinerary"].items()
    with store.connect() as db:
        assert changes.items() <= store.config(db)["itinerary"].items()
    for key, value in zip(DEFAULTS, (2, 0, 0, -1), strict=True):
        _, conflicts = admin_settings.validate({"itinerary": {key: value}}, exported, replace=False)
        assert any(c["key"] == "itinerary." + key for c in conflicts)


@pytest.mark.parametrize("limit", [1, 2, 4])
def test_dispatch_respects_configured_parallelism(limit):
    flow = Agenda.start({"cfg": {"itinerary": {"dialogue_parallel_reads": limit}}})
    for index in range(limit + 1):
        flow.add("read_program", {"url": URL + str(index)})
    release = Event()
    try:
        flow.dispatch(lambda _: release.wait(4))
        assert len(flow.pending) == limit
        release.set()
        flow.receive()
        flow.dispatch(lambda _: True)
        assert len(flow.pending) == limit
    finally:
        release.set()
        flow.close()


def trace_calls(monkeypatch):
    observed = []
    original = domain_mcp.call_tool

    async def trace(name, *args, **kwargs):
        value = await original(name, *args, **kwargs)
        observed.append(name)
        return value

    monkeypatch.setattr(domain_mcp, "call_tool", trace)
    return observed


def test_minimum_budget_reserves_exact_recheck_and_handoff(tools, monkeypatch):
    configure(dialogue_mcp_calls=3)
    item, ident, _, checks = setup(monkeypatch)
    calls = trace_calls(monkeypatch)
    assert ingress.execute(item) and len(checks) == 1
    assert calls == ["read_case_context", "recheck_departure", "handoff_case"]
    with store.connect() as db:
        assert db.execute("SELECT count(*) AS n FROM transfers WHERE case_id=%s", (ident,)).fetchone()["n"] == 1


@pytest.mark.parametrize("limit", [3, 4])
def test_reserve_publication_preserve_evidence(client, tools, monkeypatch, limit):
    ident, send = channel_session(client, "widget", "ru")
    install(monkeypatch, lambda *_: {"intent": "program_availability", "people": 2,
                                    "date_options": [{"start": DAY, "end": DAY}]})
    configure(dialogue_mcp_calls=limit, dialogue_parallel_reads=1)
    with store.connect() as db:
        db.execute("UPDATE cases SET state=%s WHERE id=%s", (Jsonb({"chosen": {"url": URL, "title": "Несвиж"}}), ident))
    calls = trace_calls(monkeypatch)
    monkeypatch.setattr(domain_mcp, "catalog_for_period", lambda q: observation())
    monkeypatch.setattr(domain_mcp, "published_program", lambda q: domain_mcp.ProgramObservation.model_validate({
        "source": URL, "checked_at": STAMP, "cached": False,
        "data": {"title": "Несвиж", "included": ["Входной билет включён"], "description": []}}))
    send(1, "Два места в Несвиж и что входит в программу 2032-01-03?")
    profile, answers = state(ident)
    assert len(calls) == limit and calls[-1] == "update_case_context"
    assert len([text for text in answers if "Входной билет включён" in text]) == 1
    assert bool(profile.get("options")) == (limit == 4)
    assert ("не удалось" in answers[0]) == (limit == 3)


@pytest.mark.parametrize("limit", [1, 2])
def test_model_limit_does_not_count_controller(client, tools, monkeypatch, limit):
    ident, send = channel_session(client, "pwa", "ru")
    attempts = []
    question = "Когда поезд прибывает в Минск?"

    def respond(role, request):
        attempts.append(role)
        if role == "fallback":
            return {"intent": "clarify", "clarification": {"missing": ["transfer time"], "question": question}}

    install(monkeypatch, respond)
    configure(dialogue_model_calls=limit)
    send(1, "Мы с поезда")
    assert attempts == ["primary", "fallback"][:limit]
    assert (question in state(ident)[1][0]) == (limit == 2)


@pytest.mark.parametrize("repeats", [0, 1, 2])
def test_repeated_proposal_cannot_bypass_limits_by_changing_its_id(client, tools, monkeypatch, repeats):
    ident, send = channel_session(client, "pwa", "ru")
    calls = trace_calls(monkeypatch)
    install(monkeypatch, lambda *_: {"intent": "plan", "people": 2, "date_options": [{"start": DAY, "end": DAY}],
                                    "tasks": [{"tool": "read_catalog", "id": f"a{index}", "arguments": {}}
                                              for index in range(repeats + 2)]})
    configure(dialogue_repeats=repeats)
    monkeypatch.setattr(domain_mcp, "catalog_for_period", lambda q: observation())
    send(1, "Нас двое 2032-01-03")
    assert calls == ["read_case_context", "update_case_context"]
    assert len(state(ident)[1]) == 1


def test_default_boundaries_and_new_evidence():
    from services.api.viapol import turn_limits
    from services.api.viapol.tool_plan import Proposal

    budget = turn_limits.Budget(store.local_defaults(include_local=False))
    budget.tool("read_case_context")
    for _ in range(10):
        budget.tool("read_catalog")
    with pytest.raises(turn_limits.Reached):
        budget.tool("read_program")
    budget.tool("update_case_context")
    assert budget.remaining_calls == 0
    assert [budget.model() for _ in range(5)] == [True] * 4 + [False]
    assert not budget.remaining_models
    task = Proposal(id="details", tool="read_program", arguments={"url": URL})
    budget.proposals([task])
    budget.proposals([task])
    with pytest.raises(turn_limits.Reached):
        budget.proposals([task])
    budget.progress(observation())
    budget.proposals([task])
    budget.proposals([task])
    budget.progress(observation())
    with pytest.raises(turn_limits.Reached):
        budget.proposals([task])


def test_restart_does_not_reset_optional_work_or_duplicate_an_answer(tools, monkeypatch):
    from tests.test_case_context import incoming

    attempted = []

    def model(role, request):
        attempted.append(role)
        return {"intent": "plan", "people": 2, "date_options": [{"start": DAY, "end": DAY}]}

    install(monkeypatch, model)
    configure(dialogue_model_calls=2, dialogue_mcp_calls=3)
    item = incoming()
    original = domain_mcp._request
    calls = []

    async def interrupt(name, *args):
        if name == "read_catalog":
            calls.append(name)
            raise ConnectionError("lost MCP connection")
        return await original(name, *args)

    monkeypatch.setattr(domain_mcp, "_request", interrupt)
    with pytest.raises(ConnectionError):
        ingress.execute(item)
    ingress.fail(item)
    with store.connect() as db:
        db.execute("UPDATE inbox SET next_attempt=NULL")
        assert not db.execute("SELECT 1 FROM messages WHERE author='ai'").fetchone()
    assert ingress.process_one("public", stream=item["stream_key"])["processed"]
    assert not ingress.process_one("public", stream=item["stream_key"])["processed"]
    assert calls == ["read_catalog"] and attempted == ["primary", "primary"]
    with store.connect() as db:
        assert db.execute("SELECT count(*) AS n FROM messages WHERE primary_answer AND author='ai'").fetchone()["n"] == 1
        assert db.execute("SELECT count(*) AS n FROM outbox WHERE public_message IS NOT NULL").fetchone()["n"] == 1
