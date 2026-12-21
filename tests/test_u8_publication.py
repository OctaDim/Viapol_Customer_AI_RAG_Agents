"""Compare published programs and enforce the R80 source and publication boundaries."""

import asyncio
from datetime import UTC, datetime
from time import monotonic, sleep
from uuid import uuid4

import pytest
from psycopg.types.json import Jsonb
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route
from viapol_mcp.comparison import ComparisonPage

from services.api.viapol import domain_mcp, knowledge, questions, routing, store
from services.mcp_sources import server
from tests.test_mcp_domain import serve
from tests.test_telegram_isolation import client as client  # noqa: PLC0414
from tests.test_telegram_isolation import update
from tests.test_web_journey import new_session

DAY = "2032-06-01"
ADDRESS = "https://viapol.by/nesvizh.htm"
CARD = {"key": "a1", "title": "Несвиж", "route": "Несвиж", "date": DAY, "seats": "4",
        "price": "180 BYN", "price_basis": "person", "duration_days": 1, "url": ADDRESS}


def configure_tools(monkeypatch):
    for role in ("DOMAIN", "SOURCE"):
        monkeypatch.setenv(f"VIAPOL_MCP_{role}_TOKEN", f"fixture-{role.lower()}")
    monkeypatch.setenv("VIAPOL_MCP_REQUIRED", "1")


@pytest.mark.parametrize("lang", ["ru", "en"])
def test_comparison_uses_both_mcp_levels_and_rechecks_revoked_fact(client, monkeypatch, lang):
    configure_tools(monkeypatch)
    source_url = "https://example.test/tour"
    seen = []

    def read_page(url, timeout, redirects, limit):
        seen.append(url)
        return ComparisonPage(source=url, checked_at=datetime.now(UTC).isoformat(), title="Другой тур",
                              text="Мир и Несвиж. Один день. Цена: 180 BYN с человека. В стоимость входит автобус.")

    monkeypatch.setattr(server, "read_page", read_page)
    monkeypatch.setattr(questions.programs, "read", lambda *_: {
        "description": ["Посещение замка"], "included": ["Обед включён"],
    })
    with serve(domain_mcp.build_app()[0]) as domain, serve(server.build_app()[0]) as sources:
        monkeypatch.setenv("VIAPOL_MCP_DOMAIN_URL", domain + "/mcp")
        monkeypatch.setenv("VIAPOL_MCP_SOURCE_URL", sources + "/mcp")
        with store.connect() as db:
            cfg = store.config(db)
            case = store.channel_case(db, "telegram", "101", lang)
        turn = questions.follow_link(None, {"cfg": cfg, "lang": lang, "text": "Compare " + source_url},
                                     {"options": [CARD]}, source_url)
        assert seen == [source_url] and turn["fact_candidates"]
        assert ("Lunch: not stated" if lang == "en" else "Обед: не указано") in turn["reply"]
        assert "180 BYN" in turn["reply"] and DAY in turn["reply"]

        with store.connect() as db:
            cfg = store.config(db)
            confirmed = store.channel_case(db, "telegram", "102", lang)
            routing.publish_turn(db, confirmed, "Compare", cfg, turn | {"profile": {"contact_offered": True}})
            saved = db.execute("SELECT editor_facts FROM messages WHERE case_id=%s AND public",
                               (confirmed["id"],)).fetchone()["editor_facts"]
            assert saved[0]["key"] == "operator_history"
            for fact in cfg["company_facts"].values():
                fact["approved_for_tourists"] = False
            db.execute("UPDATE settings SET value=%s", (Jsonb(cfg),))
            routing.publish_turn(db, case, "Compare", cfg, turn | {"profile": {"contact_offered": True}})
            body = db.execute("SELECT body FROM messages WHERE public AND case_id=%s", (case["id"],)).fetchone()["body"]
            assert body == turn["reply"]
            assert not db.execute("SELECT 1 FROM messages WHERE NOT public").fetchone()


@pytest.mark.parametrize(("mode", "channel"), [
    ("quick", "pwa"), ("late", "widget"), ("failure", "pwa"), ("empty", "widget"),
    ("before_start", "widget"), ("notification", "pwa"), ("transport", "widget"), ("no_notification", "pwa"),
])
def test_knowledge_mcp_start_and_result_only_publish_supported_content(client, monkeypatch, mode, channel):
    configure_tools(monkeypatch)
    started = []
    outbound = []
    source_calls = []
    question = "Is lunch included?"

    async def provider(request):
        data = await request.json()
        outbound.append(data)
        source_calls.append(request.headers.get("Authorization"))
        if mode == "late":
            await asyncio.sleep(1.55)
        if mode == "failure":
            return JSONResponse({}, status_code=503)
        if mode == "empty":
            return JSONResponse({"fragments": []})
        fragment = {"document_id": "PRIVATE-14", "title": "Hidden June menu", "route": "Несвиж",
                    "departure_date": DAY, "text": "Lunch is included. Vegetarian dishes are available."}
        return JSONResponse({"fragments": [fragment]})

    original = knowledge.KnowledgeFuture.confirmed_start
    original_search = server.search
    original_observe = domain_mcp.knowledge_observation

    async def delay_start(command, *, notify):
        if mode == "before_start":
            await asyncio.sleep(1.55)
        return await original_search(command, notify=None if mode == "no_notification" else notify)

    async def delay_result(*args, **kwargs):
        result = await original_observe(*args, **kwargs)
        if mode in {"transport", "no_notification"}:
            await asyncio.sleep(1.55)
        return result

    async def capture(self, progress, total, message):
        started.append(message)
        if mode == "notification":
            await asyncio.sleep(1.55)
        await original(self, progress, total, message)

    monkeypatch.setattr(server, "search", delay_start)
    monkeypatch.setattr(domain_mcp, "knowledge_observation", delay_result)
    monkeypatch.setattr(knowledge.KnowledgeFuture, "confirmed_start", capture)
    monkeypatch.setattr(domain_mcp, "published_program", lambda query: domain_mcp.ProgramObservation.model_validate({
        "source": query.url, "checked_at": datetime.now(UTC).isoformat(), "cached": False,
        "data": {"title": "Несвиж", "description": [], "included": ["Lunch is included."]}}))
    with serve(Starlette(routes=[Route("/search", provider, methods=["POST"])])) as provider_url:
        monkeypatch.setenv("VIAPOL_KB_TOKEN", "fixture-knowledge")
        monkeypatch.setenv("VIAPOL_KB_TOKEN_ORIGIN", provider_url)
        case, auth = new_session(client, channel, "en")
        with store.connect() as db:
            cfg = store.config(db)
            cfg["knowledge_base"].update(enabled=True, api_url=provider_url + "/search")
            cfg["timeouts"].update(knowledge_base_initial_seconds=0.85, knowledge_base_deadline_seconds=1.15)
            cfg["team"]["administrator_telegram_ids"] = [800]
            db.execute("UPDATE settings SET value=%s", (Jsonb(cfg),))
            store.sync_staff(db, cfg)
            db.execute("UPDATE cases SET state=%s WHERE id=%s", (Jsonb({"chosen": CARD, "contact_offered": True}), case))
        with serve(domain_mcp.build_app()[0]) as domain, serve(server.build_app()[0]) as sources:
            monkeypatch.setenv("VIAPOL_MCP_DOMAIN_URL", domain + "/mcp")
            monkeypatch.setenv("VIAPOL_MCP_SOURCE_URL", sources + "/mcp")
            # Make the input a deterministic program question and use the normal web processing route.
            monkeypatch.setattr("services.api.viapol.ingress.assistant_free_form", lambda *_: False)
            client.post("/v1/messages", headers=auth, json={
                "case": case, "operation": str(uuid4()), "text": question, "lang": "en",
            }).raise_for_status()
            late = mode not in {"quick", "failure", "empty"}
            if late:
                until = monotonic() + 6
                while monotonic() < until:
                    with store.connect() as db:
                        if db.execute("SELECT 1 FROM kb_queries WHERE state='done'").fetchone():
                            break
                    sleep(0.02)
            history = client.get("/v1/history", headers=auth).raise_for_status().json()
            replies = [msg["body"] for msg in history["messages"] if msg["author"] == "ai"]
            assert len(replies) == (2 if late else 1)
            assert ("Vegetarian dishes" in " ".join(replies)) == (mode not in {"failure", "empty"})
            assert sum("lunch is included" in reply.casefold() for reply in replies) == 1
            assert "PRIVATE-14" not in str(history) and "Hidden June menu" not in str(history)
        assert len(started) == (0 if mode == "no_notification" else 1)
        assert set(outbound[0]) == {"question", "route", "departure", "lang"}
        assert source_calls == ["Bearer fixture-knowledge"]
        with store.connect() as db:
            count = db.execute("SELECT count(*) AS n FROM kb_incidents").fetchone()["n"]
            assert count == (0 if mode in {"quick", "empty"} else 1)


def test_reply_to_old_telegram_card_keeps_its_departure(client, monkeypatch):
    from tests.test_telegram_isolation import fake_telegram_model

    fake_telegram_model(monkeypatch, {"А обед включён?": {"intent": "program"}})
    monkeypatch.setattr(questions.programs, "read", lambda *_: {
        "description": [], "included": ["Обед включён"],
    })
    with store.connect() as db:
        cfg = store.config(db)
        case = store.channel_case(db, "telegram", "101", "ru")
        routing.publish_turn(db, case, "", cfg, {"profile": {"options": [CARD], "contact_offered": True},
                                                  "reply": "Выезд", "cards": [CARD.copy()]})
    base = "/internal/telegram/public"
    for telegram_id in (41, 42):
        command = client.post(base + "/next").json()
        receipt = {"lease": command["lease"], "message_id": telegram_id}
        assert client.post(f"{base}/{command['id']}/begin", json=receipt).json()["send"]
        assert client.post(f"{base}/{command['id']}/ack", json=receipt).json()["sent"]
        assert "published_card" not in command["args"]
    with store.connect() as db:
        other = CARD | {"title": "Мир", "route": "Мир", "url": "https://viapol.by/mir.htm", "date": "2032-06-02"}
        db.execute("UPDATE cases SET state=%s,selection_version=8 WHERE id=%s",
                   (Jsonb({"options": [other], "contact_offered": True}), case["id"]))
    incoming = update(501, 101, "А обед включён?")
    incoming["message"]["reply_to_message"] = {"message_id": 42}
    client.post(base + "/updates", json=incoming).raise_for_status()
    with store.connect() as db:
        answer = db.execute("SELECT body FROM messages WHERE author='ai' ORDER BY id DESC LIMIT 1").fetchone()["body"]
        assert DAY in answer and "Несвиж" in answer and "обед включён" in answer


@pytest.mark.parametrize("channel", ["telegram", "pwa", "widget"])
@pytest.mark.parametrize("lang", ["ru", "en"])
def test_conflicting_ordinal_keeps_original_question(client, monkeypatch, channel, lang):
    monkeypatch.setattr("services.api.viapol.ingress.assistant_free_form", lambda *_: False)
    mir = CARD | {"key": "b1", "route": "Мир", "title": "Мир", "url": "https://viapol.by/mir.htm",
                  "date": "2032-06-02"}
    monkeypatch.setattr(questions.programs, "read", lambda db, url, cfg: {
        "description": [], "included": ["Lunch is included." if lang == "en" else "Обед включён"],
    } if url == mir["url"] else None)
    if channel == "telegram":
        with store.connect() as db:
            case = store.channel_case(db, channel, "101", lang)["id"]
        auth = None
    else:
        case, auth = new_session(client, channel, lang)
    with store.connect() as db:
        db.execute("UPDATE cases SET state=%s WHERE id=%s", (
            Jsonb({"options": [CARD, mir], "previous_options": [mir, CARD], "contact_offered": True}), case,
        ))

    def send(seq, text):
        if channel == "telegram":
            body = update(seq, 101, text)
            body["message"]["from"]["language_code"] = lang
            response = client.post("/internal/telegram/public/updates", json=body)
        else:
            response = client.post("/v1/messages", headers=auth, json={
                "case": case, "operation": str(uuid4()), "text": text, "lang": lang,
            })
        response.raise_for_status()

    send(703, "Is lunch included in the second option?" if lang == "en" else "А во втором варианте есть обед?")
    with store.connect() as db:
        question = db.execute("SELECT body FROM messages WHERE author='ai'").fetchone()["body"]
        assert DAY in question and mir["date"] in question and "Мир" in question and "Несвиж" in question
        assert "Lunch is included" not in question and "обед включён" not in question
        actions = db.execute("SELECT state->'actions' AS actions FROM cases WHERE id=%s", (case,)).fetchone()["actions"]
        assert len(actions) == 2
    send(704, "About Мир" if lang == "en" else "Про Мир")
    with store.connect() as db:
        reply = db.execute("SELECT body FROM messages WHERE author='ai' ORDER BY id DESC LIMIT 1").fetchone()["body"]
        assert "Мир" in reply and mir["date"] in reply
        assert ("lunch is included" if lang == "en" else "обед включён") in reply


@pytest.mark.parametrize("language,title,detail", [
    ("ru", "Белорусский калейдоскоп", "мастер-класс"),
    ("en", "The Old Town", "workshop"),
])
def test_named_program_precedes_previous_selection_and_preserves_it(monkeypatch, language, title, detail):
    from services.api.viapol import catalog_workflow, programs

    other = CARD | {"title": title + ", 3 дня", "url": "https://viapol.by/another.htm"}
    profile = {"chosen": CARD, "options": [other, CARD], "route": CARD["route"]}
    turn = {"lang": language, "profile": profile, "text": f"«{title}» — {detail}?",
            "program_detail": detail, "cfg": {"transport": {"message_characters": 4096}}}
    reads = []

    def read(db, url, cfg):
        reads.append(url)
        return {"description": ["Intro. " + detail + " (15:00). Other activities."], "included": []}

    monkeypatch.setattr(programs, "read", read)
    result = questions.question(None, turn)
    assert reads == [other["url"]]
    assert title in result["reply"] and detail in result["reply"] and "Intro" not in result["reply"]
    assert catalog_workflow.program_identity(turn) == other["url"]
    assert result["profile"]["chosen"] == CARD and profile["chosen"] == CARD
    monkeypatch.setattr(programs, "read", lambda *_: {"description": ["Other activities."], "included": []})
    result = questions.question(None, turn)
    assert "Other activities" not in result["reply"]
    assert ("подтвердить" if language == "ru" else "confirm") in result["reply"]


def test_ambiguous_short_title_never_silently_uses_old_choice():
    from services.api.viapol import catalog_workflow

    alternatives = [CARD | {"title": "Путешествие по Беларуси, " + str(n) + " дня",
                            "url": f"https://viapol.by/trip{n}.htm"} for n in (2, 3)]
    turn = {"lang": "ru", "profile": {"chosen": CARD, "options": alternatives},
            "text": "А что входит в «Путешествие по Беларуси»?"}
    result = questions.question(None, turn)
    assert len(result["actions"]) == 2
    assert catalog_workflow.program_identity(turn) is None
    assert result["profile"]["chosen"] == CARD
