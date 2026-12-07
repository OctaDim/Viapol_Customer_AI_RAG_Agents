"""Verify the keyboards and visible callbacks at the Telegram intake boundary."""
import pytest
from psycopg.types.json import Jsonb

from services.api.viapol import store
from tests.test_telegram_isolation import client, update  # pytest fixture


def incoming(client, role, sequence, chat, text, *, lang="ru", thread=None, callback=False):
    event = update(sequence, chat, text)
    event["message"]["from"]["language_code"] = lang
    if callback or thread is not None:
        del event["message"]["text"]
        if thread is not None:
            event["message"]["message_thread_id"] = thread
        event["callback_query"] = {"id": str(sequence), "from": event["message"]["from"],
                                   "message": event.pop("message"), "data": text}
    assert client.post(f"/internal/telegram/{role}/updates", json=event).json() == {"stored": True}


def outgoing(client, role):
    sent = []
    while command := client.post(f"/internal/telegram/{role}/next").json():
        receipt = {"lease": command["lease"]}
        path = f"/internal/telegram/{role}/{command['id']}"
        assert client.post(path + "/begin", json=receipt).json() == {"send": True}
        assert client.post(path + "/ack", json=receipt).json() == {"sent": True}
        if command["method"] == "sendMessage":
            sent.append(command["args"])
    return sent


@pytest.mark.parametrize(("language", "welcome", "parameters", "requests"), [
    ("ru", "Бот запущен. Напишите, что вас интересует, или задайте вопрос о поездке.",
     "Выбор по параметрам", "Мои обращения"),
    ("en", "The bot is ready. Tell me what you're interested in or ask a question about your trip.",
     "Choose by preferences", "My requests"),
])
def test_tourist_start_uses_a_persistent_menu_then_opens_the_manual_form(
    client, language, welcome, parameters, requests,
):
    incoming(client, "public", 1, 120, "/start", lang=language)
    [start] = outgoing(client, "public")
    assert start["text"] == welcome
    menu = start["reply_markup"]
    assert menu["is_persistent"]
    assert {button["text"] for row in menu["keyboard"] for button in row} == {parameters, requests}
    assert "inline_keyboard" not in menu
    with store.connect() as db:
        count = db.execute("SELECT count(*) FROM messages WHERE author='tourist'").fetchone()["count"]
        assert count == 0

    incoming(client, "public", 2, 120, parameters, lang=language)
    [form] = outgoing(client, "public")
    assert "How many people" in form["text"] if language == "en" else "Сколько человек" in form["text"]
    assert "inline_keyboard" in form["reply_markup"]


def test_requests_keyboard_opens_the_same_accessible_cases_as_command(client):
    with store.connect() as db:
        first = store.channel_case(db, "telegram", "120", "ru")["id"]
        second = db.execute("INSERT INTO cases(lang) VALUES ('ru') RETURNING id").fetchone()["id"]
        db.execute("INSERT INTO memberships(kind,identity,case_id) VALUES ('telegram','120',%s)", (second,))
        store.channel_case(db, "telegram", "121", "ru")
    incoming(client, "public", 1, 120, "/cases")
    incoming(client, "public", 2, 120, "Мои обращения")
    command, menu = outgoing(client, "public")
    assert command == menu
    assert {button["callback_data"] for row in menu["reply_markup"]["inline_keyboard"] for button in row} == {
        f"/switch {first}", f"/switch {second}", f"/combine {first} {second}",
    }
    incoming(client, "public", 3, 120, f"/combine {second}")
    [combined] = outgoing(client, "public")
    assert combined["text"] == f"Объединены обращения: №{first}, №{second}."


def test_previous_case_combine_button_never_changes_the_new_current_case(client):
    with store.connect() as db:
        source = store.channel_case(db, "telegram", "120", "ru")["id"]
        target, current = [row["id"] for row in db.execute("INSERT INTO cases(lang) VALUES ('ru'),('ru') RETURNING id")]
        for case in (target, current):
            db.execute("INSERT INTO memberships VALUES ('telegram','120',%s)", (case,))
    incoming(client, "public", 1, 120, f"/switch {current}")
    outgoing(client, "public")
    incoming(client, "public", 2, 120, f"/combine {source} {target}", callback=True)
    [result] = outgoing(client, "public")
    assert "Откройте исходное обращение" in result["text"]
    with store.connect() as db:
        assert db.execute("SELECT id FROM combined_itineraries").fetchone() is None


def test_obsolete_staff_button_gets_visible_feedback_in_its_original_topic(client):
    with store.connect() as db:
        cfg = store.config(db)
        cfg["staff"]["telegram_ids"] = [700]
        db.execute("UPDATE settings SET value=%s", (Jsonb(cfg),))
        store.sync_staff(db, cfg)
        case = store.channel_case(db, "telegram", "120", "ru")["id"]
        db.execute("INSERT INTO topics(staff_id,case_id,thread) VALUES (700,%s,42)", (case,))

    incoming(client, "staff", 1, 700, "/obsolete-action", thread=42)
    [response] = outgoing(client, "staff")
    assert response["message_thread_id"] == 42
    assert response["text"] == "Действие недоступно. Откройте актуальную карточку обращения и попробуйте снова."
