"""Changing one part of a trip must not implicitly replace the rest."""
import json
from datetime import date

import pytest
from psycopg.types.json import Jsonb

from services.api.viapol import case_context, store, telegram_intent
from tests.test_case_context import client as client  # noqa: PLC0414
from tests.test_case_context import incoming
from tests.test_case_context import tools as tools  # noqa: PLC0414

BASE = {"duration_days": 1, "people": 3, "adults": 2, "children": 1,
        "party_sizes": [3, 5], "chosen": {"key": "old"}, "special_conditions": "без лестниц"}


def edit(profile, **fields):
    answer = json.dumps({"intent": "plan", **fields})
    result = telegram_intent.apply(answer, profile, date(2026, 12, 21), {})
    assert result
    return result["profile"]


def test_partial_party_edit_does_not_erase_related_fields():
    assert edit(BASE, adults=2) == BASE
    assert edit(BASE, children=2)["people"] == 4
    assert edit(BASE, duration_days=None) == BASE


def test_add_replace_remove_individually():
    profile = edit(BASE, condition_edits=[{"op": "add", "description": "можно присесть",
                                           "kind": "required", "priority": 2}])
    assert [x["description"] for x in profile["conditions"] if x["active"]] == [
        "без лестниц", "можно присесть"]
    updated = edit(profile, budget={"amount": "100", "currency": "BYN", "basis": "person"})
    assert updated["conditions"] == profile["conditions"]
    changed = edit(updated, condition_edits=[{"op": "replace", "target": 2, "kind": "preferred", "explicit_relaxation": True,
                                               "description": "частые остановки"}])
    assert changed["special_conditions"] == "без лестниц, частые остановки"
    removed = edit(changed, clear=["duration_days"], condition_edits=[{"op": "remove", "target": 1}])
    assert removed["special_conditions"] == "частые остановки"
    assert "duration_days" not in removed
    assert removed["chosen"] == BASE["chosen"]
    assert not removed["conditions"][0]["active"]


@pytest.mark.parametrize("fields", [
    {"condition_edits": [{"op": "remove", "target": 99}]},
    {"clear": ["chosen"]}, {"clear": ["duration_days"], "duration_days": 2},
    {"clear": ["people", "people"]}, {"condition_edits": [{"op": "add", "kind": "required"}]},
])
def test_invalid_edit_is_atomic(fields):
    assert telegram_intent.apply(json.dumps({"intent": "plan", **fields}), dict(BASE), date.today(), {}) is None


def test_old_profile_edit_survives_mcp_replay(tools):
    item = incoming()
    with store.connect() as db:
        case = db.execute("UPDATE cases SET state=%s RETURNING *", (Jsonb(BASE),)).fetchone()
        state = edit(case_context.project(case["state"]).profile(), clear=["duration_days"],
                     condition_edits=[{"op": "add", "description": "можно присесть", "kind": "required"}])
        args = case_context.stage(db, case, item, {"profile": state, "intent": "plan", "reply": "Учёл"},
                                  True, None, None, False).model_dump()
    assert tools("update_case_context", args).status == "applied"
    assert tools("update_case_context", args).status == "already_applied"
    with store.connect() as db:
        saved = case_context.project(db.execute("SELECT state FROM cases").fetchone()["state"]).profile()
    assert "duration_days" not in saved
    assert saved["chosen"] == BASE["chosen"]
    assert len(saved["conditions"]) == 2
