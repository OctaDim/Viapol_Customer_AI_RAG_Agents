"""Replay the audited tourist messages through the deployed RU and EN recognizers."""
import json
import re
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from services.api.viapol import dialogue, privacy
from tests.test_model_privacy import audit_results, provider, turn

DIALOGUES = json.loads(Path(__file__).with_name("selection_dialogues.json").read_text())
PRIVATE = {
    "ru": "Меня зовут Ирина Соколова, домашний адрес: ул. Речная 42, ",
    "en": "My name is Alice Smith, home address: 42 River Lane, ",
}
CONTACT = "alice@example.org, +375291234567, passport AB1234567, token: synthetic-private"
PRIVATE_WORDS = ("ирина", "соколов", "речная", "alice", "smith", "river", "42", "example.org",
                 "291234567", "1234567", "synthetic-private")


@pytest.fixture
def recognizers(monkeypatch):
    # The language packages ship with the API, not the root development environment.
    for packages in Path("services/api/.venv/lib").glob("python*/site-packages"):
        monkeypatch.syspath_prepend(str(packages.absolute()))
    return turn()["cfg"]["privacy"]


def test_actual_bilingual_recognizers_preserve_travel_context(recognizers):
    assert len(DIALOGUES) == 8
    assert sum(len(d["turns"]) for d in DIALOGUES) == 38
    failures = []
    for d in DIALOGUES:
        lang = d["language"]
        for index, text in enumerate(d["turns"]):
            for prefix in ("", PRIVATE[lang] + CONTACT + "; "):
                safe = privacy.prepare_fragment(prefix + text, lang, 9, recognizers, dialogue.ROUTES)
                # The API binds links to cards locally. Only compare the travel text.
                expected = re.split(" https://", text)[0]
                if expected not in safe:
                    failures.append((d["number"], index, bool(prefix), "meaning"))
                if any(word in safe.lower() for word in PRIVATE_WORDS) or "https://" in safe:
                    failures.append((d["number"], index, bool(prefix), "privacy"))
    assert not failures, failures


def test_sensitive_public_homonyms_stay_private(recognizers):
    for lang, text in [("en", "My name is Minsk, address: Trinity Suburb, 42"),
                       ("ru", "Меня зовут Мир, домашний адрес: Минск, ул. Речная 42")]:
        safe = privacy.prepare_fragment(text, lang, 9, recognizers, dialogue.ROUTES)
        assert not any(word in safe for word in ("Мир", "Минск", "Minsk", "Trinity", "Речная"))


def test_real_screening_at_http_boundary(monkeypatch, recognizers, caplog):
    t = turn()
    now = datetime(2026, 12, 21, tzinfo=UTC)
    t.update(case_id=9, profile={}, message_id=2, model_messages=[(DIALOGUES[0]["turns"][0], now)],
             conversation=[SimpleNamespace(author="tourist", id=1, body=PRIVATE["ru"] + CONTACT)])
    with provider(monkeypatch, primary_ok=False, answer='{"intent":"plan"}') as calls:
        assert dialogue.interpret_telegram(t)["intent"] == "plan"
    assert [b["model"] for _, _, b in calls[-2:]] == ["dialogue", "reserve"]
    payloads = [b["messages"][-1]["content"] for _, _, b in calls]
    assert payloads[-1] == payloads[-2]
    assert "Хотим в Дудутки" in payloads[-1]
    assert not any(word in p.lower() for p in payloads for word in PRIVATE_WORDS)
    assert "Дудутки" not in caplog.text


@pytest.mark.parametrize(("fields", "code"), [
    ('"adults":2,"children":1,"people":1', "business_rejected"),
    ('"tasks":[{"id":"a","tool":"unknown","arguments":{}}]', "tool_rejected"),
    ('"unknown":0', "extra_field"),
])
def test_rejection_reason_at_model_boundary(monkeypatch, caplog, fields, code):
    monkeypatch.setattr(privacy, "entity_spans", lambda *_: [])
    t = turn()
    t.update(profile={}, model_messages=[(t["text"], datetime.now(UTC))])
    with provider(monkeypatch, answer='{"intent":"plan",' + fields + '}'):
        assert dialogue.interpret_telegram(t)["intent"] == "model_unavailable"
    assert audit_results(caplog) == [
        "received", "approved", "received", code, "fallback", "received", code, "both_failed",
    ]
