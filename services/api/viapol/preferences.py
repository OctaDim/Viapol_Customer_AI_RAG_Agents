"""Apply a model's proposed edits to a copy of the current search."""
import re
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
    public_description: Description | None = None
    description: Description
    kind: Kind
    priority: PositiveInt | None = None


class StoredWish(Wish):
    description: str = Field(min_length=1, max_length=500)


class Revision(StoredWish):
    message: PositiveInt | None = None
    operation: Literal["replace", "repeat", "merge", "remove"]


class Condition(StoredWish):
    history: list[Revision] = Field(default_factory=list)
    alias_of: PositiveInt | None = None
    category: Literal["special_conditions", "interests", "accommodation"] = "special_conditions"
    id: PositiveInt
    active: bool = True
    source: Literal["legacy", "tourist"]
    created_by: PositiveInt | None = None
    changed_by: PositiveInt | None = None


class Add(Wish):
    op: Literal["add"]


class Replace(Wish):
    op: Literal["replace"]
    explicit_relaxation: bool = False
    target: PositiveInt


class Repeat(MCPModel):
    op: Literal["repeat"]
    target: PositiveInt


class Remove(MCPModel):
    op: Literal["remove"]
    target: PositiveInt


Edit = Annotated[Add | Replace | Remove | Repeat, Field(discriminator="op")]
Stored = TypeAdapter(list[Condition])


class Group(MCPModel):
    keep: PositiveInt
    aliases: list[PositiveInt] = Field(min_length=1)
    wording_from: PositiveInt | None = None


def passes_public_text_filter(value):
    return bool(value and any(c.isalpha() for c in value) and not re.search(
        r"[<>@\n]|://|\b(?:condition_id|changed_by|created_by|public_description|special_conditions|"
        r"unresolved_condition|диагноз\w*|diagnos\w*|redacted preference|обезличенное пожелание)\b",
        value, re.IGNORECASE))


def has_label_script(text, lang):
    # A necessary presentation check only. A mixed label may include the
    # official spelling of a place, so meaning and language still need review.
    return bool(re.search("[а-яё]" if lang == "ru" else "[a-z]", text, re.IGNORECASE))


def conditions(profile):
    rows = Stored.validate_python(profile.get("conditions", []), strict=True)
    if len({row.id for row in rows}) != len(rows):
        raise ValueError("Duplicate condition")
    legacy = []
    if not rows and (old := profile.get("special_conditions")):
        legacy.append(("special_conditions", old))
    legacy.extend(("interests", text) for text in profile.get("interests", []))
    if accommodation := profile.get("accommodation"):
        legacy.append(("accommodation", accommodation))
    active = {(row.category, row.description) for row in rows if row.active}
    last = max((row.id for row in rows), default=0)
    for category, text in legacy:
        if (category, text) not in active:
            active.add((category, text))
            last += 1
            rows.append(Condition(id=last, source="legacy",
                                  category=category, description=text,
                                  kind="required" if category == "special_conditions" else "preferred"))
    return rows


def active_requirements(rows):
    return [(row.id, row.description, row.kind, row.priority, row.public_description)
            for row in rows if row.active]


def save(profile, rows):
    if active_requirements(conditions(profile)) != active_requirements(rows) and profile.get("options"):
        profile["options"] = [{k: v for k, v in card.items() if k not in {"matches", "advantages"}}
                              for card in profile["options"]]
    profile["conditions"] = Stored.dump_python(rows, mode="json")
    for field in ("special_conditions", "interests", "accommodation"):
        values = [row.description for row in rows if row.active and row.category == field]
        if values:
            profile[field] = values if field == "interests" else ", ".join(values)
        else:
            profile.pop(field, None)


def record(row, operation, message):
    row.history.append(Revision(operation=operation, message=message,
                                **row.model_dump(include=set(Wish.model_fields))))
    row.changed_by = message


def reconcile(profile, groups, message):
    rows = conditions(profile)
    available = {r.id: r for r in rows if not r.alias_of and (r.active or (
        message and r.changed_by == message and r.history and r.history[-1].operation == "remove"))}
    for group in TypeAdapter(list[Group]).validate_python(groups, strict=True):
        keep = available.pop(group.keep, None)
        if not keep:
            raise ValueError("Invalid canonical condition")
        if group.wording_from is not None and group.wording_from != keep.id:
            source = available.get(group.wording_from)
            if (not source or source.id not in group.aliases or not source.active
                    or not keep.active or source.kind != keep.kind):
                raise ValueError("Invalid refinement source")
        for ident in group.aliases:
            other = available.pop(ident, None)
            if not other or ident <= keep.id:
                raise ValueError("Invalid duplicate")
            if "forbidden" in {keep.kind, other.kind} and keep.kind != other.kind:
                raise ValueError("Ambiguous polarity")
            record(keep, "merge", message)
            if ident == group.wording_from:
                keep.description = other.description
                keep.public_description = other.public_description
            if other.kind == "required":
                keep.kind = "required"
            if other.priority:
                keep.priority = min(keep.priority or other.priority, other.priority)
            keep.active &= other.active
            record(other, "merge", message)
            other.active = False
            other.alias_of = keep.id
    save(profile, rows)


def update(profile, data, message_id):
    rows = conditions(profile)
    if message_id and any(message_id in (r.created_by, r.changed_by) for r in rows):
        return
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
    changes = bool(data.condition_edits or data.special_conditions or data.interests or data.accommodation)
    for row in rows:
        if row.active and (row.category in data.clear or (
                row.category == "accommodation" and data.accommodation and data.accommodation != row.description)):
            record(row, "remove", message_id)
            row.active = False
            changes = True
    if not changes:
        return
    existing = {row.id: row for row in rows if row.active}
    edits = [(edit, "special_conditions") for edit in data.condition_edits]
    if data.special_conditions:
        if edits:
            raise ValueError("Ambiguous condition format")
        values = data.special_conditions if isinstance(data.special_conditions, list) else [data.special_conditions]
        edits.extend((Add(op="add", description=text, kind="required"), "special_conditions") for text in values)
    for text in data.interests or []:
        edits.append((Add(op="add", description=text, kind="preferred"), "interests"))
    if data.accommodation:
        edits.append((Add(op="add", description=data.accommodation, kind="preferred"), "accommodation"))
    for edit, category in edits:
        if isinstance(edit, Add):
            match = next((r for r in rows if r.active and r.kind == edit.kind
                          and r.description.casefold() == edit.description.casefold()), None)
            if match:
                if match.created_by != message_id:
                    record(match, "repeat", message_id)
                continue
            rows.append(Condition(id=max((r.id for r in rows), default=0)+1,
                                  **edit.model_dump(exclude={"op"}), category=category,
                                  source="tourist", created_by=message_id))
            continue
        old = existing.pop(edit.target, None)
        if old is None:
            raise ValueError("Unknown condition")
        record(old, edit.op, message_id)
        if isinstance(edit, Remove):
            old.active = False
        elif isinstance(edit, Replace):
            if old.kind != "preferred" and old.kind != edit.kind and not edit.explicit_relaxation:
                raise ValueError("Unconfirmed change of obligation")
            old.kind = edit.kind
            old.description = edit.description
            old.public_description = edit.public_description
            old.priority = edit.priority or old.priority
    save(profile, rows)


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
