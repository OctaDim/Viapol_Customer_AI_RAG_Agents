import asyncio
from time import monotonic, sleep
from uuid import uuid4

import pytest
from psycopg.types.json import Jsonb
from viapol_mcp.knowledge import SearchResult

from services.api.viapol import store
from services.mcp_sources import server
from tests.test_case_context import client as client  # noqa: PLC0414
from tests.test_case_context import tools as tools  # noqa: PLC0414
from tests.test_contextual_questions import install, state
from tests.test_dialogue_graph import DAY, STAMP, channel_session, observation
from tests.test_mcp_domain import serve


@pytest.mark.parametrize("mode", ["useful", "unrelated", "conflict", "forged", "off", "late"])
def test_free_knowledge_question_through_both_mcp_levels(client, tools, monkeypatch, mode):
    ident, send = channel_session(client, "pwa", "en")
    with store.connect() as db:
        cfg = store.config(db)
        cfg["knowledge_base"].update(enabled=mode != "off", api_url="https://example.org/search")
        db.execute("UPDATE settings SET value=%s", (Jsonb(cfg),))
        db.execute("UPDATE cases SET state=%s WHERE id=%s",
                   (Jsonb({"chosen": observation().rows[0].model_dump()}), ident))
    query = "Can we take rest breaks on the route?"
    fact = "The group stops twice to rest."
    requests = []

    async def search(command, *, notify):
        requests.append(command.query)
        if mode == "late":
            await asyncio.sleep(8)
        return SearchResult.model_validate({
            "available": True, "started_at": STAMP, "elapsed_seconds": 8 if mode == "late" else 0.1,
            "fragments": [{"route": "Несвиж", "departure": DAY, "text": fact,
                           "document_id": "DOC-98", "title": "private.pdf"}]})

    def respond(role, data):
        if "supplement" in data:
            assert data["language"] == "en"
            assert "DOC-98" not in str(data) and "private.pdf" not in str(data)
            return {"index": 0, "quote": fact if mode != "forged" else "Free transport.",
                    "relevant": mode != "unrelated", "conflict": mode == "conflict"}
        return {"intent": "company", "message_language": "en", "tasks": [] if mode == "off" else [
            {"id": "support", "tool": "search_knowledge", "arguments": {"question": query}}]}

    install(monkeypatch, respond)
    monkeypatch.setattr(server, "search", search)
    monkeypatch.setenv("VIAPOL_MCP_SOURCE_TOKEN", uuid4().hex)
    with serve(server.build_app()[0]) as endpoint:
        monkeypatch.setenv("VIAPOL_MCP_SOURCE_URL", endpoint + "/mcp")
        send(1, "How experienced is Viapol and can we have a breather along the way?")
        if mode == "late":
            assert fact not in str(state(ident)[1])
            with store.connect() as db:
                db.execute("UPDATE cases SET lang='ru' WHERE id=%s", (ident,))
            deadline = monotonic() + 12
            while monotonic() < deadline and len(state(ident)[1]) == 1:
                sleep(0.1)
            replies = state(ident)[1]
            assert len(replies) == 2 and "1992" in replies[0] and replies[1] == fact
            return
    assert [r.question for r in requests] == ([] if mode == "off" else [query])
    assert all(r.route == "Несвиж" and r.departure == DAY for r in requests)
    answer, = state(ident)[1]
    assert (fact in answer) == (mode == "useful")
    assert "1992" in answer and "Free transport" not in answer


@pytest.mark.parametrize(("elapsed", "late"), [(2.0, False), (2.001, True), (8, True), (15, True)])
def test_initial_boundary_at_transport_start(elapsed, late):
    from services.api.viapol import knowledge

    cfg = store.local_defaults(include_local=False)
    assert cfg["timeouts"]["knowledge_base_initial_seconds"] == 2
    assert cfg["timeouts"]["knowledge_base_deadline_seconds"] == 15
    query = {"route": "Несвиж", "departure": DAY, "question": "Rest stops?", "_question": "Can we rest?"}
    fragment = {"route": "Несвиж", "departure": DAY, "text": "Breaks are scheduled.",
                "document_id": "doc", "title": "source"}
    future = knowledge.KnowledgeFuture()
    future.external_started = 100
    future.finished_at = 100 + elapsed
    future.set_result([fragment])
    assert knowledge.read_initial(cfg, (query, future, 99)) == (None if late else fragment, late)
