"""Least-privilege projection of discovered domain tools for the dialogue model."""

import re
from graphlib import CycleError, TopologicalSorter
from typing import Annotated

from pydantic import Field, JsonValue, TypeAdapter
from viapol_mcp.models import MCPModel

from . import domain_mcp

# The API binds the lease, credentials, card, command and publication data.
FIELDS = {
    "read_case_context": {"sections"},
    "update_case_context": {"operation"},
    "read_catalog": {"start", "end"},
    "read_program": {"url"},
    "read_comparison": {"url"},
    "read_facts": set(),
    "search_knowledge": {"question"},
    "recheck_departure": set(),
    "handoff_case": set(),
}
DIALOGUE = frozenset(FIELDS)
TaskId = Annotated[str, Field(pattern=r"^[a-zA-Z][a-zA-Z0-9_-]{0,63}$")]


class Proposal(MCPModel):
    id: TaskId
    depends_on: list[TaskId] = Field(default_factory=list)
    tool: str
    arguments: dict[str, JsonValue]


def eligible(turn):
    if turn.get("case_mode") == "human":
        return set()
    text = turn["text"]
    allowed = {"read_catalog", "read_program"}
    if turn.get("context_read"):
        allowed |= {"read_case_context", "update_case_context"}
    if re.search(r"https?://", text, re.IGNORECASE):
        allowed.add("read_comparison")
    if re.search(r"компани|виапол|viapol|company|сравн|compar", text, re.IGNORECASE):
        allowed.add("read_facts")
    kb = turn["cfg"].get("knowledge_base", {})
    if kb.get("enabled") and kb.get("api_url"):
        allowed.add("search_knowledge")
    if text.startswith(("pick:", "/fare accept ")):
        allowed |= {"recheck_departure", "handoff_case"}
    if re.search(r"сотрудник|оператор|связ|брон|позвон|резерв|staff|agent|contact|call me|book", text, re.IGNORECASE):
        allowed.add("handoff_case")
    return allowed


def expose(inventory, allowed):
    definitions = []
    for tool in inventory:
        name = tool.name
        if name not in allowed or name not in FIELDS:
            continue
        schema = tool.inputSchema
        fields = FIELDS[name]
        properties = {key: spec for key, spec in schema.get("properties", {}).items() if key in fields}
        visible = {"type": "object", "properties": properties}
        if required := [key for key in schema.get("required", []) if key in fields]:
            visible["required"] = required
        definitions.append({"name": name, "description": tool.description, "inputSchema": visible})
    return definitions


class UnavailableTool(ValueError):
    pass


class InvalidDependency(ValueError):
    pass


def validate(tasks, definitions):
    schemas = {d["name"]: d["inputSchema"] for d in definitions}
    ids = {task.id for task in tasks}
    if len(ids) != len(tasks):
        raise InvalidDependency("Duplicate task")
    for task in tasks:
        args = task.arguments
        if task.tool not in schemas or task.tool not in DIALOGUE:
            raise UnavailableTool("Unavailable tool")
        schema = schemas[task.tool]
        if (not args.keys() <= FIELDS[task.tool] & schema["properties"].keys()
                or not set(schema.get("required", [])) <= args.keys()):
            raise ValueError("Invalid tool fields")
        if not set(task.depends_on) <= ids or len(set(task.depends_on)) != len(task.depends_on):
            raise InvalidDependency("Invalid dependency")
        if task.tool in {"read_case_context", "update_case_context"}:
            model = domain_mcp.TOOLS[task.tool][0]
            for field in FIELDS[task.tool]:
                TypeAdapter(model.model_fields[field].rebuild_annotation()).validate_python(args.get(field), strict=True)
        elif task.tool not in {"recheck_departure", "handoff_case"}:
            domain_mcp.TOOLS[task.tool][0].model_validate(args)
    try:
        tuple(TopologicalSorter({task.id: task.depends_on for task in tasks}).static_order())
    except CycleError:
        raise InvalidDependency("Dependency cycle") from None
