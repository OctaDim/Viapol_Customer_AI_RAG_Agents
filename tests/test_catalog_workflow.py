import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from threading import Event
from uuid import UUID

import pytest
from mcp.server.fastmcp import FastMCP
from mcp.types import CallToolResult, Tool
from psycopg.types.json import Jsonb

from services.api.viapol import catalog_progress, dialogue, domain_mcp, migrate, store
from tests.test_mcp_domain import serve
from tests.test_telegram_isolation import client as client  # noqa: PLC0414
from tests.test_web_journey import legacy_schema

URL = "https://viapol.by/nesvizh.htm"
SATURDAY = "2032-01-03"
CHECKED = "2032-01-02T12:00:00+00:00"


@pytest.mark.parametrize(("date", "seats", "published_ticket", "cached", "expected"), [
    (SATURDAY, "2", False, False, True),
    ("2032-01-04", "2", False, False, False),
    (SATURDAY, "1", False, False, False),
    (SATURDAY, "2", True, False, True),
    (SATURDAY, "2", False, True, False),
])
def test_program_and_availability_workflow(date, seats, published_ticket, cached, expected, monkeypatch):
    monkeypatch.setenv("VIAPOL_MCP_REQUIRED", "1")
    semantic_started = Event()
    availability_evaluated = Event()
    calls = []
    definition = {"name": "read_catalog", "description": "Read published departures.",
                  "inputSchema": {"type": "object", "properties": {"start": {"type": "string"}}}}

    async def tools(allowed, timeout):
        assert allowed == {"read_catalog", "read_program"}
        return [Tool.model_validate(definition)]

    async def call(name, arguments, allowed, timeout):
        assert name in allowed
        if name == "read_program":
            if published_ticket:
                assert availability_evaluated.wait(5)
            return domain_mcp.ProgramObservation.model_validate({
                "source": URL, "checked_at": CHECKED, "cached": False,
                "data": {
                    "title": "Несвиж",
                    "description": ["Посещение замка"],
                    "included": ["Входной билет включён"] if published_ticket else [],
                },
            })
        assert name == "read_catalog"
        assert arguments == {"start": SATURDAY, "end": SATURDAY}
        if not published_ticket:
            assert semantic_started.wait(5)
        return domain_mcp.CatalogResult.model_validate({
            "complete_sources": [URL],
            "rows": [{
                "key": "1", "title": "Несвиж", "url": URL, "date": date,
                "seats": seats, "price": "180 BYN", "source": URL, "checked": CHECKED,
                "cached": cached,
            }],
        })

    def model(settings, role, instruction, content):
        if role == "controller":
            return "SAFE"
        calls.append(content)
        if "ticket_inclusion" in instruction:
            semantic_started.set()
            return '{"missing":"ticket_inclusion"}'
        return json.dumps({"intent": "program_availability", "route": "Несвиж", "people": 2,
                           "weekday": "saturday", "date_options": [{"start": "2032-01-04", "end": "2032-01-04"}]},
                          ensure_ascii=False)

    exact_seats = dialogue._exact_seats

    def evaluate_seats(value):
        availability_evaluated.set()
        return exact_seats(value)

    cfg = store.local_defaults(include_local=False)
    cfg["models"]["controller"]["name"] = "privacy"
    cfg["models"]["primary"]["url"] = "https://fixture.invalid/v1"
    ts = datetime.fromisoformat(CHECKED)
    question = "Что входит в тур в Несвиж и есть ли два места на субботу?"
    monkeypatch.setattr(dialogue.privacy, "entity_spans", lambda *args: [])
    monkeypatch.setattr(dialogue, "_call_model", model)
    monkeypatch.setattr(dialogue, "_exact_seats", evaluate_seats)
    monkeypatch.setattr(domain_mcp, "list_tools", tools)
    monkeypatch.setattr(domain_mcp, "call_tool", call)
    result = dialogue.build_graph(None).invoke({
        "case_id": 17, "lang": "ru", "cfg": cfg, "text": question, "posted_at": ts,
        "profile": {"chosen": {"url": URL, "title": "Несвиж", "route": "Несвиж"}},
        "model_messages": [(question, ts)], "telegram": True,
    })
    assert result["intent"] == "program_availability"
    assert bool(result["cards"]) is expected
    assert json.loads(calls[0])["available_tools"] == [definition]
    assert "Посещение замка" in result["reply"]
    if cached:
        assert CHECKED in result["reply"]
    if published_ticket:
        assert "Входной билет включён" in result["reply"]
        assert len(calls) == 1
    else:
        assert "включение входного билета подтвердить не удалось" in result["reply"]
        assert len(calls) == 2


@pytest.mark.parametrize("channel", ["telegram", "pwa", "widget"])
@pytest.mark.parametrize("lang", ["ru", "en"])
def test_unavailable_assistant_can_transfer_original_question(client, monkeypatch, channel, lang):
    from tests.test_model_privacy import configure_telegram_models
    from tests.test_telegram_isolation import update
    from tests.test_web_journey import new_session

    configure_telegram_models()
    monkeypatch.setenv("VIAPOL_MCP_REQUIRED", "1")
    monkeypatch.setenv("VIAPOL_MCP_DOMAIN_TOKEN", "fixture-domain")
    monkeypatch.setattr(dialogue.privacy, "entity_spans", lambda *args: [])

    async def tools(allowed, timeout):
        return []

    monkeypatch.setattr(domain_mcp, "list_tools", tools)
    monkeypatch.setattr(dialogue, "_call_model",
                        lambda settings, role, instruction, content: "SAFE" if role == "controller" else None)
    question = "Что входит в поездку?" if lang == "ru" else "What is included in the trip?"
    if channel == "telegram":
        with store.connect() as db:
            case = store.channel_case(db, "telegram", "55", lang)["id"]
    else:
        case, headers = new_session(client, channel, lang)
    with store.connect() as db:
        db.execute("UPDATE cases SET state='{\"people\": 2, \"route\": \"Несвиж\", \"manual\": true}' WHERE id=%s",
                   (case,))

    def send(identifier, text, *, callback=False):
        if channel == "telegram":
            payload = update(identifier, 55, text) if not callback else {
                "update_id": identifier, "callback_query": {
                    "id": f"action-{identifier}", "data": text, "from": {"id": 55},
                    "message": {"chat": {"type": "private", "id": 55}},
                },
            }
            return client.post("/internal/telegram/public/updates", json=payload)
        return client.post("/v1/messages", headers=headers, json={
            "text": text, "lang": lang, "case": case, "operation": str(UUID(int=identifier)),
        })

    with serve(domain_mcp.build_app()[0]) as endpoint:
        monkeypatch.setenv("VIAPOL_MCP_DOMAIN_URL", endpoint + "/mcp")
        assert send(11, question).is_success
    with store.connect() as db:
        assert db.execute("SELECT count(*) AS n FROM transfers").fetchone()["n"] == 0
        profile = db.execute("SELECT state FROM cases WHERE id=%s", (case,)).fetchone()["state"]
        reply = db.execute("SELECT body FROM messages WHERE case_id=%s AND author='ai'", (case,)).fetchone()["body"]
    if lang == "ru":
        assert reply == "ИИ-помощник временно недоступен. Вы можете передать вопрос сотруднику Виаполя."
        label = "Поговорить с сотрудником"
    else:
        assert reply == "The AI assistant is temporarily unavailable. You can pass your question to a Viapol staff member."
        label = "Talk to Viapol staff"
    action, = profile["actions"]
    assert action["text"] == label
    assert profile["people"] == 2 and not profile.get("manual")
    with serve(domain_mcp.build_app()[0]) as endpoint:
        monkeypatch.setenv("VIAPOL_MCP_DOMAIN_URL", endpoint + "/mcp")
        assert send(12, action["action"], callback=True).is_success
        assert send(13, action["action"], callback=True).is_success
    with store.connect() as db:
        assert db.execute("SELECT requested FROM transfers WHERE case_id=%s", (case,)).fetchall() == [
            {"requested": question},
        ]


def test_upgrade_retires_manual_settings_from_saved_configuration(client, monkeypatch):
    with legacy_schema(monkeypatch, "0020_combined_itineraries"):
        original = store.initial_settings()
        legacy = original | {"conversation": original["conversation"] | {
            "allow_mode_switch": False, "manual_group_sizes": [2, 7],
        }}
        with store.connect() as db:
            old = db.execute("INSERT INTO settings(value) VALUES (%s) RETURNING revision",
                             (Jsonb(legacy),)).fetchone()["revision"]
        store.setup()
        store.setup()
        with store.connect() as db:
            assert migrate.revisions(db) == [migrate.head()]
            assert db.execute("SELECT value,revision FROM settings").fetchone() == {
                "value": original, "revision": old + 1,
            }


@pytest.mark.parametrize("correction", [False, True])
def test_date_choices_restrict_the_current_catalog_search(monkeypatch, correction):
    monkeypatch.setenv("VIAPOL_MCP_REQUIRED", "1")
    posted = datetime.fromisoformat("2026-12-07T19:59:00+03:00")

    class FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return posted.astimezone(tz)

    monkeypatch.setattr(dialogue, "datetime", FrozenDatetime)
    profile = {"people": 2, "start": "2026-12-09", "end": "2026-12-11", "options": [{"key": "old"}]}
    days = ["2026-12-08"] if correction else ["2026-12-11", "2026-12-09"]
    question = "завтра" if correction else "Какие есть поездки на среду и пятницу?"
    calls = []

    def model(settings, role, instruction, content):
        if role == "controller":
            return "SAFE"
        assert json.loads(content)["message_dates"] == ["2026-12-07"]
        return json.dumps({"intent": "compare" if correction else "plan",
                           "date_options": [{"start": day, "end": day} for day in days]})

    async def tools(allowed, timeout):
        return []

    async def catalog_read(name, arguments, allowed, timeout):
        calls.append(name)
        return domain_mcp.CatalogResult.model_validate({
            "complete_sources": [URL],
            "rows": [
                {"key": day, "title": "Несвиж", "url": URL, "date": day, "seats": "2", "price": "180 BYN",
                 "source": URL, "checked": posted.isoformat(), "cached": False}
                for day in ["2026-12-09", "2026-12-10", "2026-12-11"]
            ],
        })

    cfg = store.local_defaults(include_local=False)
    cfg["models"]["controller"]["name"] = "privacy"
    cfg["models"]["primary"]["url"] = "https://fixture.invalid/v1"
    monkeypatch.setattr(dialogue.privacy, "entity_spans", lambda *args: [])
    monkeypatch.setattr(dialogue, "_call_model", model)
    monkeypatch.setattr(domain_mcp, "list_tools", tools)
    monkeypatch.setattr(domain_mcp, "call_tool", catalog_read)
    result = dialogue.build_graph(None).invoke({
        "case_id": 17, "lang": "ru", "text": question, "posted_at": posted, "model_messages": [(question, posted)],
        "telegram": True, "cfg": cfg, "profile": profile,
    })
    assert calls == ["read_catalog"]
    assert result["intent"] == "plan"
    assert [card["date"] for card in result["cards"]] == ([] if correction else sorted(days))
    if correction:
        assert "На 2026-12-08 подходящих выездов пока нет" in result["reply"]


def test_telegram_compound_search_publishes_one_result_through_both_mcp_levels(client, monkeypatch):
    from tests.test_model_privacy import configure_telegram_models
    from tests.test_telegram_isolation import update

    configure_telegram_models()
    source = FastMCP("published data fixture", stateless_http=True, json_response=True)
    pending = Event()
    release = Event()
    calls = []
    extra_program = False

    @source.tool()
    def read_schedule(url: str, timeout_seconds: float) -> CallToolResult:
        row = {"key": "1", "title": "Несвиж", "url": URL, "date": SATURDAY, "seats": "2", "price": "180 BYN",
               "duration_days": None, "start_time": "", "price_basis": "person", "route": "Несвиж", "photo": ""}
        rows = [row, row | {"key": "2", "url": "https://viapol.by/other.htm"}] if extra_program else [row]
        calls.append("schedule")
        return CallToolResult(content=[], structuredContent={
            "source": url, "checked_at": CHECKED, "complete": True, "rows": rows,
        })

    @source.tool()
    def read_program(url: str, timeout_seconds: float) -> CallToolResult:
        assert url == URL
        calls.append("program")
        pending.set()
        assert release.wait(10)
        return CallToolResult(content=[], structuredContent={
            "source": URL, "checked_at": CHECKED,
            "data": {"title": "Несвиж", "description": ["Посещение замка"], "included": []},
        })

    def model(settings, role, instruction, content):
        if role == "controller":
            return "SAFE"
        if "ticket_inclusion" in instruction:
            return '{"missing":"ticket_inclusion"}'
        if "task" in json.loads(content):
            return json.dumps({"missing": ["program identity"], "question": "Какую из программ Несвижа выбрали?"})
        assert {tool["name"] for tool in json.loads(content)["available_tools"]} == {
            "read_catalog", "read_program", "read_case_context", "update_case_context",
        }
        return '{"intent":"program_availability","route":"Несвиж","people":2,"weekday":"saturday"}'

    monkeypatch.setattr(dialogue.privacy, "entity_spans", lambda *args: [])
    monkeypatch.setattr(dialogue, "_call_model", model)
    monkeypatch.setenv("VIAPOL_MCP_REQUIRED", "1")
    monkeypatch.setenv("VIAPOL_MCP_DOMAIN_TOKEN", "fixture-domain")
    monkeypatch.setenv("VIAPOL_MCP_SOURCE_TOKEN", "fixture-source")
    question = "Что входит в тур в Несвиж и есть ли два места на субботу?"
    with store.connect() as db:
        url = store.config(db)["source"]["tours"]
        db.execute("UPDATE settings SET value=jsonb_set(value,'{source}',jsonb_build_object('tours', %s::text))", (url,))
        case = store.channel_case(db, "telegram", "55", "ru")["id"]
    with serve(source.streamable_http_app()) as source_url, serve(domain_mcp.build_app()[0]) as domain_url:
        monkeypatch.setenv("VIAPOL_MCP_SOURCE_URL", source_url + "/mcp")
        monkeypatch.setenv("VIAPOL_MCP_DOMAIN_URL", domain_url + "/mcp")
        event = update(11, 55, question)
        event["message"]["date"] = int(datetime.fromisoformat(CHECKED).timestamp())
        with ThreadPoolExecutor(max_workers=1) as pool:
            response = pool.submit(client.post, "/internal/telegram/public/updates", json=event)
            try:
                assert pending.wait(10)
                with store.connect() as db:
                    assert catalog_progress.current(db, case)["phase"] == "searching"
                    assert db.execute("SELECT count(*) AS n FROM messages WHERE author='ai'").fetchone()["n"] == 0
                    assert db.execute("SELECT count(*) AS n FROM outbox WHERE args ? 'catalog_progress'").fetchone()["n"] == 1
            finally:
                release.set()
            assert response.result(timeout=10).is_success
        with store.connect() as db:
            assert catalog_progress.current(db, case)["phase"] == "idle"
            profile = db.execute("SELECT state FROM cases WHERE id=%s", (case,)).fetchone()["state"]
            assert [card["date"] for card in profile["options"]] == [SATURDAY]
            result, = db.execute("""
                SELECT body FROM messages WHERE case_id=%s AND author='ai' AND primary_answer
            """, (case,)).fetchall()
            assert "Посещение замка" in result["body"] and "опубликованных мест хватает" in result["body"]
        assert calls[0] == "schedule" and sorted(calls) == ["program", "schedule", "schedule"]

        calls.clear()
        extra_program = True
        event = update(12, 56, question)
        event["message"]["date"] = int(datetime.fromisoformat(CHECKED).timestamp())
        assert client.post("/internal/telegram/public/updates", json=event).is_success
        assert calls == ["schedule"]
        with store.connect() as db:
            reply, = db.execute("SELECT body FROM messages WHERE case_id!=%s AND author='ai'", (case,)).fetchall()
            assert "программ" in reply["body"] and "Несвижа" in reply["body"]
