"""Synthetic messages exercise the real OpenAI-compatible HTTP request builder."""
import asyncio
import json
import logging
from contextlib import contextmanager
from datetime import UTC, datetime
from functools import partial
from types import SimpleNamespace

import httpx
import pytest
from psycopg.types.json import Jsonb

from services.api.viapol import (
    catalog_workflow,
    dialogue,
    model_transport,
    privacy,
    store,
    turn_limits,
)
from tests.test_telegram_isolation import client as client  # noqa: PLC0414 - pytest fixture
from tests.test_telegram_isolation import update


def turn(lang="ru"):
    return {
        "case_id": 1042, "text": "Нас четверо, хотим в Несвиж в субботу.", "lang": lang,
        "profile": {"route": "Несвиж", "phone": "+375291111112"},
        "cfg": {
            "generation": {"controller_max_tokens": 16, "intent_max_tokens": 720,
                           "semantic_max_tokens": 230, "semantic_effort": "medium", "reply_max_tokens": 512},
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
             answer="Which dates work for you?", primary_timeout=False, primary_status=500):
    calls = []

    def receive(request):
        body = json.loads(request.content)
        model = body["model"]
        calls.append((str(request.url), request.headers["Authorization"], body))
        if model in {"dialogue", "gpt-6.3-astra"} and primary_timeout:
            raise httpx.ReadTimeout("Synthetic timeout", request=request)
        if model == "dialogue" and not primary_ok or model == "reserve" and not fallback_ok:
            return httpx.Response(primary_status, json={"error": {"message": "SYNTHETIC_SECRET_IN_ERROR"}})
        if body.get("stream"):
            approved = body["messages"][-1]["content"]
            chunk = {"id": "chatcmpl-0", "object": "chat.completion.chunk", "created": 0, "model": model,
                     "choices": [{"index": 0, "delta": {"role": "assistant", "content": approved}}]}
            return httpx.Response(200, headers={"Content-Type": "text/event-stream"},
                                  content=f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n".encode())
        selected = verdict if model in {"privacy", "gpt-6-luna"} else answer
        response = selected(body) if callable(selected) else selected
        return httpx.Response(200, json={"id":"chatcmpl-0", "object":"chat.completion", "created":0,
            "model":model,"choices":[{"index":0,"finish_reason":"stop","message":{"role":"assistant","content":response}}]})

    for role in ("primary", "fallback", "controller"):
        monkeypatch.setenv("VIAPOL_LLM_" + role.upper() + "_KEY", "synthetic-" + role)
    with monkeypatch.context() as local:
        local.setattr(model_transport, "AsyncClient", partial(httpx.AsyncClient, transport=httpx.MockTransport(receive)))
        yield calls


def openai_turn():
    t = turn()
    t["cfg"]["models"] = {
        "primary": {"url": "https://api.openai.com/v1", "name": "gpt-6.3-astra"},
        "fallback": {"url": "https://api.openai.com/v1/", "name": "gpt-6.2-sol"},
        "controller": {"name": "gpt-6-luna"},
    }
    t["cfg"]["generation"].update(semantic_effort="model", openai_primary_effort="medium",
                                   openai_fallback_effort="medium", openai_controller_effort="high")
    t.update(profile={}, model_messages=[(t["text"], datetime.now(UTC))])
    return t


@pytest.mark.parametrize("fail_primary", [False, True])
def test_openai_intent_and_failover_use_chat_completion_parameters(monkeypatch, caplog, fail_primary):
    t = openai_turn()
    monkeypatch.setattr(privacy, "entity_spans", lambda *args: [])
    with provider(monkeypatch, primary_timeout=fail_primary, answer='{"intent":"plan","people":4}') as calls:
        result = dialogue.interpret_telegram(t)
    assert result["intent"] == "plan" and result["profile"]["people"] == 4
    expected = [("gpt-6-luna", "high", 16), ("gpt-6.3-astra", "medium", 720)]
    if fail_primary:
        expected.append(("gpt-6.2-sol", "medium", 720))
    assert len(calls) == len(expected)
    for (url, auth, body), (model, effort, limit) in zip(calls, expected, strict=True):
        assert url == "https://api.openai.com/v1/chat/completions"
        assert auth == ("Bearer synthetic-fallback" if model == "gpt-6.2-sol" else "Bearer synthetic-primary")
        assert body["model"] == model and body["reasoning_effort"] == effort
        assert body["max_completion_tokens"] == limit
        assert not {"reasoning", "max_tokens"} & body.keys()
        assert model in caplog.text
    assert "synthetic-" not in caplog.text and t["text"] not in caplog.text
    assert audit_results(caplog) == (["received", "approved", "timeout", "fallback", "received", "success"]
                                     if fail_primary else ["received", "approved", "received", "success"])


def test_openai_effort_can_be_changed_per_role(monkeypatch):
    t = openai_turn()
    t["cfg"]["generation"].update(openai_controller_effort="xhigh", openai_fallback_effort="high")
    monkeypatch.setattr(privacy, "entity_spans", lambda *args: [])
    with provider(monkeypatch, primary_timeout=True) as calls:
        assert dialogue.consult_model(t, ["group size"])
    assert [request["reasoning_effort"] for _, _, request in calls] == ["xhigh", "medium", "high"]


def test_openai_controller_denial_stops_both_models(monkeypatch):
    monkeypatch.setattr(privacy, "entity_spans", lambda *args: [])
    with provider(monkeypatch, verdict="BLOCK") as calls:
        assert dialogue.interpret_telegram(openai_turn())["intent"] == "model_unavailable"
    assert [body["model"] for _, _, body in calls] == ["gpt-6-luna"]


@pytest.mark.parametrize(("role", "setting", "expected"), [
    ("primary", "model", "medium"), ("fallback", "model", "medium"), ("primary", "low", "low"),
])
def test_openai_semantic_profile_and_override(monkeypatch, role, setting, expected):
    cfg = openai_turn()["cfg"]
    cfg["generation"]["semantic_effort"] = setting
    with provider(monkeypatch, answer='{"missing":null}') as calls:
        assert dialogue._call_model(cfg, role, catalog_workflow.TICKET_INSTRUCTION, "Published visit")
    assert calls[0][2]["reasoning_effort"] == expected
    assert calls[0][2]["max_completion_tokens"] == 230


def test_controller_uses_primary_connection_and_approved_text(monkeypatch):
    t = turn()
    with provider(monkeypatch) as calls:
        from services.api.viapol import privacy
        monkeypatch.setattr(privacy, "entity_spans", lambda *args: [])
        assert dialogue.consult_model(t, ["dates or flexible dates"])
    assert calls[0][:2] == ("http://primary.invalid/v1/chat/completions", "Bearer synthetic-primary")
    assert calls[0][2]["model"] == "privacy"
    assert calls[0][2]["reasoning"] == {"effort": "none"}
    assert calls[0][2]["max_tokens"] == 16
    assert calls[-1][2]["max_tokens"] == 512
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
def test_control_rejection_never_falls_back(monkeypatch, verdict, caplog):
    from services.api.viapol import privacy
    monkeypatch.setattr(privacy,"entity_spans",lambda *args:[])
    with provider(monkeypatch,verdict=verdict) as calls:
        assert dialogue.consult_model(turn(),["group size"]) is None
    assert [c[2]["model"] for c in calls]==["privacy"]
    assert calls[0][2]["reasoning"] == {"effort": "none"}
    assert audit_results(caplog) == ["received", "controller_refused"]


def audit_results(caplog):
    events = [json.loads(record.message) for record in caplog.records if record.name == "viapol.models"]
    for event in events:
        assert set(event) == {"time", "stage", "model", "duration_seconds", "result"}
        assert event["duration_seconds"] >= 0
    return [event["result"] for event in events]


@pytest.mark.parametrize("model", ["synthetic-primary", "1234:synthetic-not-a-model", "unsafe\napi_key=synthetic-credential"])
def test_tainted_model_name_does_not_reach_log(monkeypatch, caplog, model):
    monkeypatch.setattr(privacy, "entity_spans", lambda *args: [])
    t = turn()
    t["cfg"]["models"]["primary"]["name"] = model
    with provider(monkeypatch):
        assert dialogue.consult_model(t, ["group size"])
    assert audit_results(caplog)[-1] == "success"
    assert "synthetic" not in caplog.text


@pytest.mark.parametrize(("failure", "options"), [
    ("timeout", {"primary_timeout": True}),
    ("provider_unavailable", {"primary_ok": False}),
    ("rate_limit", {"primary_ok": False, "primary_status": 429}),
    ("invalid_json", {"answer": "SYNTHETIC_SECRET_IN_ERROR"}),
    ("wrong_type", {"answer": '{"intent":"plan","people":true}'}),
])
def test_intent_audit_after_validation_and_switch(monkeypatch, caplog, failure, options):
    monkeypatch.setattr(privacy, "entity_spans", lambda *args: [])
    t = turn()
    t.update(profile={}, model_messages=[(t["text"], datetime.now(UTC))])
    with provider(monkeypatch, fallback_ok=False, **options) as calls:
        assert dialogue.interpret_telegram(t)["intent"] == "model_unavailable"
    primary = ["received", failure] if "answer" in options else [failure]
    fallback = "rate_limit" if failure == "rate_limit" else "provider_unavailable"
    tail = ["repair", *primary, "repeat_limit"] if "answer" in options else ["fallback", fallback, "both_failed"]
    assert audit_results(caplog) == ["received", "approved", *primary, *tail]
    assert "SYNTHETIC_SECRET_IN_ERROR" not in caplog.text
    assert all(value not in caplog.text for value in (t["text"], "synthetic-primary", "synthetic-fallback"))
    for _, _, body in calls[1:]:
        assert body["reasoning"] == {"effort": "none"}
        assert body["max_tokens"] == 720


def test_semantic_check_has_separate_generation_settings(monkeypatch, caplog):
    monkeypatch.setattr(privacy, "entity_spans", lambda *args: [])
    program = SimpleNamespace(data=SimpleNamespace(included=["Входной билет включён"], description=[]))
    with provider(monkeypatch, answer='{"missing":null}') as calls:
        assert catalog_workflow.semantic_ticket_check(
            turn(), program, dialogue.approved_fragments, dialogue._call_model,
        ) == "included"
    assert calls[-1][2]["reasoning"] == {"effort": "medium"}
    assert calls[-1][2]["max_tokens"] == 230
    assert audit_results(caplog) == ["received", "approved", "received", "success"]


@pytest.mark.parametrize("operation", ["controller", "primary", "fallback", "stream"])
def test_continuous_output_cannot_extend_model_deadlines(monkeypatch, caplog, operation):
    monkeypatch.setattr(privacy, "entity_spans", lambda *args: [])
    for role in ("PRIMARY", "FALLBACK"):
        monkeypatch.setenv(f"VIAPOL_LLM_{role}_KEY", "synthetic")
    t = turn()
    t.update(profile={}, model_messages=[(t["text"], datetime.now(UTC))], intent="clarify", reply="abcdefghijklmnop")
    t["cfg"]["timeouts"].update(dialogue_turn_seconds=1.6, llm_fallback_seconds=1,
                                llm_privacy_controller_seconds=0.1 if operation == "controller" else 2)
    closed, reported = [], []

    class SlowProvider:
        def __init__(self, model, **kwargs):
            self.model = model

        async def ainvoke(self, messages):
            if self.model == "privacy" and operation != "controller":
                return SimpleNamespace(content="SAFE")
            if self.model == "dialogue" and operation == "fallback":
                raise TimeoutError
            if self.model == "reserve" and operation == "primary":
                return SimpleNamespace(content='{"intent":"plan","people":2}')
            try:
                for _ in range(100):
                    await asyncio.sleep(0.02)
            finally:
                closed.append(self.model)
            return SimpleNamespace(content="SAFE" if self.model == "privacy" else '{"intent":"staff"}')

        async def astream(self, messages):
            try:
                for char in t["reply"]:
                    await asyncio.sleep(0.09)
                    yield SimpleNamespace(content=char)
            finally:
                closed.append(self.model)

    monkeypatch.setattr(dialogue, "ChatOpenAI", SlowProvider)
    with turn_limits.scope(t["cfg"]):
        if operation == "stream":
            assert dialogue.stream_public_reply(t, lambda part: reported.append(part) or True) == {}
            assert reported and reported[-1] != t["reply"]
        else:
            result = dialogue.interpret_telegram(t)
            if operation == "primary":
                assert result["profile"]["people"] == 2
            else:
                assert result["intent"] == "model_unavailable"
    assert closed == [{"controller": "privacy", "fallback": "reserve"}.get(operation, "dialogue")]
    assert ("controller_timeout" if operation == "controller" else "timeout") in audit_results(caplog)


def test_failed_local_processing_blocks_all_external_calls(monkeypatch, caplog):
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
    events = [json.loads(r.message) for r in caplog.records if r.name == "viapol.timing"]
    assert [(e["stage"], e["result"]) for e in events] == [("local_privacy", "unavailable")]
    assert "SYNTHETIC_SECRET_IN_ERROR" not in caplog.text


def test_graph_disables_tracing_around_original_state(monkeypatch):
    from langgraph.graph import StateGraph
    from langsmith import get_tracing_context, tracing_context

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


def test_two_tourists_recover_one_answer_with_screened_conversation_and_tool_data(client, monkeypatch):
    import asyncio

    from mcp.server.fastmcp import FastMCP
    from mcp.types import CallToolResult

    from services.api.viapol import catalog_workflow, domain_mcp, ingress, routing
    from tests.test_mcp_domain import serve

    configure_telegram_models()
    name = "Alex Example"
    ru_secret = "synthetic-private-alpha"
    en_secret = "synthetic-private-beta"
    tool_secret = "synthetic-private-tool"
    date = f"{datetime.now(dialogue.MINSK).year + 1}-02-01"
    texts = {
        611: f"{name}. Несвиж, нас 2 {date}. api_key={ru_secret}",
        612: f"{name}. Mir, 2 adults {date}. api_key={en_secret}",
    }
    correction = "Уточнение для Несвижа, теперь нас 4"

    def names(fragment, *_):
        if name in fragment:
            offset = fragment.index(name)
            return [(offset, offset + len(name), "PERSON")]
        return []

    def response(body):
        data = json.loads(body["messages"][-1]["content"])
        if "program_fragments" in data:
            return '{"missing":"ticket_inclusion"}'
        en = data["language"] == "en"
        return json.dumps({"intent": "plan", "route": "Мир" if en else "Несвиж",
                           "people": 4 if any(correction in text for text in data["fragments"]) else 2,
                           "date_options": [{"start": date, "end": date}]})

    monkeypatch.setattr(privacy, "entity_spans", names)
    rows = [{"key": str(i), "date": date, "price": "180 BYN", "seats": "5", "route": city, "title": city,
             "photo": "", "url": f"https://viapol.by/t{i}.htm", "cached": False, "checked": date}
            for i, city in enumerate(("Несвиж", "Мир"))]
    monkeypatch.setattr(dialogue.catalog, "refresh", lambda *_: rows)
    interrupted = False
    publish = routing.publish_turn

    def interrupt_before_commit(db, case, text, config, output, **kwargs):
        nonlocal interrupted
        saved = publish(db, case, text, config, output, **kwargs)
        if not interrupted and case["origin_identity"] == "611":
            interrupted = True
            raise RuntimeError("fixture interruption before publication commit")
        return saved

    monkeypatch.setattr(routing, "publish_turn", interrupt_before_commit)
    with provider(monkeypatch, primary_ok=False, answer=response) as calls:
        for seq, (chat, text) in enumerate(texts.items(), 21):
            event = update(seq, chat, text)
            event["message"]["from"]["language_code"] = "en" if chat == 612 else "ru"
            client.post("/internal/telegram/public/updates", json=event).raise_for_status()
        with store.connect() as db:
            assert interrupted
            cases = {row["origin_identity"]: row["id"] for row in db.execute("SELECT origin_identity,id FROM cases")}
            assert not db.execute("SELECT 1 FROM messages WHERE case_id=%s AND author='ai'", (cases["611"],)).fetchone()
        client.post("/internal/telegram/public/updates", json=update(23, 611, correction)).raise_for_status()
        with store.connect() as db:
            db.execute("UPDATE inbox SET next_attempt=now()-interval '1 second' WHERE bot='public' AND NOT done")
        ingress.run_stream("public", "611")
        assert client.post("/internal/telegram/public/updates", json=update(23, 611, correction)).json() == {"stored": True}

        source = FastMCP("program privacy fixture", stateless_http=True, json_response=True)

        @source.tool()
        def read_program(url: str, timeout_seconds: float) -> CallToolResult:
            return CallToolResult(content=[], structuredContent={
                "source": url, "checked_at": datetime.now(UTC).isoformat(),
                "data": {"title": "Программа", "included": [f"Посещение замка. api_key={tool_secret}"], "description": []},
            })

        monkeypatch.setenv("VIAPOL_MCP_SOURCE_TOKEN", "privacy-source-fixture")
        monkeypatch.setenv("VIAPOL_MCP_DOMAIN_TOKEN", "privacy-domain-fixture")
        with serve(source.streamable_http_app()) as network, serve(domain_mcp.build_app()[0]) as domain:
            monkeypatch.setenv("VIAPOL_MCP_SOURCE_URL", network + "/mcp")
            monkeypatch.setenv("VIAPOL_MCP_DOMAIN_URL", domain + "/mcp")
            program = asyncio.run(domain_mcp.call_tool("read_program", {"url": rows[0]["url"]}, {"read_program"}, 20))
        assert tool_secret in program.data.included[0]
        observation = turn() | {"case_id": cases["611"]}
        assert catalog_workflow.semantic_ticket_check(
            observation, program, dialogue.approved_fragments, dialogue._call_model,
        ) == "unconfirmed"

    texts_sent = [body["messages"][-1]["content"] for _, _, body in calls]
    assert not any(secret in part for part in texts_sent for secret in (name, ru_secret, en_secret, tool_secret))
    for ident in cases.values():
        assert any(f"<ID: {ident}>" in part for part in texts_sent)
    for index, (_, _, body) in enumerate(calls):
        if body["model"] == "dialogue":
            assert calls[index + 1][2]["model"] == "reserve"
            assert calls[index + 1][2]["messages"] == body["messages"]
    assert "Посещение замка" in texts_sent[-1] and "program_fragments" in texts_sent[-1]
    with store.connect() as db:
        counts = db.execute("""
            SELECT c.origin_identity,c.state->>'people' AS people,
                   array_agg(m.body ORDER BY m.id) FILTER (WHERE m.author='tourist') AS original,
                   count(*) FILTER (WHERE m.author='ai' AND m.primary_answer) AS answers
            FROM cases c JOIN messages m ON m.case_id=c.id GROUP BY c.id ORDER BY c.origin_identity
        """).fetchall()
    assert counts == [{"origin_identity": "611", "people": "4", "original": [texts[611], correction], "answers": 1},
                      {"origin_identity": "612", "people": "2", "original": [texts[612]], "answers": 1}]
    with provider(monkeypatch, verdict="BLOCK", answer=response) as rejected:
        assert catalog_workflow.semantic_ticket_check(
            observation, program, dialogue.approved_fragments, dialogue._call_model,
        ) == "unconfirmed"
    assert [body["model"] for _, _, body in rejected] == ["privacy"]

    def unavailable(*_args):
        raise RuntimeError("fixture local screening unavailable")

    monkeypatch.setattr(privacy, "entity_spans", unavailable)
    with provider(monkeypatch, answer=response) as offline:
        assert catalog_workflow.semantic_ticket_check(
            observation, program, dialogue.approved_fragments, dialogue._call_model,
        ) == "unconfirmed"
    assert not offline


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
    rows = [{"key": str(i), "date": day, "price": "180 BYN", "seats": "2", "route": "Несвиж",
                 "title": "Несвиж", "photo": "", "url": "https://viapol.by/test", "cached": False, "checked": day}
            for i, day in enumerate(dates)]
    monkeypatch.setattr(dialogue.catalog, "refresh", lambda *args: rows)
    ordered_mentions = ", ".join(readings[i][0] for i in order)
    text = f"Хочу в Несвиж на двоих, можно {ordered_mentions}. Телефон +375291234567."
    response = {"intent": "plan", "route": "Несвиж", "people": 2,
                "callback_contact": True,
                "date_options": [readings[i][1] for i in order]}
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
    assert not any(call[2].get("stream") for call in calls)
    assert public[0]["body"].startswith("Вот подходящие выезды. Какой хотите обсудить?")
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


def test_telegram_provider_failure_preserves_preferences_until_model_recovers(client, monkeypatch):
    configure_telegram_models()
    monkeypatch.setattr(privacy, "entity_spans", lambda *args: [])
    day = f"{datetime.now(dialogue.MINSK).year + 1}-01-12"
    text = f"Нас 2 человека, в Несвиж {day}"
    with store.connect() as db:
        case = store.channel_case(db, "telegram", "55", "ru")
        db.execute("UPDATE cases SET state=%s WHERE id=%s", (Jsonb({"people": 3, "route": "Сула"}), case["id"]))
    monkeypatch.setattr(dialogue.catalog, "refresh", lambda *args: [])
    with provider(monkeypatch, primary_ok=False, fallback_ok=False) as calls:
        assert client.post("/internal/telegram/public/updates", json=update(11, 55, text)).status_code == 200
    assert [call[2]["model"] for call in calls] == ["privacy", "privacy", "dialogue", "reserve"]
    with store.connect() as db:
        profile = db.execute("SELECT state FROM cases").fetchone()["state"]
        answers = db.execute("SELECT body FROM messages WHERE author='ai' ORDER BY id").fetchall()
    assert not profile.get("manual") and profile["people"] == 3
    assert profile["route"] == "Сула" and "start" not in profile
    assert [action["text"] for action in profile["actions"]] == ["Поговорить с сотрудником"]
    assert [answer["body"] for answer in answers] == [
        "ИИ-помощник временно недоступен. Вы можете передать вопрос сотруднику Виаполя."
    ]
    response = json.dumps({"intent": "plan", "date_options": [{"start": day, "end": day}]})
    with provider(monkeypatch, answer=response) as resumed:
        assert client.post("/internal/telegram/public/updates", json=update(12, 55, "Подходит эта дата")).status_code == 200
    assert [call[2]["model"] for call in resumed] == ["privacy", "privacy", "dialogue"]
    assert not any(call[2].get("stream") for call in resumed)
    with store.connect() as db:
        profile = db.execute("SELECT state FROM cases").fetchone()["state"]
        answer = db.execute("SELECT body FROM messages WHERE author='ai' ORDER BY id DESC LIMIT 1").fetchone()
        assert "не удалось проверить расписание" in answer["body"]
    assert not profile.get("manual") and profile["people"] == 3 and profile["start"] == day
    assert "fallback_question" not in profile


@pytest.mark.parametrize("correction", [
    {"people": True},
    {"reply": "Цена 999 BYN, места гарантированы."},
    {"date_options": [{"start": "2030-01-20", "end": "2030-01-12"}]},
])
def test_invalid_telegram_model_output_preserves_saved_preferences(monkeypatch, correction):
    t = turn()
    timestamp = datetime(2029, 12, 7, tzinfo=UTC)
    t["model_messages"] = [(t["text"], timestamp)]
    t["telegram"] = True
    t["profile"] = {"people": 3, "route": "Сула", "start": "2030-01-05", "end": "2030-01-05"}
    monkeypatch.setattr(privacy, "entity_spans", lambda *args: [])
    answer = json.dumps({"intent": "plan", "route": "Несвиж", **correction})
    with provider(monkeypatch, answer=answer) as calls:
        result = dialogue.build_graph(None).invoke(t)
    assert [call[2]["model"] for call in calls] == ["privacy", "privacy", "dialogue", "dialogue"]
    assert result["intent"] == "model_unavailable"
    assert result["profile"].items() >= t["profile"].items()
    assert not result["profile"].get("manual")
    assert result["actions"] == [{"action": "/staff", "text": "Поговорить с сотрудником"}]


def test_partial_telegram_interpretation_asks_in_ai_mode_without_manual_buttons(monkeypatch):
    t = turn()
    t["model_messages"] = [(t["text"], datetime(2029, 12, 7, tzinfo=UTC))]
    t["telegram"] = True
    t["profile"] = {}
    monkeypatch.setattr(privacy, "entity_spans", lambda *args: [])
    response = {"intent": "plan", "route": "Несвиж", "people": 4,
                "clarification": {"missing": ["travel date"], "question": "В какой день вам удобно отправиться?"}}
    with provider(monkeypatch, answer=json.dumps(response)) as calls:
        result = dialogue.build_graph(None).invoke(t)
    assert [call[2]["model"] for call in calls] == ["privacy", "dialogue", "privacy", "privacy"]
    assert response["clarification"]["question"] in result["reply"]
    assert not result["profile"].get("manual")
    assert not result.get("actions")


def test_limit_is_not_reported_as_a_provider_failure(monkeypatch, caplog):
    from services.api.viapol import turn_limits

    monkeypatch.setattr(privacy, "entity_spans", lambda *args: [])
    t = turn()
    t.update(profile={}, model_messages=[(t["text"], datetime.now(UTC))])
    t["cfg"]["itinerary"] = {"dialogue_model_calls": 1}
    with provider(monkeypatch, primary_ok=False), turn_limits.scope(t["cfg"]):
        assert dialogue.interpret_telegram(t)["intent"] == "model_unavailable"
    assert audit_results(caplog) == ["received", "approved", "provider_unavailable", "model_limit", "limit_reached"]


def test_approval_reuse_requires_identical_prepared_fragment_case_policy_and_turn(monkeypatch):
    t = openai_turn()
    cfg = t["cfg"]
    calls = []
    screened = []

    async def check(settings, role, instruction, text):
        assert role == "controller"
        calls.append(text)
        return "BLOCK" if text == "refuse" else "SAFE"

    def prepare(text, *args, **kwargs):
        screened.append(text)
        return text

    monkeypatch.setattr(dialogue, "_call_model_async", check)
    monkeypatch.setattr(privacy, "prepare_fragment", prepare)
    with turn_limits.scope(cfg):
        for values in (["first", "first"], ["first", "second"]):
            assert dialogue.approved_fragments(t, values) == values
        assert calls == ["first", "second"]
        assert screened == ["first", "first", "first", "second"]
        t["case_id"] += 1
        assert dialogue.approved_fragments(t, ["first"]) == ["first"]
        cfg["models"]["controller"]["name"] = "changed"
        assert dialogue.approved_fragments(t, ["first"]) == ["first"]
        cfg["privacy"]["en_model"] = "changed"
        assert dialogue.approved_fragments(t, ["first"]) == ["first"]
        assert len(calls) == 5
        assert dialogue.approved_fragments(t, ["first", "refuse"]) is None
        assert dialogue.approved_fragments(t, ["first"]) is None
        assert calls[5:] == ["refuse"]
    with turn_limits.scope(cfg):
        assert dialogue.approved_fragments(t, ["first"]) == ["first"]
        assert len(calls) == 7
