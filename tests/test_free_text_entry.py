import json
from datetime import UTC, datetime

import pytest

from services.api.viapol import dialogue, privacy, questions
from tests.test_model_privacy import provider, turn


@pytest.mark.parametrize(("language", "request_text"), [
    ("en", "Compare these two departures"),
    ("ru", "Сравните эти два выезда"),
])
def test_two_links_are_discussion_not_a_party_change(monkeypatch, language, request_text):
    cards = [{"url": f"https://viapol.by/assembly/{i}.htm?t={i}", "title": f"Tour {i}",
              "date": "2032-02-07"} for i in [1, 2]]
    profile = {"people": 1, "adults": 1, "route": "Мир", "chosen": cards[0],
               "date_options": [{"start": "2032-02-07", "end": "2032-02-10"}], "options": cards}
    text = request_text + " " + " ".join(c["url"] for c in cards)
    state = turn(language)
    state.update(text=text, profile=profile, model_messages=[(text, datetime.now(UTC))], context_read=True)
    monkeypatch.setattr(privacy, "entity_spans", lambda *_: [])
    monkeypatch.setattr(questions, "published_details", lambda *_: {})
    monkeypatch.setattr(questions.company_facts, "read", lambda *_: [])
    with provider(monkeypatch, answer='{"intent":"compare"}') as calls:
        result = dialogue.build_graph(None).invoke(state)
    assert result["profile"] == profile
    assert all(c["title"] in result["reply"] for c in cards)
    proposals = [json.loads(b["messages"][-1]["content"]) for _, _, b in calls if b["model"] == "dialogue"]
    assert len(proposals) == 1 and len(proposals[0]["references"]) == 2
    assert "viapol.by" not in str(proposals)


@pytest.mark.parametrize("context", ["program_card", "program_context", "link", "pending"])
def test_program_discussion_respects_controller_denial(monkeypatch, context):
    state = turn()
    card = {"title": "Несвиж", "url": "https://viapol.by/assembly/1.htm"}
    text = "Что входит в поездку?"
    if context == "link":
        text += " " + card["url"]
    elif context == "pending":
        state["profile"]["program_question"] = {"text": "Цена?", "cards": [card]}
    else:
        state[context] = card
    state.update(text=text, context_read=True, model_messages=[(text, datetime.now(UTC))])
    monkeypatch.setattr(privacy, "entity_spans", lambda *_: [])
    monkeypatch.setattr(questions, "question", lambda *_: pytest.fail("bypassed controller"))
    with provider(monkeypatch, verdict="BLOCK") as calls:
        result = dialogue.build_graph(None).invoke(state)
    assert result["intent"] == "model_unavailable"
    assert calls and all(b["model"] == "privacy" for _, _, b in calls)
