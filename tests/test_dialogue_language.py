"""AE183. UI controls are independent of semantic interpretation and contact timers."""
from uuid import uuid4

import pytest
from psycopg.types.json import Jsonb

from services.api.viapol import domain_mcp, store
from tests.test_case_context import client as client  # noqa: PLC0414
from tests.test_case_context import tools as tools  # noqa: PLC0414
from tests.test_contextual_questions import install, state
from tests.test_dialogue_graph import DAY, channel_session, observation
from tests.test_telegram_isolation import update
from tests.test_telegram_menus import incoming, outgoing
from tests.test_web_journey import new_session


def snapshot(ident):
    with store.connect() as db:
        return db.execute("""
            SELECT lang,state,mode,last_tourist,inactivity_due_at,selection_version,assignment_version
            FROM cases WHERE id=%s
        """, (ident,)).fetchone()


@pytest.mark.parametrize("channel", ["telegram", "pwa", "widget"])
@pytest.mark.parametrize("ui,reply", [("ru", "en"), ("en", "ru")])
@pytest.mark.parametrize("owner", [False, True])
def test_hint_once_without_dialogue(client, tools, monkeypatch, channel, ui, reply, owner):
    if channel == "telegram":
        ident, _ = channel_session(client, channel, ui)
        path, headers, data = "/internal/telegram/public/updates", {}, update(1, 51, "/" + reply)
    else:
        ident, headers = new_session(client, channel, ui)
        path = "/v1/messages"
        data = {"case": ident, "operation": str(uuid4()), "lang": ui, "text": "/" + reply}
    with store.connect() as db:
        db.execute("""UPDATE cases SET state=%s,mode=%s,inactivity_due_at=now()+interval '1 hour'
                      WHERE id=%s""", (Jsonb({"communication_lang": reply, "people": 2,
                        "_open_question": {"message": 3, "minutes": 60}}), "human" if owner else "ai", ident))
    before = snapshot(ident)
    calls = []
    install(monkeypatch, lambda *args: calls.append(args))
    for _ in range(2):
        assert client.post(path, json=data, **({"headers": headers} if headers else {})).is_success
    assert not calls
    assert before == snapshot(ident)
    with store.connect() as db:
        [hint] = db.execute("SELECT author,body FROM messages WHERE case_id=%s", (ident,))
        assert hint["author"] == "system"
        assert not db.execute("SELECT 1 FROM outbox WHERE bot='staff'").fetchone()
    control = ("кнопками выбора языка" if channel == "telegram" else "переключателем языка") if ui == "ru" else (
        "language buttons" if channel == "telegram" else "language switch")
    assert control in hint["body"]


@pytest.mark.parametrize("channel", ["telegram", "pwa", "widget"])
@pytest.mark.parametrize("ui,reply", [("ru", "en"), ("en", "ru")])
def test_request_language_controls_cards_and_neutral_followup(client, tools, monkeypatch, channel, ui, reply):
    ident, send = channel_session(client, channel, ui)
    calls = []
    def respond(role, data):
        calls.append(data)
        return {"intent": "plan", "message_language": reply if len(calls) == 1 else None,
                "people": 2, "date_options": [{"start": DAY, "end": DAY}]}
    install(monkeypatch, respond)
    monkeypatch.setattr(domain_mcp, "catalog_for_period", lambda q: observation(q.start))
    send(1, "What about Несвиж for two?" if reply == "en" else "Как поехать в Nesvizh вдвоём?")
    profile, answers = state(ident)
    assert profile["communication_lang"] == reply
    assert ("phone" if reply == "en" else "номер") in answers[0]
    assert snapshot(ident)["lang"] == ui
    send(2, DAY)
    assert state(ident)[0]["communication_lang"] == reply and len(calls) == 2
    assert calls[1]["language"] == reply
    with store.connect() as db:
        assert [r["lang"] for r in db.execute("""
            SELECT event#>>'{diagnostics,publication,language}' AS lang FROM inbox WHERE case_id=%s
        """, (ident,))] == [reply, reply]
    assert snapshot(ident)["lang"] == ui


def test_explicit_language_and_command_in_sentence(client, tools, monkeypatch):
    ident, send = channel_session(client, "telegram", "ru")
    install(monkeypatch, lambda *_: {"intent": "staff", "message_language": "ru", "requested_language": "en"})
    send(1, "/en теперь не работает, позовите сотрудника и ответьте по-английски")
    profile, answers = state(ident)
    assert "staff" in answers[0] and profile["communication_lang"] == "en"
    assert snapshot(ident)["lang"] == "ru"


def test_telegram_keyboard_switch(client, tools):
    incoming(client, "public", 1, 51, "/start")
    [welcome] = outgoing(client, "public")
    assert {"text": "🇬🇧 English"} in welcome["reply_markup"]["keyboard"][-1]
    incoming(client, "public", 2, 51, "🇬🇧 English")
    [welcome] = outgoing(client, "public")
    assert "The bot is ready" in welcome["text"]
    with store.connect() as db:
        assert db.execute("SELECT lang FROM cases").fetchone()["lang"] == "en"
        assert not db.execute("SELECT 1 FROM messages").fetchone()


def test_switch_is_authorized_and_does_not_invalidate_context(client, tools):
    from services.api.viapol import case_context
    ident, headers = new_session(client, "pwa", "ru")
    _, other = new_session(client, "widget", "en")
    before = snapshot(ident)
    data = {"case": ident, "lang": "en"}
    assert client.post("/v1/language", headers=other, json=data).status_code == 403
    assert client.post("/v1/language", headers=headers, json=data).is_success
    after = snapshot(ident)
    assert after == before | {"lang": "en"}
    assert case_context.version(dict(before, id=ident)) == case_context.version(dict(after, id=ident))


def test_delayed_web_input_cannot_revert_interface(client, tools, monkeypatch):
    ident, headers = new_session(client, "pwa", "ru")
    install(monkeypatch, lambda *_: {"intent": "company", "message_language": "ru"})
    assert client.post("/v1/language", headers=headers, json={"case": ident, "lang": "en"}).is_success
    assert client.post("/v1/messages", headers=headers, json={
        "case": ident, "lang": "ru", "operation": str(uuid4()), "text": "Сколько лет работает компания?"
    }).is_success
    assert snapshot(ident)["lang"] == "en"
    assert state(ident)[0]["communication_lang"] == "ru"
