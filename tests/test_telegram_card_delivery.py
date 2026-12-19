"""Publish departure cards through the real API, outbox, and public bot."""
import os
import shutil
from contextlib import ExitStack
from time import monotonic, sleep

import pytest
from psycopg.types.json import Jsonb

from services.api.viapol import routing, store
from services.api.viapol.app import app
from tests.test_mcp_domain import serve
from tests.test_telegram_isolation import client as client  # noqa: PLC0414
from tests.test_telegram_processes import ROOT, TOKENS, Providers, start_process
from tests.test_telegram_processes import test_providers as telegram_server

CHAT = 101
PHOTO = "https://viapol.by/test-card-photo.png"
CAPTION_LIMIT = 100
TEXT_LIMIT = 180
REPLY = "Вот подходящий выезд."
BASE = "/internal/telegram/public"
UNRELATED = "Отдельный ответ туристу."


@pytest.fixture
def public_bot(client, tmp_path):
    source = ROOT / "services/public_bot"
    python = source / ".venv/bin/python"
    if not python.is_file():
        pytest.skip("Install the independent public bot package")
    folder = shutil.copytree(source, tmp_path / "public_bot",
                             ignore=shutil.ignore_patterns(".venv", "__pycache__", "*.local.toml", ".env"))
    provider = Providers()
    with ExitStack() as stack:
        telegram = stack.enter_context(telegram_server(provider))
        with store.connect() as db:
            cfg = store.config(db)
            cfg["catalog"]["show_website_link"] = True
            cfg["transport"].update(telegram_url=telegram, assignment_wait_seconds=1, request_timeout_seconds=2,
                                    retry_seconds=0.05, lease_seconds=8, delivery_concurrency=2,
                                    photo_caption_characters=CAPTION_LIMIT, message_characters=TEXT_LIMIT)
            cfg["telegram_delivery"]["first_retry_minutes"] = 5
            db.execute("UPDATE settings SET value=%s", (Jsonb(cfg),))
        api = stack.enter_context(serve(app))
        env = {key: value for key, value in os.environ.items() if not key.startswith(("VIAPOL_", "PYTHONPATH"))}
        env.update(VIAPOL_API_URL=api, VIAPOL_PUBLIC_SERVICE_TOKEN="test-public", VIAPOL_PUBLIC_BOT_TOKEN=TOKENS["public"])

        def start():
            return start_process(stack, [str(python), "main.py"], folder, env)

        yield provider, start


def publish(route, *, photo=PHOTO):
    card = {"key": "nesvizh", "title": "Несвиж", "route": route, "date": "2032-06-01", "price": "180 BYN",
            "seats": "5", "url": "https://viapol.by/t0", "photo": photo}
    with store.connect() as db:
        case = store.channel_case(db, "telegram", str(CHAT), "ru")
        routing.publish_turn(db, case, "", store.config(db), {
            "profile": {"contact_offered": True, "options": [card]}, "reply": REPLY, "cards": [card],
        })
        row = db.execute("SELECT id,body FROM messages WHERE case_id=%s ORDER BY id DESC LIMIT 1",
                         (case["id"],)).fetchone()
        return row["id"], row["body"]


def commands(ident):
    with store.connect() as db:
        return db.execute("""
            SELECT id,method,status,attempts,failure_outcome,lease,telegram_message_id,args->>'text' AS text
            FROM outbox WHERE public_message=%s ORDER BY id
        """, (ident,)).fetchall()


def wait_for(check):
    end = monotonic() + 15
    while monotonic() < end:
        if result := check():
            return result
        sleep(0.05)
    pytest.fail("Expected outbox state did not become ready")


def sent_parts(provider):
    with provider.changed:
        return [(method, msg) for role, method, msg in provider.sent if role == "public" and msg.get("chat_id") == CHAT
                and method in {"sendPhoto", "sendMessage"} and msg.get("text") not in (REPLY, UNRELATED)]


def check_parts(parts, body, *, photo, text_count):
    assert [method for method, _ in parts] == (["sendPhoto"] if photo else []) + ["sendMessage"] * text_count
    if photo:
        caption = parts[0][1]["caption"]
        assert len(caption) <= CAPTION_LIMIT
        if text_count:
            assert caption.endswith("…") and body.startswith(caption[:-1])
        else:
            assert caption == body
    texts = [msg["text"] for method, msg in parts if method == "sendMessage"]
    if text_count:
        assert all(0 < len(text) <= TEXT_LIMIT for text in texts)
        assert "".join(texts) == body
    assert all("reply_markup" not in msg for _, msg in parts[:-1])
    assert parts[-1][1]["reply_markup"]["inline_keyboard"] == [
        [{"text": "Хочу поехать", "callback_data": "pick:nesvizh"}],
        [{"text": "На сайт Виаполь", "url": "https://viapol.by/t0"}],
    ]


@pytest.mark.parametrize(("photo_kind", "route", "expected_photo", "text_count"), [
    ("available", "Мир", True, 0),
    ("available", "Мир и Несвиж " * 6, True, 1),
    ("available", "Мир и Несвиж " * 30, True, 3),
    ("missing", "Мир и Несвиж " * 30, False, 3),
    ("rejected", "Мир", False, 1),
    ("rejected", "Мир и Несвиж " * 30, False, 3),
], ids=["short-photo", "shortened-photo-and-text", "split-text", "missing-photo", "rejected-short", "rejected-split"])
def test_card_uses_one_button_and_keeps_the_full_text(public_bot, photo_kind, route, expected_photo, text_count):
    provider, start = public_bot
    ident, body = publish(route, photo=None if photo_kind == "missing" else PHOTO)
    if photo_kind == "rejected":
        provider.rejected_photo = PHOTO
    start()
    wait_for(lambda: all(row["status"] != "ready" for row in commands(ident)))
    parts = sent_parts(provider)
    if photo_kind == "rejected":
        assert parts[0][0] == "sendPhoto" and parts[0][1]["photo"] == PHOTO
        assert commands(ident)[0]["failure_outcome"] == "photo_unavailable"
        parts = parts[1:]
    check_parts(parts, body, photo=expected_photo, text_count=text_count)
    with store.connect() as db:
        assert db.execute("SELECT body FROM messages WHERE id=%s", (ident,)).fetchone()["body"] == body
    assert sum(row["telegram_message_id"] is not None for row in commands(ident)) == len(parts)


@pytest.mark.parametrize("index", [0, 1], ids=["after-photo", "after-first-text"])
def test_bot_restart_retries_only_the_definitely_unsent_text(public_bot, index):
    provider, start = public_bot
    ident, body = publish("Мир и Несвиж " * 30)
    part = commands(ident)[index + 1]["text"]
    provider.delivery_faults["sendMessage", part] = "retry"
    stop = start()
    failed = wait_for(lambda: next((row for row in commands(ident) if row["failure_outcome"] == "retry"), None))
    acknowledged = commands(ident)[:index + 1]
    assert all(row["status"] == "sent" for row in acknowledged)
    assert len(sent_parts(provider)) == len(acknowledged)
    stop()
    with store.connect() as db:
        db.execute("UPDATE outbox SET deadline=now()-interval '1 second' WHERE id=%s", (failed["id"],))
    start()
    wait_for(lambda: all(row["status"] == "sent" for row in commands(ident)))
    assert commands(ident)[:index + 1] == acknowledged
    assert commands(ident)[index + 1]["attempts"] == 1
    check_parts(sent_parts(provider), body, photo=True, text_count=3)


@pytest.mark.parametrize("lost", ["photo", "text"])
def test_lost_telegram_reply_holds_the_selection_until_original_receipt(client, public_bot, lost):
    provider, start = public_bot
    ident, body = publish("Мир и Несвиж " * 30)
    later = "Минск, следующий вариант"
    with store.connect() as db:
        case = store.channel_case(db, "telegram", str(CHAT), "ru")
        routing.publish_departure_card(db, case, {"key": "minsk"}, later,
                                       [[{"text": "Хочу поехать", "callback_data": "pick:minsk"}]],
                                       store.config(db)["transport"], case["selection_version"])
        later_id = db.execute("SELECT max(id) AS id FROM messages WHERE case_id=%s", (case["id"],)).fetchone()["id"]
    if lost == "photo":
        provider.delivery_faults["sendPhoto", body[:CAPTION_LIMIT - 1].rstrip() + "…"] = "lost_response"
    else:
        provider.delivery_faults["sendMessage", commands(ident)[1]["text"]] = "lost_response"
    stop = start()
    held = wait_for(lambda: next((row for row in commands(ident) if row["failure_outcome"] == "unknown"), None))
    assert held["status"] == "ready" and held["lease"] and held["telegram_message_id"] is None
    accepted = sent_parts(provider)
    assert [method for method, _ in accepted] == (["sendPhoto"] if lost == "photo" else ["sendPhoto", "sendMessage"])
    with store.connect() as db:
        case = store.channel_case(db, "telegram", str(CHAT), "ru")
        unrelated = routing.public(db, case, "ai", UNRELATED)
    assert len(provider.wait_for("public", CHAT, lambda msg: msg["text"] == UNRELATED)) == 1
    wait_for(lambda: commands(unrelated)[0]["status"] == "sent")
    stop()
    with store.connect() as db:
        db.execute("UPDATE outbox SET deadline=now()-interval '1 second' WHERE id=%s", (held["id"],))
    assert client.post(BASE + "/next").raise_for_status().json() == {}
    assert commands(later_id)[0]["status"] == "ready"
    lease = {"lease": str(held["lease"])}
    path = f"{BASE}/{held['id']}"
    assert client.post(path + "/begin", json=lease).json() == {"send": False}
    assert client.post(path + "/ack", json=lease).status_code == 422
    with provider.changed:
        last = accepted[-1]
        message_id = provider.sent.index(("public", last[0], last[1])) + 1
    for _ in range(2):
        assert client.post(path + "/ack", json=lease | {"message_id": message_id}).json() == {"sent": True}
    start()
    wait_for(lambda: all(row["status"] == "sent" for row in commands(ident)))
    wait_for(lambda: commands(later_id)[0]["status"] == "sent")
    parts = sent_parts(provider)
    check_parts(parts[:-1], body, photo=True, text_count=3)
    assert parts[-1][0] == "sendMessage" and parts[-1][1]["text"] == later


def test_card_without_a_receipt_after_worker_exit_cannot_be_claimed_again(client, public_bot):
    ident, _ = publish("Мир и Несвиж " * 30)

    def claim():
        return client.post(BASE + "/next").raise_for_status().json()

    reply = claim()
    assert client.post(f"{BASE}/{reply['id']}/begin", json={"lease": reply["lease"]}).json() == {"send": True}
    assert client.post(f"{BASE}/{reply['id']}/ack", json={"lease": reply["lease"], "message_id": 41}).json() == {"sent": True}

    def expire(command):
        with store.connect() as db:
            db.execute("UPDATE outbox SET deadline=now()-interval '1 second' WHERE id=%s", (command["id"],))

    unstarted = claim()
    expire(unstarted)
    photo = claim()
    assert photo["id"] == unstarted["id"] and photo["lease"] != unstarted["lease"]
    assert client.post(f"{BASE}/{photo['id']}/begin", json={"lease": photo["lease"]}).json() == {"send": True}
    expire(photo)
    assert claim() == {}
    held = commands(ident)[0]
    assert held["failure_outcome"] == "unknown" and str(held["lease"]) == photo["lease"]
    expire(photo)
    assert claim() == {}
