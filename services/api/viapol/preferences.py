"""Apply a model's proposed edits to a copy of the current search."""
from typing import Annotated, Literal

from pydantic import Field, PositiveInt, StringConstraints, TypeAdapter
from viapol_mcp.models import MCPModel

Description = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500,
                                               pattern=r"^[^<>]+$")]
ClearField = Literal["route", "date_options", "budget", "duration_days", "interests", "priority",
                     "accommodation", "departure_city", "earliest_departure", "people", "adults",
                     "children", "party_sizes", "party_decision_date"]
Kind = Literal["required", "forbidden", "preferred"]


class Wish(MCPModel):
    description: Description
    kind: Kind
    priority: PositiveInt | None = None


class Condition(Wish):
    id: PositiveInt
    active: bool = True
    source: Literal["legacy", "tourist"]
    created_by: PositiveInt | None = None
    changed_by: PositiveInt | None = None


class Add(Wish):
    op: Literal["add"]


class Replace(Wish):
    op: Literal["replace"]
    target: PositiveInt


class Remove(MCPModel):
    op: Literal["remove"]
    target: PositiveInt


Edit = Annotated[Add | Replace | Remove, Field(discriminator="op")]
Stored = TypeAdapter(list[Condition])


def conditions(profile):
    if "conditions" in profile:
        rows = Stored.validate_python(profile["conditions"], strict=True)
        if len({row.id for row in rows}) != len(rows):
            raise ValueError("Duplicate condition")
        return rows
    if old := profile.get("special_conditions"):
        return [Condition(id=1, source="legacy", kind="required", description=old)]
    return []


def update(profile, data, message_id):
    if len(set(data.clear)) != len(data.clear):
        raise ValueError("Repeated removal")
    for field in data.clear:
        if getattr(data, field) is not None or (field == "date_options" and data.weekday):
            raise ValueError("Conflicting edit")
        profile.pop(field, None)
        if field == "date_options":
            profile.pop("start", None)
            profile.pop("end", None)
        if field == "party_sizes":
            profile.pop("party_decision_date", None)
    if not data.condition_edits and not data.special_conditions:
        return
    rows = conditions(profile)
    existing = {row.id: row for row in rows if row.active}
    edits = list(data.condition_edits)
    if data.special_conditions:
        if edits:
            raise ValueError("Ambiguous condition format")
        edits.append(Add(op="add", description=data.special_conditions, kind="required"))
    for edit in edits:
        if isinstance(edit, Add):
            if any(row.active and row.description == edit.description for row in rows):
                continue
        else:
            old = existing.pop(edit.target, None)
            if old is None:
                raise ValueError("Unknown condition")
            old.active = False
            old.changed_by = message_id
            if isinstance(edit, Remove):
                continue
        rows.append(Condition(id=max((x.id for x in rows), default=0) + 1,
                              description=edit.description, kind=edit.kind, priority=edit.priority,
                              source="tourist", created_by=message_id))
    profile["conditions"] = Stored.dump_python(rows, mode="json")
    active = [row.description for row in rows if row.active]
    if active:
        profile["special_conditions"] = ", ".join(active)
    else:
        profile.pop("special_conditions", None)


def update_party(p, data):
    sizes = sorted(set(data.party_sizes or []))
    people = data.people
    if sizes:
        if len(sizes) < 2 or (people is not None and people not in sizes):
            raise ValueError("Invalid alternatives")
        people = sizes[0]
        p["party_sizes"] = sizes
    if people is not None and people != p.get("people"):
        if not sizes:
            p.pop("party_sizes", None)
            p.pop("party_decision_date", None)
        p["people"] = people
    for field in ("adults", "children"):
        if (value := getattr(data, field)) is not None:
            p[field] = value
    components_changed = data.adults is not None or data.children is not None
    if components_changed and "adults" in p and ("children" in p or people is None):
        total = p["adults"] + p.get("children", 0)
        if people is not None and total != people:
            raise ValueError("Inconsistent party")
        p["people"] = total
    if total := p.get("people"):
        if (people is not None and not components_changed and "adults" in p and "children" in p
                and p["adults"] + p["children"] != total):
            p.pop("adults")
            p.pop("children")
        if p.get("adults", 0) + p.get("children", 0) > total:
            raise ValueError("Inconsistent party")
        if p.get("party_sizes") and total not in p["party_sizes"]:
            alternatives = sorted({total, *p["party_sizes"][1:]})
            if alternatives[0] != total or len(alternatives) < 2:
                raise ValueError("Ambiguous alternatives")
            p["party_sizes"] = alternatives
