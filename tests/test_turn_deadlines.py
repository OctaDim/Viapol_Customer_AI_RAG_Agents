"""Turn deadlines apply to both direct and parallel calls, independently of socket activity."""

import asyncio
import json
from datetime import date
from time import monotonic

import httpx
import pytest
from viapol_mcp import site

from services.api.viapol import (
    agenda,
    dialogue,
    domain_mcp,
    telegram_intent,
    turn_limits,
)


def test_data_time_begins_on_dispatch_not_at_interpretation(monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(turn_limits, "monotonic", lambda: clock[0])
    flow = agenda.Agenda.start({"cfg": {"timeouts": {"dialogue_data_seconds": 40, "dialogue_turn_seconds": 90}}})
    try:
        clock[0] += 42
        flow.add("read_catalog", {})
        flow.dispatch(lambda _: True)
        assert flow.budget.data_seconds() == 40
        flow.receive()
        clock[0] += 39
        assert flow.budget.data_seconds() == 1
        clock[0] += 2
        flow.add("read_program", {})
        with pytest.raises(turn_limits.Reached):
            flow.dispatch(lambda _: True)
        assert flow.budget.remaining_seconds() == 7
    finally:
        flow.close()


@pytest.mark.parametrize("parallel", [False, True])
@pytest.mark.parametrize("cutoff", ["dialogue_data_seconds", "dialogue_turn_seconds"])
def test_late_domain_read_cannot_publish(monkeypatch, parallel, cutoff):
    async def slow(*args):
        for _ in range(40):
            await asyncio.sleep(.01)
        return "late"

    def read(*_):
        return asyncio.run(domain_mcp.call_tool("read_catalog", {}, {"read_catalog"}, 3))

    monkeypatch.setattr(domain_mcp, "_request", slow)
    cfg = {"timeouts": {cutoff: .09}}
    with turn_limits.scope(cfg) as budget:
        flow = agenda.Agenda.start({"cfg": cfg})
        start = monotonic()
        try:
            with pytest.raises(turn_limits.Reached):
                if parallel:
                    flow.add("read_catalog", {})
                    flow.dispatch(read)
                    flow.receive()
                else:
                    read()
            assert not flow.completed and monotonic() - start < .32
            assert budget.remaining_seconds() > 0 or cutoff == "dialogue_turn_seconds"
        finally:
            flow.close()


def test_expired_turn_prohibits_mutations(monkeypatch):
    with turn_limits.scope({}) as budget:
        monkeypatch.setattr(turn_limits, "monotonic", lambda: budget.deadline)
        with pytest.raises(turn_limits.Reached):
            budget.tool("handoff_case")


@pytest.mark.parametrize(("goals", "intent"), [
    (["departures"], "plan"), (["program"], "program"), (["program", "availability"], "program_availability"),
])
def test_goal_not_tools_controls_route(goals, intent):
    tasks = [{"id": name, "tool": name, "arguments": {}} for name in ("read_program", "read_catalog")]
    tasks[0]["arguments"] = {"url": "https://viapol.by/nesvizh.htm"}
    definitions = [{"name": t["tool"], "inputSchema": {"properties": t["arguments"]}} for t in tasks]
    proposal = {"intent": "program_availability", "requested_results": goals, "tasks": tasks}
    turn = telegram_intent.apply(json.dumps(proposal), {}, date.today(), {}, definitions=definitions)
    assert turn
    turn["agenda"] = agenda.Agenda.start({"cfg": {}})
    assert agenda.plan(turn)["intent"] == intent


def test_partial_answer_retains_confirmed_cards():
    from tests.test_dialogue_graph import observation

    flow = agenda.Agenda.start({"cfg": {}})
    flow.evidence.update(confirmed=observation().rows, preferences={"people": 2})
    result = dialogue.limited_answer({"lang": "ru", "profile": {}}, flow)
    assert result["cards"] == result["profile"]["options"]
    assert result["cards"][0]["date"] == flow.evidence["confirmed"][0].date


def test_absolute_website_timeout_with_continuous_data(monkeypatch):
    async def trickle(self, url):
        for _ in range(40):
            await asyncio.sleep(.01)
        return httpx.Response(200, request=httpx.Request("GET", url), text="<html></html>")

    monkeypatch.setattr(httpx.AsyncClient, "get", trickle)
    monkeypatch.setattr(httpx, "get", lambda *a, **kw: pytest.fail("unbounded sync read"))
    start = monotonic()
    with pytest.raises(httpx.TimeoutException):
        site.read_schedule("https://viapol.by/schedule", .1)
    assert monotonic() - start < .35


def test_result_arrived_in_time_while_graph_was_assessing_a_sibling(monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(turn_limits, "monotonic", lambda: clock[0])
    flow = agenda.Agenda.start({"cfg": {"timeouts": {"dialogue_data_seconds": 4, "dialogue_turn_seconds": 30}}})
    try:
        task = flow.add("read_catalog", {})
        flow.dispatch(lambda _: "availability")
        flow.pending[task.id].result(timeout=1)
        clock[0] += 6
        assert flow.receive() == task.id
        assert flow.completed[task.id] == "availability"
    finally:
        flow.close()


@pytest.mark.parametrize("goals", [["program", "unknown"], ["program", "program"], ["departures", "departures"]])
def test_invalid_goal_combinations_cannot_create_extra_actions(goals):
    payload = {"intent": "plan", "requested_results": goals}
    assert telegram_intent.apply(json.dumps(payload), {}, date.today(), {}) is None


def test_waiting_for_read_slot_does_not_spend_a_call_or_bypass_privacy_stop():
    async def run():
        entered, release = asyncio.Event(), asyncio.Event()
        active = set()

        async def read(index):
            async with turn_limits.operation("read_program"):
                active.add(index)
                if len(active) == 4:
                    entered.set()
                await release.wait()

        with turn_limits.scope({}) as budget:
            tasks = [asyncio.create_task(read(i)) for i in range(5)]
            try:
                await asyncio.wait_for(entered.wait(), timeout=1)
                await asyncio.sleep(0.04)
                assert len(active) == 4 and budget.remaining_calls == 8
                budget.block_privacy()
            finally:
                release.set()
                results = await asyncio.gather(*tasks, return_exceptions=True)
            assert len(active) == 4
            assert sum(isinstance(result, turn_limits.Reached) for result in results) == 1
            assert budget.remaining_calls == 8
    asyncio.run(run())


def test_no_read_debit_after_data_phase_expired(monkeypatch):
    now = [0.0]
    monkeypatch.setattr(turn_limits, "monotonic", lambda: now[0])

    async def read():
        async with turn_limits.operation("read_program"):
            pytest.fail("Data phase is over")

    with turn_limits.scope({}) as budget:
        assert budget.data_seconds() == 60
        now[0] = 60
        with pytest.raises(turn_limits.Reached):
            asyncio.run(read())
        assert budget.remaining_calls == 12


@pytest.mark.parametrize("role", ["primary", "controller", "fallback"])
def test_model_deadline_covers_entire_call_and_never_extends_the_turn(monkeypatch, role):
    from services.api.viapol import model_transport, store

    cfg = store.local_defaults(include_local=False)
    clock = [0.0]
    monkeypatch.setattr(turn_limits, "monotonic", lambda: clock[0])
    monkeypatch.setattr(model_transport, "monotonic", lambda: clock[0])
    monkeypatch.setattr(model_transport, "configured", lambda *_: True)
    with turn_limits.scope(cfg):
        for elapsed in (0.0, 29.99, 30.0, 30.01):
            clock[0] = elapsed
            assert model_transport.deadline(cfg, role, 0.0) == 30
        clock[0] = 111.0
        assert model_transport.deadline(cfg, role, 111.0) == (115 if role == "fallback" else 113)
