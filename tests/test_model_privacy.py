"""Synthetic messages exercise the real OpenAI-compatible HTTP request builder."""
import json
import logging
from contextlib import contextmanager
from unittest.mock import patch

import httpx
import pytest
from langchain_openai import ChatOpenAI

from services.api.viapol import dialogue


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
def provider(monkeypatch, verdict="SAFE", primary_ok=True, fallback_ok=True):
    calls = []

    def receive(request):
        body = json.loads(request.content)
        model = body["model"]
        calls.append((str(request.url), request.headers["Authorization"], body))
        if model == "dialogue" and not primary_ok or model == "reserve" and not fallback_ok:
            return httpx.Response(500, json={"error": {"message": "SYNTHETIC_SECRET_IN_ERROR"}})
        answer = verdict if model == "privacy" else "Which dates work for you?"
        return httpx.Response(200, json={"id":"chatcmpl-0", "object":"chat.completion", "created":0,
            "model":model,"choices":[{"index":0,"finish_reason":"stop","message":{"role":"assistant","content":answer}}]})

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
