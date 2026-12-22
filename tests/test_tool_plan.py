"""Validate dialogue proposals against the live domain tool inventory."""

import asyncio
import json
from datetime import UTC, date

import pytest

from services.api.viapol import domain_mcp, telegram_intent, tool_plan
from tests.test_case_context import client as client  # noqa: PLC0414
from tests.test_case_context import tools as tools  # noqa: PLC0414


def task(key, tool="read_catalog", dependencies=(), **arguments):
    return {"id": key, "depends_on": list(dependencies), "tool": tool, "arguments": arguments}


def parse(tasks, definitions):
    return telegram_intent.apply(json.dumps({"intent": "plan", "tasks": tasks}), {}, date.today(), {},
                                 definitions=definitions)


def test_live_inventory_hides_technical_fields_and_service_operations(tools):
    names = tool_plan.DIALOGUE | {"refresh_programs", "probe_knowledge"}
    inventory = asyncio.run(domain_mcp.list_tools(names, 5))
    assert {tool.name for tool in inventory} == names == set(domain_mcp.TOOLS)
    assert len(names) == 11
    definitions = tool_plan.expose(inventory, names)
    assert {item["name"] for item in definitions} == tool_plan.DIALOGUE
    for entry in definitions:
        assert entry["description"]
        assert not set(entry["inputSchema"]["properties"]) & {
            "ticket", "sequence", "bot", "case", "case_id", "attempt", "expected_version", "operation_id",
            "verification_id", "changes",
        }
    accepted = parse([task("lookup"), task("detail", "read_program", ["lookup"],
                                             url="https://viapol.by/nesvizh.htm")], definitions)
    assert accepted["tasks"][1].depends_on == ["lookup"]
    assert parse([task("write", "handoff_case", ticket="fake")], definitions) is None


@pytest.mark.parametrize("tasks", [
    [task("a", "unlisted")], [task("a", "read_facts")], [task("a", "probe_knowledge")],
    [task("a", "read_program")], [task("a", start=5)], [task("a", extra=True)],
    [task("a", start="2027-03-04", end="2027-02-01")], [task("a"), task("a")],
    [task("a", dependencies=["missing"])],
    [task("a", dependencies=["b"]), task("b", dependencies=["a"])],
    [task("a") | {"case_id": 1}], [task("a", "read_program", url="https://other.invalid/a.htm")],
])
def test_invalid_plan_is_rejected_before_any_call(tasks):
    definitions = [{"name": name, "inputSchema": domain_mcp.TOOLS[name][0].model_json_schema()}
                   for name in ("read_catalog", "read_program")]
    assert parse(tasks, definitions) is None


def test_live_schema_can_further_restrict_api_contract():
    schema = {"type": "object", "properties": {"start": {"type": "string"}}, "required": ["start"]}
    definitions = [{"name": "read_catalog", "inputSchema": schema}]
    assert parse([task("a")], definitions) is None
    assert parse([task("a", start="2027-01-01", end="2027-01-02")], definitions) is None
    assert parse([task("a", start="2027-01-01")], definitions)


def test_changed_access_blocks_read_before_call(tools, monkeypatch):
    from services.api.viapol import case_context, store
    from tests.test_case_context import incoming

    item = incoming()
    with store.connect() as db:
        case = db.execute("SELECT * FROM cases").fetchone()
        db.execute("UPDATE cases SET selection_version=selection_version+1")
    monkeypatch.setattr(domain_mcp, "session", lambda *a: pytest.fail("MCP access before authorization"))
    with case_context.authorized_reads(case, item), pytest.raises(ValueError, match="obsolete"):
        asyncio.run(domain_mcp.call_tool("read_catalog", {}, {"read_catalog"}, 4))


@pytest.mark.parametrize("correct", [True, False])
def test_primary_cannot_execute_unadvertised_tasks(monkeypatch, correct):
    from services.api.viapol import dialogue, store

    monkeypatch.setenv("VIAPOL_MCP_REQUIRED", "1")
    calls = []

    async def definitions(*args):
        return []

    def respond(cfg, role, instruction, content):
        calls.append(role)
        tasks = [task("admin", "refresh_programs")] if not correct or len(calls) == 1 else []
        return json.dumps({"intent": "plan", "people": 2, "tasks": tasks})

    monkeypatch.setattr(domain_mcp, "list_tools", definitions)
    monkeypatch.setattr(dialogue, "approved_fragments", lambda t, fragments, **kw: fragments)
    monkeypatch.setattr(dialogue, "_call_model", respond)
    from datetime import datetime
    result = dialogue.interpret_telegram({"profile": {}, "lang": "ru", "text": "Поездка на двоих",
                                        "model_messages": [("Поездка на двоих", datetime.now(UTC))],
                                        "cfg": store.local_defaults(include_local=False)})
    assert calls == ["primary", "primary"]
    if correct:
        assert result["tasks"] == [] and result["profile"]["people"] == 2
    else:
        assert result["intent"] == "model_unavailable" and not result.get("tasks")
