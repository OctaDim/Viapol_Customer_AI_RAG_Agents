"""Synthetic messages exercise the real OpenAI-compatible HTTP request builder."""
import json
import logging
from contextlib import contextmanager
from datetime import datetime, timezone
from unittest.mock import patch

import httpx
import pytest
from langchain_openai import ChatOpenAI

from psycopg.types.json import Jsonb

from services.api.viapol import dialogue, privacy, store
from tests.test_telegram_isolation import client, update


def turn(lang="ru"):
    return {
        "case_id": 1042, "text": "Нас четверо, хотим в Несвиж в субботу.", "lang": lang,
        "profile": {"route": "Несвиж", "phone": "+375291111112"},
        "cfg": {
            "privacy": {"ru_model": "ru_core_news_sm", "en_model": "en_core_web_sm"},
            "models": {
                "primary": {"url": "http://primary.invalid/v1", "name": "dialogue"},
                "controller": {"url": "http://obsolete.invalid", "name": "privacy"},
                "fallback": {"url": "http://fallback.invalid/v1", "name": "reserve"},
            },
            "timeouts": {"llm_primary_seconds": 2, "llm_privacy_controller_seconds": 2, "llm_fallback_seconds": 2},
        },
    }


@contextmanager
def provider(monkeypatch, verdict="SAFE", primary_ok=True, fallback_ok=True,
             answer="Which dates work for you?", primary_timeout=False):
    calls = []

    def receive(request):
        body = json.loads(request.content)
        model = body["model"]
        calls.append((str(request.url), request.headers["Authorization"], body))
        if model == "dialogue" and primary_timeout:
            raise httpx.ReadTimeout("Synthetic timeout", request=request)
        if model == "dialogue" and not primary_ok or model == "reserve" and not fallback_ok:
            return httpx.Response(500, json={"error": {"message": "SYNTHETIC_SECRET_IN_ERROR"}})
        if body.get("stream"):
            approved = body["messages"][-1]["content"]
            chunk = {"id": "chatcmpl-0", "object": "chat.completion.chunk", "created": 0, "model": model,
                     "choices": [{"index": 0, "delta": {"role": "assistant", "content": approved}}]}
            return httpx.Response(200, headers={"Content-Type": "text/event-stream"},
                                  content=f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n".encode())
        response = verdict if model == "privacy" else answer
        return httpx.Response(200, json={"id":"chatcmpl-0", "object":"chat.completion", "created":0,
            "model":model,"choices":[{"index":0,"finish_reason":"stop","message":{"role":"assistant","content":response}}]})

    for role in ("primary", "fallback", "controller"):
        monkeypatch.setenv("VIAPOL_LLM_" + role.upper() + "_KEY", "synthetic-" + role)
    with httpx.Client(transport=httpx.MockTransport(receive)) as client:
        def build(**kwargs):
            return ChatOpenAI(http_client=client, **kwargs)
        with patch.object(dialogue, "ChatOpenAI", side_effect=build):
            yield calls


def test_controller_uses_primary_connection_and_approved_text(monkeypatch):
    t = turn()
    with provider(monkeypatch) as calls:
        from services.api.viapol import privacy
        monkeypatch.setattr(privacy, "entity_spans", lambda *args: [])
        assert dialogue.consult_model(t, ["dates or flexible dates"])
    assert calls[0][:2] == ("http://primary.invalid/v1/chat/completions", "Bearer synthetic-primary")
    assert calls[0][2]["model"] == "privacy"
    assert calls[0][2]["messages"][1]["content"] == t["text"]
    assert "Несвиж" in calls[-1][2]["messages"][-1]["content"]
    assert t["profile"]["phone"] not in str(calls)


@pytest.mark.parametrize(("text", "approved", "presidio_phone"), [
    ("Несвиж, нас 4 2026-12-19", "Несвиж, нас 4 2026-12-19", None),
    ("Несвиж, нас 12\t2028-02-29", "Несвиж, нас 12\t2028-02-29", "12\t2028-02-29"),
    ("Несвиж, нас 4 2026-12-19 +375 (29) 123-45-67",
     "Несвиж, нас 4 2026-12-19 <телефон>", "+375 (29) 123-45-67"),
    ("Несвиж, нас 4 2026-12-19, 8 (029) 123-45-67",
     "Несвиж, нас 4 2026-12-19, <телефон>", "(029) 123-45-67"),
    ("Несвиж, нас 4 2026-12-19 8 (029) 123-45-67",
     "Несвиж, нас 4 2026-12-19 <телефон>", "4 2026-12-19 8"),
    ("Несвиж, нас 4 2026-12-19 029 123 45 67",
     "Несвиж, нас 4 2026-12-19 <телефон>", None),
    ("Несвиж, нас 4 2026-02-29", "Несвиж, нас <телефон>", None),
    ("Несвиж, нас 4 2026-12-192", "Несвиж, нас <телефон>", None),
    ("Несвиж, нас 4 2026-12-19-2", "Несвиж, нас <телефон>", None),
    ("Несвиж, нас 4 2026-12-19 1234", "Несвиж, нас <телефон>", None),
    ("Несвиж, телефон +375 2026-12-19", "Несвиж, телефон <телефон>", None),
])
def test_group_size_and_iso_date_keep_privacy_screening(monkeypatch, text, approved, presidio_phone):
    def spans(fragment, *_):
        if presidio_phone and presidio_phone in fragment:
            start = fragment.index(presidio_phone)
            yield start, start + len(presidio_phone), "PHONE_NUMBER"

    monkeypatch.setattr(privacy, "entity_spans", spans)
    t = turn()
    t["text"] = text
    with provider(monkeypatch) as calls:
        assert dialogue.consult_model(t, ["dates or flexible dates"])

    assert calls[0][2]["messages"][-1]["content"] == approved
    assert json.loads(calls[-1][2]["messages"][-1]["content"])["fragments"][0] == approved


@pytest.mark.parametrize("language,name,trip", [
    ("en","Alice Example","We want to go to Nesvizh on Saturday"),
    ("ru","Анна Иванова","Нас четверо, хотим в Несвиж в субботу"),
])
def test_checked_fragments_only_at_both_providers(monkeypatch, language, name, trip, caplog):
    from services.api.viapol import privacy
    t=turn(language)
    t["text"]=f"{name}, {trip}. Passport MP1234567, +375291234567, mail@example.org, api_key=synthetic-token123"
    def spans(text, *args):
        if name not in text:
            return []
        i=text.index(name)
        return [(i,i+len(name),"PERSON")]
    monkeypatch.setattr(privacy,"entity_spans",spans)
    with provider(monkeypatch,primary_ok=False) as calls, caplog.at_level(logging.INFO):
        assert dialogue.consult_model(t, ["dates or flexible dates"])
    assert [c[2]["model"] for c in calls][-2:]==["dialogue","reserve"]
    for c in calls:
        content=c[2]["messages"][-1]["content"]
        assert all(secret not in content for secret in (name,"MP1234567","291234567","mail@example","synthetic-token123",t["profile"]["phone"]))
    initial=calls[0][2]["messages"][-1]["content"]
    assert "<ID: 1042>" in initial and "<телефон>" in initial and "<паспорт>" in initial
    assert trip in initial
    assert calls[-2][2]["messages"]==calls[-1][2]["messages"]
    assert "SYNTHETIC_SECRET_IN_ERROR" not in caplog.text
    assert name not in caplog.text
    assert calls[-1][1]=="Bearer synthetic-fallback"


@pytest.mark.parametrize("verdict", ["BLOCK", "SAFE?", "", "SAFE\nBLOCK"])
def test_control_rejection_never_falls_back(monkeypatch, verdict):
    from services.api.viapol import privacy
    monkeypatch.setattr(privacy,"entity_spans",lambda *args:[])
    with provider(monkeypatch,verdict=verdict) as calls:
        assert dialogue.consult_model(turn(),["group size"]) is None
    assert [c[2]["model"] for c in calls]==["privacy"]


def test_failed_local_processing_blocks_all_external_calls(monkeypatch):
    from services.api.viapol import privacy
    def failed(*args):
        raise RuntimeError("SYNTHETIC_SECRET_IN_ERROR")
    monkeypatch.setattr(privacy,"entity_spans",failed)
    with provider(monkeypatch) as calls:
        t=turn()
        result=dialogue.clarify(t)
        assert "сотруднику" in result["reply"]
        assert result["profile"]["phone"]==t["profile"]["phone"]
    assert not calls


def test_graph_disables_tracing_around_original_state(monkeypatch):
    from langsmith import tracing_context, get_tracing_context
    from langgraph.graph import StateGraph

    states=[]
    class Recorder:
        def invoke(self, turn, *args, **kwargs):
            states.append(get_tracing_context()["enabled"])
            return turn

    monkeypatch.setattr(StateGraph, "compile", lambda self: Recorder())
    with tracing_context(enabled=True):
        dialogue.build_graph(None).invoke(turn())
    assert states == [False]


def test_provider_debug_output_excludes_message_and_error(monkeypatch, caplog):
    from services.api.viapol import privacy
    monkeypatch.setattr(privacy, "entity_spans", lambda *args: [])
    t=turn()
    with provider(monkeypatch,primary_ok=False) as calls, caplog.at_level(logging.DEBUG):
        assert dialogue.consult_model(t,["group size"])
    assert t["text"] not in caplog.text
    assert "SYNTHETIC_SECRET_IN_ERROR" not in caplog.text
    assert [c[2]["model"] for c in calls][-1] == "reserve"


def test_multiword_labeled_secret_is_removed_before_controller(monkeypatch):
    from services.api.viapol import privacy

    t = turn("en")
    t["text"] = "My password is cloudy synthetic phrase.\nWe want to go to Nesvizh."
    monkeypatch.setattr(privacy, "entity_spans", lambda *args: [])
    with provider(monkeypatch) as calls:
        assert dialogue.consult_model(t, ["dates or flexible dates"])
    assert "cloudy synthetic phrase" not in str(calls)
    assert "We want to go to Nesvizh." in str(calls)


def configure_telegram_models():
    with store.connect() as db:
        cfg = store.config(db)
        cfg["models"] = turn()["cfg"]["models"]
        db.execute("UPDATE settings SET value=%s", (Jsonb(cfg),))


@pytest.mark.parametrize(("order", "primary_ok"), [((0, 1, 2), True), ((2, 0, 1), False)])
def test_telegram_free_form_checks_model_alternatives_against_catalog(client, monkeypatch, order, primary_ok):
    configure_telegram_models()
    monkeypatch.setattr(privacy, "entity_spans", lambda *args: [])
    local_parses = []
    understand = dialogue.understand

    def record_local_parse(t):
        local_parses.append(t["text"])
        return understand(t)

    monkeypatch.setattr(dialogue, "understand", record_local_parse)
    year = datetime.now(dialogue.MINSK).year + 1
    readings = [
        ("20 января", {"start": f"{year}-01-20", "end": f"{year}-01-20"}),
        ("5–7 января", {"start": f"{year}-01-05", "end": f"{year}-01-07"}),
        ("12 января", {"start": f"{year}-01-12", "end": f"{year}-01-12"}),
    ]
    dates = [f"{year}-01-{day:02}" for day in (6, 9, 12, 18, 20)]
    rows = [dict(key=str(i), date=day, price="180 BYN", seats="2", route="Несвиж",
                 title="Несвиж", photo="", url="https://viapol.by/test", cached=False, checked=day)
            for i, day in enumerate(dates)]
    monkeypatch.setattr(dialogue.catalog, "refresh", lambda *args: rows)
    ordered_mentions = ", ".join(readings[i][0] for i in order)
    text = f"Хочу в Несвиж на двоих, можно {ordered_mentions}. Телефон +375291234567."
    response = {"intent": "plan", "route": "Несвиж", "people": 2,
                "callback_contact": True,
                "date_options": [readings[i][1] for i in order],
                "reply": "Цена 999 BYN, места гарантированы."}
    with provider(monkeypatch, primary_timeout=not primary_ok, answer=json.dumps(response)) as calls:
        result = client.post("/internal/telegram/public/updates", json=update(11, 55, text))
    assert result.json() == {"stored": True}

    with store.connect() as db:
        profile = db.execute("SELECT state FROM cases").fetchone()["state"]
        public = db.execute("SELECT body FROM messages WHERE author='ai' ORDER BY id").fetchall()
    internal = [call for call in calls if not call[2].get("stream")]
    assert [call[2]["model"] for call in internal] == (
        ["privacy", "dialogue"] if primary_ok else ["privacy", "dialogue", "reserve"])
    checked = internal[0][2]["messages"][-1]["content"]
    approved = json.loads(internal[-1][2]["messages"][-1]["content"])["fragments"][0]
    streams = [call[2]["messages"][-1]["content"] for call in calls if call[2].get("stream")]
    assert streams and all(text == "Вот подходящие выезды. Какой хотите обсудить?" for text in streams)
    assert approved == checked
    assert ordered_mentions in approved and "<телефон>" in approved
    assert "291234567" not in str(calls)
    assert not local_parses
    assert (profile["route"], profile["people"]) == ("Несвиж", 2)
    assert profile["phone"] == "+375291234567"
    assert sorted(profile["date_options"], key=lambda option: option["start"]) == [
        readings[i][1] for i in (1, 2, 0)]
    assert [card["date"] for card in profile["options"]] == [dates[i] for i in (0, 2, 4)]
    assert all(card["price"] == "180 BYN" for card in profile["options"])
    assert len(public) == 4
    assert all("999" not in message["body"] for message in public)


def test_telegram_provider_failure_opens_manual_form_without_parsing_message(client, monkeypatch):
    configure_telegram_models()
    monkeypatch.setattr(privacy, "entity_spans", lambda *args: [])
    day = f"{datetime.now(dialogue.MINSK).year + 1}-01-12"
    text = f"Нас 2 человека, в Несвиж {day}"
    monkeypatch.setattr(dialogue.catalog, "refresh", lambda *args: [])
    with provider(monkeypatch, primary_ok=False, fallback_ok=False) as calls:
        assert client.post("/internal/telegram/public/updates", json=update(11, 55, text)).status_code == 200
        callback = {"update_id": 12, "callback_query": {
            "id": "group-size", "data": "3", "from": {"id": 55},
            "message": {"chat": {"type": "private", "id": 55}},
        }}
        assert client.post("/internal/telegram/public/updates", json=callback).status_code == 200
    assert [call[2]["model"] for call in calls] == ["privacy", "dialogue", "reserve"]
    with store.connect() as db:
        profile = db.execute("SELECT state FROM cases").fetchone()["state"]
        answers = db.execute("SELECT body FROM messages WHERE author='ai' ORDER BY id").fetchall()
    assert profile["manual"] and profile["people"] == 3
    assert "route" not in profile and "start" not in profile
    assert any(action["action"] == "/ai" for action in profile["actions"])
    assert len(answers) == 2
    assert "Сколько человек" in answers[0]["body"]
    assert "Какие даты" in answers[1]["body"]
    response = json.dumps({"intent": "plan", "date_options": [{"start": day, "end": day}]})
    with provider(monkeypatch, answer=response) as resumed:
        callback["update_id"] = 13
        callback["callback_query"].update(id="return-to-ai", data="/ai")
        assert client.post("/internal/telegram/public/updates", json=callback).status_code == 200
        assert client.post("/internal/telegram/public/updates", json=update(14, 55, "Подходит эта дата")).status_code == 200
    assert [call[2]["model"] for call in resumed if not call[2].get("stream")] == ["privacy", "privacy", "dialogue"]
    streamed, = [call[2]["messages"][-1]["content"] for call in resumed if call[2].get("stream")]
    assert "не удалось проверить расписание" in streamed
    with store.connect() as db:
        profile = db.execute("SELECT state FROM cases").fetchone()["state"]
    assert not profile["manual"] and profile["people"] == 3 and profile["start"] == day


@pytest.mark.parametrize("correction", [
    {"people": True},
    {"date_options": [{"start": "2030-01-20", "end": "2030-01-12"}]},
])
def test_invalid_telegram_model_output_preserves_saved_preferences(monkeypatch, correction):
    t = turn()
    timestamp = datetime(2029, 12, 7, tzinfo=timezone.utc)
    t["model_messages"] = [(t["text"], timestamp)]
    t["telegram"] = True
    t["profile"] = {"people": 3, "route": "Сула", "start": "2030-01-05", "end": "2030-01-05"}
    t["cfg"]["conversation"] = {"manual_group_sizes": [1, 2, 3, 4], "allow_mode_switch": True}
    monkeypatch.setattr(privacy, "entity_spans", lambda *args: [])
    answer = json.dumps({"intent": "plan", "route": "Несвиж", **correction})
    with provider(monkeypatch, answer=answer) as calls:
        result = dialogue.build_graph(None).invoke(t)
    assert [call[2]["model"] for call in calls] == ["privacy", "privacy", "dialogue", "reserve"]
    assert result["intent"] == "model_unavailable"
    assert result["profile"].items() >= t["profile"].items()
    assert result["profile"]["manual"]
    assert result["actions"]


def test_partial_telegram_interpretation_asks_in_ai_mode_without_manual_buttons(monkeypatch):
    t = turn()
    t["model_messages"] = [(t["text"], datetime(2029, 12, 7, tzinfo=timezone.utc))]
    t["telegram"] = True
    t["profile"] = {}
    monkeypatch.setattr(privacy, "entity_spans", lambda *args: [])
    response = {"intent": "plan", "route": "Несвиж", "people": 4}
    with provider(monkeypatch, answer=json.dumps(response)) as calls:
        result = dialogue.build_graph(None).invoke(t)
    assert [call[2]["model"] for call in calls] == ["privacy", "dialogue"]
    assert "Какие даты" in result["reply"]
    assert not result["profile"].get("manual")
    assert not result.get("actions")
