"""AE169. A dependent knowledge read can finish before comparison."""

import asyncio
from threading import Event
from time import monotonic, sleep

import pytest
from psycopg.types.json import Jsonb
from viapol_mcp.comparison import ComparisonPage
from viapol_mcp.knowledge import SearchResult

from services.api.viapol import domain_mcp, source_mcp, store
from tests.test_case_context import client as client  # noqa: PLC0414
from tests.test_case_context import tools as tools  # noqa: PLC0414
from tests.test_contextual_questions import install, state
from tests.test_dialogue_graph import DAY, STAMP, URL, channel_session, observation

OTHER = "https://example.org/excursion"


@pytest.mark.parametrize("mode", ["quick", "ambiguous", "off", "failed", "conflict", "late", "changed"])
def test_comparison_seats_and_meeting(client, tools, monkeypatch, mode):
    ident, send = channel_session(client, "pwa", "ru")
    with store.connect() as db:
        cfg = store.config(db)
        cfg["knowledge_base"].update(enabled=mode != "off", api_url="https://example.org/kb")
        if mode in {"late", "changed"}:
            cfg["timeouts"]["knowledge_base_initial_seconds"] = 0.5
        db.execute("UPDATE settings SET value=%s", (Jsonb(cfg),))
    started, searched, release = Event(), Event(), Event()
    events = []
    call = domain_mcp.call_tool
    wording = "Какой из двух выездов вам подходит?"

    def respond(role, data):
        if "supplement" in data:
            return {"index": 0, "quote": "Место сбора у вокзала.", "conflict": False, "relevant": True}
        if data.get("task"):
            return {"missing": ["preferred departure"], "question": wording}
        available = {tool["name"] for tool in data["available_tools"]}
        assert {"read_comparison", "read_facts", "read_catalog"} <= available
        tasks = [{"id": "day", "tool": "read_catalog", "arguments": {"start": DAY, "end": DAY}},
                 {"id": "offer", "tool": "read_comparison", "arguments": {"url": OTHER}},
                 {"id": "facts", "tool": "read_facts", "arguments": {}}]
        if mode != "off":
            tasks.append({"id": "meet", "tool": "search_knowledge", "arguments": {"question": "место сбора"},
                          "depends_on": ["day"]})
        return {"intent": "compare", "route": "Несвиж", "people": 2, "tasks": tasks,
                "date_options": [{"start": DAY, "end": DAY}]}

    async def trace(name, args, *rest, **kwargs):
        events.append(name)
        return await call(name, args, *rest, **kwargs)

    async def comparison(url, cfg):
        started.set()
        if mode not in {"ambiguous", "off"}:
            assert await asyncio.to_thread(searched.wait, 6)
        events.append("compared")
        return ComparisonPage(source=url, checked_at=STAMP, title="Чужая экскурсия", text="Обед отдельно.")

    def catalog(query):
        assert started.wait(5)
        result = observation()
        if mode == "ambiguous":
            result.rows.append(result.rows[0].model_copy(update={"start_time": "11:30", "key": "9"}))
        events.append("resolved")
        return result

    async def knowledge(cfg, query, progress):
        assert query.route == "Несвиж" and query.departure == DAY
        searched.set()
        if mode in {"late", "changed"}:
            assert await asyncio.to_thread(release.wait, 8)
        text = "Место сбора у вокзала. DOC-22 internal.pdf"
        if mode == "conflict":
            text += " Обед за доплату."
        return SearchResult.model_validate({"available": mode != "failed", "started_at": STAMP, "elapsed_seconds": 0.2,
            "fragments": [{"route": "Несвиж", "departure": DAY, "text": text,
                           "document_id": "DOC-22", "title": "internal.pdf"}]})

    install(monkeypatch, respond)
    monkeypatch.setattr(domain_mcp, "call_tool", trace)
    monkeypatch.setattr(domain_mcp, "catalog_for_period", catalog)
    monkeypatch.setattr(domain_mcp, "knowledge_observation", knowledge)
    monkeypatch.setattr(source_mcp, "comparison", comparison)
    monkeypatch.setattr(domain_mcp, "published_program", lambda q: domain_mcp.ProgramObservation.model_validate({
        "source": URL, "checked_at": STAMP, "cached": False,
        "data": {"title": "Несвиж", "included": ["Обед включён"], "description": []}}))
    send(1, f"Сравни {OTHER} с вашей, проверь два места в Несвиж на субботу и расскажи, где встречается группа")
    if mode in {"late", "changed"}:
        try:
            assert "у вокзала" not in str(state(ident)[1])
            if mode == "changed":
                with store.connect() as db:
                    db.execute("UPDATE cases SET state=state-'options' WHERE id=%s", (ident,))
        finally:
            release.set()
        deadline = monotonic() + 5
        while monotonic() < deadline:
            with store.connect() as db:
                if db.execute("SELECT 1 FROM kb_queries WHERE case_id=%s AND state='done'", (ident,)).fetchone():
                    break
            sleep(0.03)
        else:
            pytest.fail("Late search did not complete")
    profile, answers = state(ident)
    assert sum("у вокзала" in text for text in answers) == int(mode in {"late", "quick"})
    assert all("DOC-22" not in text and "internal.pdf" not in text for text in answers)
    assert events.count("read_comparison") == events.count("read_catalog") == events.count("read_facts") == 1
    with store.connect() as db:
        row, = db.execute("SELECT body FROM messages WHERE case_id=%s AND primary_answer AND author='ai'", (ident,))
    answer = row["body"]
    assert sum("Чужая экскурсия" in text for text in answers) <= 1
    if mode == "ambiguous":
        assert len(profile["options"]) == 2 and "11:30" in answer
        assert answer.count("Чужая экскурсия") == 1
        assert answer.index("Чужая экскурсия") < answer.index(wording)
        assert profile["pending_clarification"]["question"] == wording
        assert wording in answer and not searched.is_set()
        with store.connect() as db:
            work = db.execute("SELECT event->'work' AS work FROM inbox WHERE case_id=%s AND event ? 'work'",
                              (ident,)).fetchone()["work"]
        assert work["parts"] == {"compare": "completed", "program": "clarification"}
        return
    assert (mode == "changed" or len(profile["options"]) == 1) and answer.count("Чужая экскурсия") == 1
    assert DAY in answer and "мест" in answer and "Обед включён" in answer
    assert "internal.pdf" not in answer and "DOC-22" not in answer and "Обед за доплату" not in answer
    if mode == "off":
        assert not searched.is_set()
    else:
        assert events.index("resolved") < events.index("search_knowledge") < events.index("compared")
        assert answer.count("у вокзала") == (1 if mode == "quick" else 0)


def test_publication_keeps_both_approved_company_fact_and_departure_detail(client, tools, monkeypatch):
    ident, send = channel_session(client, "widget", "en")
    with store.connect() as db:
        cfg = store.config(db)
        cfg["knowledge_base"].update(enabled=True, api_url="https://example.org/kb")
        db.execute("UPDATE settings SET value=%s", (Jsonb(cfg),))
        chosen = observation().rows[0].model_dump()
        db.execute("UPDATE cases SET state=%s WHERE id=%s", (Jsonb({"chosen": chosen}), ident))

    async def observe(cfg, query, progress):
        return SearchResult.model_validate({
            "available": True, "started_at": STAMP, "elapsed_seconds": 0.01,
            "fragments": [{"route": "Несвиж", "departure": DAY, "text": "Meeting point at the station.",
                           "document_id": "DOC-22", "title": "internal.pdf"}]})

    def respond(role, data):
        if "supplement" in data:
            return {"index": 0, "quote": "Meeting point at the station.", "conflict": False, "relevant": True}
        return {"intent": "company", "tasks": [
            {"id": "company", "tool": "read_facts", "arguments": {}},
            {"id": "meet", "tool": "search_knowledge", "arguments": {"question": "meeting point"}}]}

    install(monkeypatch, respond)
    monkeypatch.setattr(domain_mcp, "knowledge_observation", observe)
    send(1, "How long has Viapol been running tours and where is the meeting point for ours?")
    answer, = state(ident)[1]
    assert answer.count("1992") == answer.count("at the station") == 1
    assert "internal.pdf" not in answer and "DOC-22" not in answer
