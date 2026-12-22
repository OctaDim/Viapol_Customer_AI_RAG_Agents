"""Model limits are editable through the same API as other runtime settings."""
import tomllib

import tomli_w
from fastapi.testclient import TestClient
from psycopg.types.json import Jsonb

from services.api.viapol import store
from services.api.viapol.app import app
from tests.test_admin_lifecycle import CHIEF
from tests.test_admin_lifecycle import panel as panel  # noqa: PLC0414 - pytest fixture


def test_openai_profile_is_importable_without_credentials(panel):
    cfg = panel.get("/admin/config", auth=CHIEF).raise_for_status().json()
    path = store.ROOT / "config/examples/openai.toml"
    assert path.is_file()
    profile = tomllib.loads(path.read_text())
    assert set(profile) == {"models", "generation"}
    assert profile["models"] == {
        "primary": {"name": "gpt-6.3-astra", "url": "https://api.openai.com/v1"},
        "fallback": {"name": "gpt-6.2-sol", "url": "https://api.openai.com/v1"},
        "controller": {"name": "gpt-6-luna"},
    }
    assert set(profile["generation"]) == set(cfg["values"]["generation"])
    body = {"revision": cfg["revision"], "text": path.read_text(), "replace": False}
    preview = panel.post("/admin/preview", auth=CHIEF, json=body).raise_for_status().json()
    assert preview["can_apply"]
    panel.post("/admin/apply", auth=CHIEF, json=body | {
        "password": CHIEF[1], "preview": preview["preview"],
    }).raise_for_status()
    with TestClient(app) as restarted:
        saved = tomllib.loads(restarted.get("/admin/export", auth=CHIEF).raise_for_status().text)
    assert saved == cfg["values"] | profile


def test_deadline_defaults_and_upgrade_preserve_existing_limits(panel):
    defaults = store.local_defaults(include_local=False)
    assert defaults["timeouts"].items() >= {
        "llm_primary_seconds": 60, "llm_fallback_seconds": 60, "llm_privacy_controller_seconds": 60,
        "dialogue_turn_seconds": 360, "dialogue_data_seconds": 60, "dialogue_save_seconds": 60,
        "dialogue_progress_seconds": 15, "dialogue_detail_seconds": 30, "dialogue_wait_seconds": 60,
        "dialogue_finish_seconds": 240,
    }.items()
    with store.connect() as db:
        old = store.config(db)
        old.pop("generation")
        for field in ("dialogue_turn_seconds", "dialogue_data_seconds"):
            old["timeouts"].pop(field)
        old["timeouts"]["llm_primary_seconds"] = 29
        db.execute("UPDATE settings SET value=%s", (Jsonb(old),))
    with TestClient(app) as restarted:
        current = restarted.get("/admin/config", auth=CHIEF).raise_for_status().json()["values"]
        assert current["timeouts"]["llm_primary_seconds"] == 29
        assert current["timeouts"]["dialogue_turn_seconds"] == 360
        assert current["generation"] == defaults["generation"]


def test_model_limits_reject_bad_values_and_round_trip(panel):
    config = panel.get("/admin/config", auth=CHIEF).raise_for_status().json()
    for section, key, value in (
        ("timeouts", "viapol_website_seconds", 0),
        ("timeouts", "llm_primary_seconds", 0), ("timeouts", "llm_fallback_seconds", -1),
        ("timeouts", "llm_privacy_controller_seconds", True), ("timeouts", "dialogue_data_seconds", 121),
        ("timeouts", "dialogue_save_seconds", 61), ("timeouts", "dialogue_turn_seconds", 361),
        ("timeouts", "dialogue_finish_seconds", 241), ("timeouts", "llm_primary_seconds", 61),
        ("timeouts", "llm_fallback_seconds", 61), ("timeouts", "llm_privacy_controller_seconds", 61),
        ("timeouts", "dialogue_progress_seconds", 30), ("timeouts", "dialogue_wait_seconds", 29),
        ("itinerary", "dialogue_repairs", 4), ("itinerary", "dialogue_repeats", 2),
        ("itinerary", "dialogue_model_calls", 17), ("itinerary", "dialogue_mcp_calls", 13),
        ("timeouts", "dialogue_turn_seconds", 0), ("generation", "intent_max_tokens", "1"),
        ("generation", "controller_max_tokens", 0), ("generation", "semantic_max_tokens", 0),
        ("generation", "semantic_effort", "unknown"), ("generation", "reply_max_tokens", False),
        ("generation", "openai_primary_effort", "none"), ("generation", "openai_fallback_effort", "wrong"),
        ("generation", "openai_controller_effort", 1),
    ):
        request = {"revision": config["revision"], "patch": {section: {key: value}}}
        preview = panel.post("/admin/preview", auth=CHIEF, json=request).raise_for_status().json()
        assert not preview["can_apply"]
        assert any(c["key"] == f"{section}.{key}" and c["action"] == "conflict" for c in preview["changes"])
    patch = {
        "timeouts": {"llm_primary_seconds": 11, "llm_fallback_seconds": 13, "llm_privacy_controller_seconds": 8,
                     "dialogue_turn_seconds": 70, "dialogue_data_seconds": 35},
        "generation": {"semantic_effort": "model", "intent_max_tokens": 902, "semantic_max_tokens": 315,
                       "controller_max_tokens": 20, "reply_max_tokens": 1024,
                       "openai_primary_effort": "low", "openai_fallback_effort": "high",
                       "openai_controller_effort": "xhigh"},
    }
    change = {"revision": config["revision"], "text": tomli_w.dumps(patch), "replace": False}
    preview = panel.post("/admin/preview", auth=CHIEF, json=change).raise_for_status().json()
    assert preview["can_apply"]
    panel.post("/admin/apply", auth=CHIEF, json=change | {
        "preview": preview["preview"], "password": CHIEF[1],
    }).raise_for_status()
    with TestClient(app) as restarted:
        exported = tomllib.loads(restarted.get("/admin/export", auth=CHIEF).raise_for_status().text)
        for section, values in patch.items():
            assert exported[section].items() >= values.items()


def test_restart_preserves_short_preexisting_deadline_and_case(panel):
    from services.api.viapol import turn_limits

    with store.connect() as db:
        case_id = store.channel_case(db, "telegram", "315", "en")["id"]
        old = store.config(db)
        old["timeouts"].update(dialogue_turn_seconds=3, dialogue_data_seconds=2)
        old["timeouts"].pop("dialogue_save_seconds")
        old["itinerary"].pop("dialogue_repairs")
        old["itinerary"]["dialogue_model_calls"] = 2
        db.execute("UPDATE settings SET value=%s", (Jsonb(old),))
    with TestClient(app) as restarted:
        saved = tomllib.loads(restarted.get("/admin/export", auth=CHIEF).raise_for_status().text)
        assert saved["timeouts"]["dialogue_turn_seconds"] == 3
        assert saved["itinerary"]["dialogue_model_calls"] == 2
        assert saved["itinerary"]["dialogue_repairs"] == 3
        budget = turn_limits.Budget(saved)
        assert 0 < budget.work_seconds() < budget.remaining_seconds() <= 3
        with store.connect() as db:
            assert db.execute("SELECT FROM cases WHERE id=%s", (case_id,)).fetchone() is not None
