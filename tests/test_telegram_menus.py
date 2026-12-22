"""Verify the keyboards and visible callbacks at the Telegram intake boundary."""
import pytest
from psycopg.types.json import Jsonb

from services.api.viapol import store
from tests.test_case_context import tools as tools  # noqa: PLC0414 - pytest fixture
from tests.test_telegram_isolation import client as client  # noqa: PLC0414 - pytest fixture
from tests.test_telegram_isolation import update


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
def test_tourist_start_uses_a_persistent_menu_and_legacy_button_asks_about_the_trip(
    client, tools, language, welcome, parameters, requests,
):
    incoming(client, "public", 1, 120, "/start", lang=language)
    [start] = outgoing(client, "public")
    assert start["text"] == welcome
    menu = start["reply_markup"]
    assert menu["is_persistent"]
    start_button = "▶️ Start" if language == "en" else "▶️ Старт"
    assert menu["keyboard"] == [[{"text": start_button}, {"text": requests}],
                                [{"text": "🇷🇺 Русский"}, {"text": "🇬🇧 English"}]]
    assert "inline_keyboard" not in menu
    with store.connect() as db:
        count = db.execute("SELECT count(*) FROM messages WHERE author='tourist'").fetchone()["count"]
        assert count == 0

    incoming(client, "public", 2, 120, start_button, lang=language)
    assert outgoing(client, "public") == [start]

    incoming(client, "public", 3, 120, parameters, lang=language)
    [question] = outgoing(client, "public")
    expected = "Which trip would you like to plan or discuss?" if language == "en" else "Какую поездку хотите подобрать или обсудить?"
    assert question["text"].startswith(expected)
    with store.connect() as db:
        assert not db.execute("SELECT state FROM cases").fetchone()["state"].get("manual")
        assert db.execute("SELECT event->'context_receipt'->>'status' AS status FROM inbox WHERE seq='3'").fetchone() == {
            "status": "applied",
        }


def test_requests_keyboard_opens_the_same_accessible_cases_as_command(client):
    with store.connect() as db:
        first = store.channel_case(db, "telegram", "120", "ru")["id"]
        second = db.execute("""
            INSERT INTO cases(lang,origin_channel,origin_identity) VALUES ('ru','telegram','120') RETURNING id
        """).fetchone()["id"]
        store.channel_case(db, "telegram", "121", "ru")
    incoming(client, "public", 1, 120, "/cases")
    incoming(client, "public", 2, 120, "Мои обращения")
    command, menu = outgoing(client, "public")
    assert command == menu
    assert {button["callback_data"] for row in menu["reply_markup"]["inline_keyboard"] for button in row} == {
        f"/switch {first}", f"/switch {second}",
    }
    incoming(client, "public", 3, 120, f"/combine {second}")
    [combined] = outgoing(client, "public")
    assert combined["text"] == "Объединение обращений больше недоступно."


def test_previous_case_combine_button_never_changes_the_new_current_case(client):
    with store.connect() as db:
        source = store.channel_case(db, "telegram", "120", "ru")["id"]
        target, current = [row["id"] for row in db.execute("""
            INSERT INTO cases(lang,origin_channel,origin_identity) VALUES
                ('ru','telegram','120'),('ru','telegram','120') RETURNING id
        """)]
    incoming(client, "public", 1, 120, f"/switch {current}")
    outgoing(client, "public")
    incoming(client, "public", 2, 120, f"/combine {source} {target}", callback=True)
    [result] = outgoing(client, "public")
    assert "Объединение обращений больше недоступно" in result["text"]
    with store.connect() as db:
        assert db.execute("SELECT id FROM combined_itineraries").fetchone() is None
        assert db.execute("SELECT case_id FROM channels WHERE identity='120'").fetchone()["case_id"] == current


@pytest.mark.parametrize(("chat", "middle"), [(700, "👤 Мои"), (800, "👥 В работе")])
def test_staff_menu_keeps_current_card_next_to_role_navigation(client, chat, middle):
    with store.connect() as db:
        cfg = store.config(db)
        cfg["staff"]["telegram_ids"] = [700]
        cfg["team"]["administrator_telegram_ids"] = [800]
        db.execute("UPDATE settings SET value=%s", (Jsonb(cfg),))
        store.sync_staff(db, cfg)
    for seq, start in enumerate(("/start", "▶️ Старт"), 1):
        incoming(client, "staff", seq, chat, start)
        menu, welcome = outgoing(client, "staff")
        assert welcome["text"].startswith("Добро пожаловать")
        assert menu["reply_markup"]["is_persistent"]
        assert [button["text"] for row in menu["reply_markup"]["keyboard"] for button in row] == [
            "▶️ Старт", "📥 Ожидающие", middle, "🔥 Горячие", "📋 Карточка обращения",
        ]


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
