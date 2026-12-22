"""AE165–168. Exercise limits at the actual model and MCP boundaries."""

import tomllib
from threading import Event

import pytest
from psycopg.types.json import Jsonb

from services.api.viapol import admin_settings, domain_mcp, ingress, store, turn_limits
from services.api.viapol.agenda import Agenda
from tests.test_admin_lifecycle import CHIEF
from tests.test_admin_lifecycle import panel as panel  # noqa: PLC0414
from tests.test_case_context import client as client  # noqa: PLC0414
from tests.test_case_context import tools as tools  # noqa: PLC0414
from tests.test_contextual_questions import install, state
from tests.test_departure_verification import setup
from tests.test_dialogue_graph import DAY, STAMP, URL, channel_session, observation

DEFAULTS = {"dialogue_mcp_calls": 12, "dialogue_model_calls": 16, "dialogue_parallel_reads": 4,
            "dialogue_repeats": 1, "dialogue_repairs": 3}


def configure(**values):
    with store.connect() as db:
        cfg = store.config(db)
        cfg["itinerary"].update(values)
        db.execute("UPDATE settings SET value=%s", (Jsonb(cfg),))


def test_limits_import_export_and_persistence(panel):
    config = panel.get("/admin/config", auth=CHIEF).raise_for_status().json()
    assert DEFAULTS.items() <= config["values"]["itinerary"].items()
    changes = dict(zip(DEFAULTS, [7, 3, 2, 0, 2], strict=True))
    body = {"revision": config["revision"], "replace": False,
            "text": "[itinerary]\n" + "\n".join(f"{key} = {value}" for key, value in changes.items())}
    pre = panel.post("/admin/preview", auth=CHIEF, json=body).raise_for_status().json()
    body.update(password=CHIEF[1], preview=pre["preview"])
    panel.post("/admin/apply", auth=CHIEF, json=body).raise_for_status()
    exported = tomllib.loads(panel.get("/admin/export", auth=CHIEF).raise_for_status().text)
    assert changes.items() <= exported["itinerary"].items()
    with store.connect() as db:
        assert changes.items() <= store.config(db)["itinerary"].items()
    for key, value in zip(DEFAULTS, (2, 0, 0, -1, -1), strict=True):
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
        if role == "primary":
            return turn_limits.Failure("timeout")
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
    assert [budget.model() for _ in range(17)] == [True] * 16 + [False]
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


@pytest.mark.parametrize("limit", [3, 4])
def test_restart_does_not_reset_optional_work_or_duplicate_an_answer(tools, monkeypatch, limit):
    from tests.test_case_context import incoming

    attempted = []

    def model(role, request):
        attempted.append(role)
        return {"intent": "plan", "people": 2, "date_options": [{"start": DAY, "end": DAY}]}

    install(monkeypatch, model)
    configure(dialogue_model_calls=2, dialogue_mcp_calls=limit)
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
    assert calls == ["read_catalog"] and attempted == (["primary", "primary"] if limit == 4 else ["primary"])
    with store.connect() as db:
        row = db.execute("SELECT event FROM inbox WHERE bot='public'").fetchone()["event"]
        assert row["dialogue_usage"]["reads"] == (4 if limit == 4 else 2)
        assert row["diagnostics"]["publication"]["result"] == ("answered" if limit == 4 else "stopped")
        assert db.execute("SELECT count(*) AS n FROM messages WHERE author IN ('ai','system')").fetchone()["n"] == 1
        if limit == 4:
            assert db.execute("SELECT count(*) AS n FROM messages WHERE primary_answer AND author='ai'").fetchone()["n"] == 1
        assert db.execute("SELECT count(*) AS n FROM outbox WHERE public_message IS NOT NULL").fetchone()["n"] == 1


def test_recovery_preserves_every_call_and_step(client):
    from services.api.viapol import turn_limits
    from services.api.viapol.tool_plan import Proposal
    from tests.test_case_context import incoming

    task = Proposal(id="old", tool="read_program", arguments={"url": URL})
    item = incoming()
    with store.connect() as db:
        cfg = store.config(db)
        saved = ingress.held(db, item)
        turn_limits.begin_attempt(db, saved, cfg)
    with turn_limits.scope(cfg, saved) as first:
        first.tool("read_case_context")
        first.tool("read_program")
        first.data_seconds()
        first.proposals([task, task])
        for _ in range(15):
            assert first.model()
    ingress.fail(item)
    with store.connect() as db:
        db.execute("UPDATE inbox SET next_attempt=NULL")
    again = ingress.claim("public")
    with store.connect() as db:
        saved = ingress.held(db, again)
        turn_limits.begin_attempt(db, saved, cfg)
    with turn_limits.scope(cfg, saved) as second:
        assert second.remaining_calls == 10
        assert second.data_seconds() < 60
        assert second.model() and not second.model()
        with pytest.raises(turn_limits.Reached, match="repeat_limit"):
            second.proposals([task.model_copy(update={"id": "new"})])
        for _ in range(9):
            second.tool("read_catalog")
        with pytest.raises(turn_limits.Reached, match="tool_limit"):
            second.tool("read_facts")
        second.tool("update_case_context")
        assert second.remaining_calls == 0
    with store.connect() as db:
        assert URL not in str(ingress.held(db, again)["event"]["dialogue_usage"])
        ingress.complete(db, again)
    new = incoming(2)
    assert turn_limits.Budget(cfg, new).remaining_models == 16


def test_repairs_are_per_step_and_distinct_from_repeats():
    from services.api.viapol import turn_limits

    budget = turn_limits.Budget(store.local_defaults(include_local=False))
    for reason in ("missing_field", "wrong_type", "unsupported_claim"):
        assert budget.repair("participation", reason)
    assert not budget.repair("participation", "source_conflict")
    assert budget.repair("price", "source_conflict")
    assert budget.repair("duration", "wrong_type")
    assert not budget.repair("duration", "wrong_type")
    assert budget.repair("meals", "unconfirmed")


def test_inbound_cannot_supply_usage_or_extend_deadline(client):
    from tests.test_telegram_isolation import update

    with store.connect() as db:
        event = update(761, 761, "Несвиж") | {"dialogue_usage": {"models": -100},
                 "dialogue_deadline": 9999999999, "dialogue_data_deadline": 9999999999, "dialogue_limits": {}}
        assert ingress.accept(db, "public", event)
        stored = db.execute("SELECT event FROM inbox").fetchone()["event"]
        assert not {"dialogue_usage", "dialogue_deadline", "dialogue_data_deadline", "dialogue_limits"} & stored.keys()


def test_expired_recovery_cannot_call_model_or_publish_stale_turn(tools, monkeypatch):
    from tests.test_case_context import incoming, prepare

    original = incoming()
    prepare(original)
    with store.connect() as db:
        db.execute("""UPDATE inbox SET event=event || '{"dialogue_deadline":1}'::jsonb""")
    monkeypatch.setattr(ingress, "calculate", lambda *_a, **_kw: pytest.fail("Restarted expired turn"))
    assert ingress.execute(original)
    with store.connect() as db:
        row = db.execute("SELECT done,event FROM inbox").fetchone()
        assert row["done"] and row["event"]["dialogue_deadline"] == 1
        assert row["event"]["diagnostics"]["publication"]["result"] == "stopped"
        assert not db.execute("SELECT 1 FROM messages WHERE body='Для двоих'").fetchone()
        assert not db.execute("SELECT 1 FROM transfers").fetchone()
    assert not ingress.process_one("public")["processed"]


def test_repeat_exhaustion_prunes_dependents_but_runs_independent_steps():
    from services.api.viapol import agenda
    from services.api.viapol.tool_plan import Proposal

    tasks = [Proposal(id=f"p{i}", tool="read_program", arguments={"url": URL}) for i in range(3)]
    tasks.append(Proposal(id="dependent", tool="search_knowledge", arguments={"question": "Workshop"},
                          depends_on=["p0"]))
    tasks.append(Proposal(id="prices", tool="read_catalog", arguments={}))
    tasks.append(Proposal(id="meals", tool="read_facts", arguments={}))
    flow = Agenda.start({"cfg": {}})
    result = agenda.plan({"intent": "program", "profile": {}, "tasks": tasks, "agenda": flow})
    assert {step.id for step in result["tasks"]} == {"prices", "meals"}
    try:
        flow.dispatch(lambda task: task.id)
        while flow.pending:
            flow.receive()
        assert flow.completed == {"prices": "prices", "meals": "meals"}
    finally:
        flow.close()


def test_privacy_stop_survives_lease_loss(client):
    from services.api.viapol import turn_limits
    from tests.test_case_context import incoming

    item = incoming()
    with store.connect() as db:
        cfg = store.config(db)
    with turn_limits.scope(cfg, item) as budget:
        budget.block_privacy()
    ingress.fail(item)
    with store.connect() as db:
        db.execute("UPDATE inbox SET next_attempt=NULL")
    with turn_limits.scope(cfg, ingress.claim("public")) as retry:
        assert not retry.model()
        for tool in ("read_program", "search_knowledge", "recheck_departure"):
            with pytest.raises(turn_limits.Reached, match="controller_refused"):
                retry.tool(tool)
        assert retry.remaining_calls == 12
        retry.tool("read_case_context")
        retry.tool("update_case_context")
        assert retry.remaining_calls == 10


def test_prioritize_finishing_at_240_seconds(monkeypatch):
    from services.api.viapol import turn_limits

    clock = [0.0]
    monkeypatch.setattr(turn_limits, "monotonic", lambda: clock[0])
    budget = turn_limits.Budget(store.local_defaults(include_local=False))
    for when, finishing, work, remaining in (
        (90, False, 210, 270), (239.99, False, 60.01, 120.01), (240, True, 60, 120),
        (240.01, True, 59.99, 119.99), (299.99, True, 0.01, 60.01), (300, True, 0, 60),
        (300.01, True, 0, 59.99), (359.99, True, 0, 0.01), (360, True, 0, 0), (360.01, True, 0, 0),
    ):
        clock[0] = when
        assert budget.finishing is finishing
        assert budget.work_seconds() == pytest.approx(work)
        assert budget.remaining_seconds() == pytest.approx(remaining)
    assert not budget.model()


def test_real_transport_counts_fallback_and_reserves_verification(monkeypatch):
    from services.api.viapol import dialogue, turn_limits
    from tests.test_model_privacy import openai_turn, provider

    cfg = openai_turn()["cfg"]
    with provider(monkeypatch, primary_timeout=True) as calls, turn_limits.scope(cfg) as budget:
        for _ in range(7):
            assert not turn_limits.invoke(dialogue._call_model, cfg, "primary", "Ask", "Where?")
            assert turn_limits.invoke(dialogue._call_model, cfg, "fallback", "Ask", "Where?")
        assert turn_limits.invoke(dialogue._call_model, cfg, "controller", "Check", "Where?") == "SAFE"
        assert budget.remaining_models == 2
        assert turn_limits.invoke(dialogue._call_model, cfg, "fallback", "Draft", "Where?", reserve=1)
        assert not turn_limits.invoke(dialogue._call_model, cfg, "fallback", "New draft", "Where?", reserve=1)
        assert turn_limits.invoke(dialogue._call_model, cfg, "fallback", "Verify", "Where?")
        assert not turn_limits.invoke(dialogue._call_model, cfg, "fallback", "Another", "Where?")
        assert len(calls) == 17


def test_timeout_during_context_read_completes_without_retry(tools, monkeypatch):
    from services.api.viapol import case_context, turn_limits
    from tests.test_case_context import incoming

    def expire(*_):
        raise turn_limits.Reached("insufficient_time")

    monkeypatch.setattr(case_context, "invoke", expire)
    item = incoming()
    assert ingress.execute(item)
    with store.connect() as db:
        row = db.execute("SELECT event,done FROM inbox").fetchone()
        assert row["done"] and row["event"]["diagnostics"]["publication"]["result"] == "stopped"
        assert db.execute("SELECT count(*) AS n FROM messages WHERE author='system'").fetchone()["n"] == 1


def test_repair_limit_persists_but_different_revisions_are_allowed(client):
    from services.api.viapol import turn_limits
    from tests.test_case_context import incoming

    item = incoming()
    with store.connect() as db:
        cfg = store.config(db)
    with turn_limits.scope(cfg, item) as budget:
        assert budget.repair("program", "missing_field", proposal="first")
        assert budget.repair("program", "missing_field", proposal="second")
    ingress.fail(item)
    with store.connect() as db:
        db.execute("UPDATE inbox SET next_attempt=NULL")
    with turn_limits.scope(cfg, ingress.claim("public")) as retry:
        assert retry.repair("program", "unsupported_claim", proposal="third")
        assert not retry.repair("program", "wrong_type", proposal="fourth")
        assert retry.repair("alternative", "wrong_type", proposal="fourth")


def test_graph_cannot_restore_pruned_proposal_via_rebinding():
    from services.api.viapol import agenda, catalog_workflow
    from services.api.viapol.tool_plan import Proposal

    tasks = [Proposal(id=f"p{i}", tool="read_program", arguments={"url": URL}) for i in range(3)]
    tasks.append(Proposal(id="prices", tool="read_catalog", arguments={}))
    flow = Agenda.start({"cfg": {}})
    t = {"profile": {"people": 1, "start": DAY}, "intent": "program_availability", "tasks": tasks, "agenda": flow}
    t.update(agenda.plan(t))
    flow.tasks.clear()  # As in catalog_workflow.prepare after validating the selected departure.
    flow.evidence["day"] = DAY
    catalog_workflow.bind_program(t, URL)
    assert [task.tool for task in flow.ready()] == ["read_catalog"]


def test_retry_cannot_raise_original_limits_when_admin_changes_configuration(client):
    from services.api.viapol import turn_limits
    from tests.test_case_context import incoming

    item = incoming()
    with store.connect() as db:
        cfg = store.config(db)
        cfg["itinerary"]["dialogue_model_calls"] = 1
        cfg["timeouts"].update(llm_fallback_seconds=3, dialogue_turn_seconds=120,
                               dialogue_finish_seconds=90, dialogue_save_seconds=5)
        saved = ingress.held(db, item)
        turn_limits.begin_attempt(db, saved, cfg)
    with turn_limits.scope(cfg, saved) as initial:
        assert initial.model()
    ingress.fail(item)
    with store.connect() as db:
        db.execute("UPDATE inbox SET next_attempt=NULL")
    item = ingress.claim("public")
    with store.connect() as db:
        updated = store.config(db)
        saved = ingress.held(db, item)
        turn_limits.begin_attempt(db, saved, updated)
    with turn_limits.scope(updated, saved) as resumed:
        assert not resumed.model()
        assert resumed.remaining_models == 0
        assert updated["timeouts"]["llm_fallback_seconds"] == 3
        assert 119 < resumed.remaining_seconds() <= 120
        assert resumed.finish_at == resumed.turn_start + 90 and resumed.write_reserve == 5
    with store.connect() as db:
        assert store.config(db)["itinerary"]["dialogue_model_calls"] == 16
        assert store.config(db)["timeouts"]["llm_fallback_seconds"] == 60


def test_recheck_timestamp_is_not_new_evidence_and_zero_repeats_allows_changed_proposal():
    from services.api.viapol import turn_limits
    from services.api.viapol.tool_plan import Proposal

    budget = turn_limits.Budget({"itinerary": {"dialogue_repeats": 0}})
    task = Proposal(id="route", tool="read_program", arguments={"url": URL})
    budget.progress({"source": URL, "checked_at": "2032-05-15T12:00:00Z", "data": {"price": 45}})
    assert budget.proposals([task]) == [task]
    budget.progress({"source": URL, "checked_at": "2032-05-15T12:01:00Z", "data": {"price": 45}})
    with pytest.raises(turn_limits.Reached, match="repeat_limit"):
        budget.proposals([task])
    budget.progress({"source": URL, "checked_at": "2032-05-15T12:02:00Z", "data": {"price": 54}})
    assert budget.proposals([task]) == [task]
    assert budget.repair("description", "unconfirmed", proposal="first")
    assert budget.repair("description", "unconfirmed", proposal="second")
    assert not budget.repair("description", "unconfirmed", proposal="second")


def test_privacy_stop_supersedes_partial_results():
    from services.api.viapol import dialogue

    state = {"cfg": {}, "profile": {}, "lang": "ru", "message_id": 42}
    flow = Agenda.start(state)
    flow.budget.block_privacy()
    stopped = dialogue.limited_answer(state, flow)
    assert stopped["unavailable"] and not stopped["primary_answer"]
    assert stopped["actions"][0]["action"] == "staff-question:42"
    assert stopped["profile"]["fallback_question"] == 42


def test_last_retry_wakes_before_deadline_and_does_not_claim_other_turn(client, monkeypatch):
    from tests.test_case_context import incoming

    item = incoming()
    with store.connect() as db:
        turn_limits.begin_attempt(db, ingress.held(db, item), store.config(db))
        db.execute("""UPDATE inbox SET event=event || jsonb_build_object('dialogue_deadline',
                       extract(epoch FROM clock_timestamp()) + 61)""")
    timers = []
    monkeypatch.setattr(ingress, "Timer", lambda delay, wake: timers.append((delay, wake)) or
                        type("Timer", (), {"start": lambda self: None})(), raising=False)
    ingress.fail(item)
    assert len(timers) == 1
    delay, wake = timers[0]
    assert 0 < delay <= 1
    assert not ingress.claim("public")
    # Do not replace next_attempt: it fences this wake-up from a later cycle.
    with store.connect() as db:
        db.execute("SELECT pg_sleep(%s)", (delay,))
    wake()
    with store.connect() as db:
        result = db.execute("SELECT done, attempts, event FROM inbox").fetchone()
        assert result["done"] and result["attempts"] == 2
        assert result["event"]["diagnostics"]["publication"]["result"] == "stopped"
    second = incoming(2)
    with store.connect() as db:
        db.execute("UPDATE inbox SET attempt_id=NULL,attempt_until=NULL WHERE NOT done")
    wake()
    assert ingress.claim("public")["seq"] == second["seq"]
