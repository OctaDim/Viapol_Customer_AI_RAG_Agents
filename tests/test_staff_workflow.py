"""Staff permissions, handover and booking lifecycle in isolated PostgreSQL."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest
from psycopg.types.json import Jsonb

from services.api.viapol import (
    availability,
    privacy,
    routing,
    staff_navigation,
    staff_translation,
    store,
    team,
)
from tests.test_model_privacy import provider, turn
from tests.test_telegram_isolation import client as client  # noqa: PLC0414 - re-export the pytest fixture
from tests.test_telegram_isolation import update


def arrange(db, lang="ru"):
    cfg = store.config(db)
    cfg["staff"]["telegram_ids"] = [700, 701, 702]
    cfg["team"]["administrator_telegram_ids"] = [800]
    db.execute("UPDATE settings SET value=%s", (Jsonb(cfg),))
    store.sync_staff(db, cfg)
    today = datetime.now(ZoneInfo(cfg["work_calendar"]["timezone"])).date()
    db.execute("UPDATE staff SET checked=%s,available=true", (today,))
    case = store.channel_case(db, "telegram", "101", lang)
    db.execute("UPDATE cases SET owner=700,mode='human' WHERE id=%s", (case["id"],))
    for chat, thread in ((700, 30), (701, 31), (702, 32), (800, 40)):
        db.execute("INSERT INTO topics(staff_id,case_id,thread) VALUES (%s,%s,%s)",
                   (chat, case["id"], thread))
    return case["id"], cfg


def command(db, case_id, chat, text, cfg):
    case = db.execute("SELECT * FROM cases WHERE id=%s FOR UPDATE", (case_id,)).fetchone()
    return team.command(db, case, chat, text, cfg)


def staff_update(client, seq, chat, text, *, callback=False, thread=None):
    event = update(seq, chat, text)
    message = event["message"]
    if thread is not None:
        message["message_thread_id"] = thread
    if callback:
        event["callback_query"] = {"message": event.pop("message"), "from": message["from"],
                                   "data": text, "id": str(seq)}
    assert client.post("/internal/telegram/staff/updates", json=event).json() == {"stored": True}


@pytest.mark.parametrize("start", ["/start", "Старт"])
def test_personal_and_scheduled_prompts_open_the_same_shift(client, monkeypatch, start):
    class WorkClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return current.astimezone(tz)

    monkeypatch.setattr(availability, "datetime", WorkClock)
    with store.connect() as db:
        case_id, cfg = arrange(db)
        zone = ZoneInfo(cfg["work_calendar"]["timezone"])
        current = datetime.now(zone).replace(hour=8, minute=54, second=59, microsecond=0)
        cfg["work_calendar"]["exceptions"][current.date().isoformat()] = {"hours": ["09:00-17:00"]}
        db.execute("UPDATE settings SET value=%s", (Jsonb(cfg),))
        db.execute("UPDATE staff SET available=false, checked=NULL")
        assert availability.health_check(db, cfg) == 0

    current += timedelta(seconds=1)
    if start == "Старт":
        with store.connect() as db:
            assert availability.health_check(db, cfg) == 3
    staff_update(client, 901, 700, start)

    welcome = "Добро пожаловать в служебный бот"
    first = "Вы на работе и можете принимать обращения"
    again = "Вы уже на работе"
    with store.connect() as db:
        messages = [row["args"] for row in db.execute(
            "SELECT args FROM outbox WHERE target=700 AND method='sendMessage' ORDER BY id")]
        greeting, = [message for message in messages if message["text"] == welcome]
        button, = greeting["reply_markup"]["inline_keyboard"][0]
        assert button["text"].endswith("Я на работе")
        assert any(key["text"].endswith("Старт") for message in messages
                   for row in message.get("reply_markup", {}).get("keyboard", []) for key in row)
        daily = [message for message in messages if message["text"].startswith("Проверка связи")]
        if start == "Старт":
            assert daily[0]["reply_markup"]["inline_keyboard"][0][0]["callback_data"] == button["callback_data"]

    staff_update(client, 902, 701, button["callback_data"], callback=True)
    staff_update(client, 903, 700, daily[0]["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
                 if daily else button["callback_data"], callback=True)
    current += timedelta(minutes=10)
    with store.connect() as db:
        assert availability.health_check(db, cfg) == (0 if daily else 3)
        assert availability.health_check(db, cfg) == 0
        scheduled = db.execute("""
            SELECT target,args FROM outbox WHERE args->>'text' LIKE 'Проверка связи%%' ORDER BY target
        """).fetchall()
        assert [row["target"] for row in scheduled] == [700, 701, 702]
        callbacks = [row["args"]["reply_markup"]["inline_keyboard"][0][0]["callback_data"] for row in scheduled]
        assert callbacks[0] == button["callback_data"]
        case = db.execute("SELECT * FROM cases WHERE id=%s FOR UPDATE", (case_id,)).fetchone()
        routing.handoff(db, case, {"people": 2}, "Проверить наличие мест", cfg)
        assert db.execute("SELECT chat FROM transfer_recipients ORDER BY chat").fetchall() == [
            {"chat": 700}, {"chat": 800},
        ]
        db.execute("UPDATE cases SET state=jsonb_set(state,'{people}','3') WHERE id=%s", (case_id,))
        prior = db.execute("SELECT id,alert_at,due_at FROM transfers").fetchone()

    staff_update(client, 904, 700, "/break")
    staff_update(client, 905, 700, button["callback_data"] if daily else callbacks[0], callback=True)
    staff_update(client, 906, 701, callbacks[1], callback=True)
    staff_update(client, 907, 701, callbacks[1], callback=True)
    with store.connect() as db:
        assert db.execute("SELECT chat,available FROM staff WHERE chat=ANY(%s) ORDER BY chat",
                          ([700, 701, 702],)).fetchall() == [
            {"chat": 700, "available": False}, {"chat": 701, "available": True},
            {"chat": 702, "available": False},
        ]
        feedback = db.execute("""
            SELECT target,args->>'text' AS text FROM outbox WHERE target IN (700,701) AND case_id IS NULL
                AND method='sendMessage'
        """).fetchall()
        for chat in (700, 701):
            assert feedback.count({"target": chat, "text": first}) == 1
            assert feedback.count({"target": chat, "text": again}) == 1
        assert any(row["target"] == 701 and "провер" in row["text"].lower() for row in feedback
                   if not row["text"].startswith("Проверка связи"))
        recipients = db.execute("SELECT chat FROM transfer_recipients ORDER BY chat").fetchall()
        assert recipients == [{"chat": 700}, {"chat": 701}, {"chat": 800}]
        late_summary = db.execute("SELECT args->>'text' AS text FROM outbox WHERE target=701 AND transfer=%s",
                                  (prior["id"],)).fetchone()
        assert "Участники: 3" in late_summary["text"]
        assert db.execute("SELECT id,alert_at,due_at FROM transfers").fetchone() == prior
        assert db.execute("SELECT owner,mode FROM cases WHERE id=%s", (case_id,)).fetchone() == {
            "owner": None, "mode": "waiting",
        }

    current = current.replace(hour=17, minute=0)
    staff_update(client, 908, 702, callbacks[2], callback=True)
    with store.connect() as db:
        assert not db.execute("SELECT available FROM staff WHERE chat=702").fetchone()["available"]
        feedback = db.execute("SELECT args->>'text' AS text FROM outbox WHERE target=702 ORDER BY id DESC LIMIT 1").fetchone()
        assert "рабоч" in feedback["text"].lower()


def test_ready_keeps_working_when_a_handoff_locks_a_case(client, monkeypatch):
    class WorkClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return current.astimezone(tz)

    monkeypatch.setattr(availability, "datetime", WorkClock)
    with store.connect() as db:
        case_id, cfg = arrange(db)
        zone = ZoneInfo(cfg["work_calendar"]["timezone"])
        current = datetime.now(zone).replace(hour=9, minute=0, second=0, microsecond=0)
        cfg["work_calendar"]["exceptions"][current.date().isoformat()] = {"hours": ["09:00-17:00"]}
        db.execute("UPDATE settings SET value=%s", (Jsonb(cfg),))
        db.execute("UPDATE staff SET available=false, checked=NULL")
        case = db.execute("SELECT * FROM cases WHERE id=%s", (case_id,)).fetchone()
        routing.handoff(db, case, case["state"], "Проверить наличие мест", cfg)
        availability.health_check(db, cfg)
        nonce = db.execute("SELECT check_nonce FROM staff WHERE chat=700").fetchone()["check_nonce"]

    with ThreadPoolExecutor(max_workers=1) as pool, store.connect() as db:
        db.execute("SELECT 1 FROM cases WHERE id=%s FOR UPDATE", (case_id,))
        confirmation = pool.submit(staff_update, client, 950, 700, f"/ready {nonce}", callback=True)
        confirmation.result(timeout=3)
        assert not db.execute("SELECT 1 FROM transfer_recipients WHERE chat=700").fetchone()

    with store.connect() as db:
        assert availability.health_check(db, cfg) == 0
        assert availability.health_check(db, cfg) == 0
        assert db.execute("SELECT chat FROM transfer_recipients WHERE chat=700").fetchall() == [{"chat": 700}]
        assert db.execute("SELECT owner,mode FROM cases WHERE id=%s", (case_id,)).fetchone() == {
            "owner": None, "mode": "waiting",
        }


def test_two_invitees_can_be_pending_and_withdraw_only_one(client):
    with store.connect() as db:
        case_id, cfg = arrange(db)
        assert command(db, case_id, 700, "/transfer 701", cfg)
        assert command(db, case_id, 700, "/transfer 702", cfg)
        invites = db.execute("SELECT id,recipient,state FROM invitations ORDER BY recipient").fetchall()
        assert [row["state"] for row in invites] == ["pending", "pending"]
        assert command(db, case_id, 700, f"/withdraw {invites[0]['id']}", cfg)
        assert command(db, case_id, 701, f"/accept {invites[0]['id']}", cfg)
        assert db.execute("SELECT owner FROM cases").fetchone()["owner"] == 700
        assert command(db, case_id, 702, f"/accept {invites[1]['id']}", cfg)
        assert db.execute("SELECT owner FROM cases").fetchone()["owner"] == 702
        assert db.execute("SELECT count(*) AS n FROM tasks WHERE closed IS NULL AND kind='accept'").fetchone()["n"] == 0


def test_booking_move_emits_two_public_messages_and_never_cancels(client):
    with store.connect() as db:
        case_id, cfg = arrange(db, "en")
        old = {"key": "a", "title": "Nesvizh", "date": "2030-06-01"}
        replacement = {"key": "b", "title": "Mir", "date": "2030-06-08"}
        db.execute("UPDATE cases SET state=%s", (Jsonb({"chosen": old}),))
        assert command(db, case_id, 700, "/book A-17", cfg)
        db.execute("UPDATE cases SET state=%s", (Jsonb({"chosen": replacement}),))
        assert command(db, case_id, 701, "/move same", cfg)
        assert command(db, case_id, 700, "/move same", cfg)
        assert command(db, case_id, 700, "/move same", cfg)
        booking = db.execute("SELECT status,number,departure FROM bookings").fetchone()
        assert booking == {"status": "moved", "number": "A-17", "departure": replacement}
        events = db.execute("SELECT kind FROM booking_events ORDER BY id").fetchall()
        assert [event["kind"] for event in events] == ["book", "move"]
        bodies = [row["body"] for row in db.execute("SELECT body FROM messages WHERE public ORDER BY id")]
        assert len(bodies) == 3
        assert "Nesvizh" in bodies[1] and "Mir" in bodies[2]
        assert "A-17" in bodies[2]


def test_booked_ai_answer_audit_and_staff_correction(client, monkeypatch):
    monkeypatch.setattr(privacy, "entity_spans", lambda *args: [])
    with store.connect() as db:
        case_id, cfg = arrange(db)
        cfg["models"] = turn()["cfg"]["models"]
        db.execute("UPDATE settings SET value=%s", (Jsonb(cfg),))
        departure = {"key":"b", "title":"Несвиж", "route":"Несвиж", "date":"2030-06-08"}
        db.execute("UPDATE cases SET state=%s", (Jsonb({"chosen":departure}),))
        assert command(db, case_id, 700, "/book A-17", cfg)
        case = db.execute('SELECT * FROM cases WHERE id=%s', (case_id,)).fetchone()
        team.public_reply(db, case, 700, "Подтверждаю, место сбора у гостиницы в 08:30.", cfg)
        assert command(db, case_id, 700, "/ai", cfg)

    def tourist_asks(seq):
        with provider(monkeypatch, answer='{"intent": "program"}'):
            assert client.post('/internal/telegram/public/updates', json=update(
                seq, 101, 'Какое место сбора у нашей группы?')).status_code == 200

    tourist_asks(1)
    with store.connect() as db:
        audit = db.execute("""SELECT args->>'text' AS body FROM outbox WHERE target=700 AND case_id=%s
                              AND args->>'text' LIKE 'Вопрос туриста%%'""", (case_id,)).fetchone()
        assert '08:30' in audit['body'] and 'Основание' in audit['body']
        case = db.execute('SELECT * FROM cases WHERE id=%s FOR UPDATE', (case_id,)).fetchone()
        team.public_reply(db, case, 700, "Подтверждаю, место сбора у гостиницы теперь в 08:45.", cfg)
        assert db.execute('SELECT mode FROM cases WHERE id=%s', (case_id,)).fetchone()['mode'] == 'human'
        assert command(db, case_id, 700, '/ai', cfg)
    tourist_asks(2)
    with store.connect() as db:
        reply = db.execute("SELECT body FROM messages WHERE author='ai' AND case_id=%s ORDER BY id DESC LIMIT 1",
                           (case_id,)).fetchone()['body']
        assert '08:45' in reply
        assert db.execute("SELECT count(*) AS n FROM booking_events WHERE kind='book'").fetchone()['n'] == 1
        assert db.execute('SELECT thread FROM topics WHERE staff_id=700 AND case_id=%s',
                          (case_id,)).fetchone()['thread'] == 30


def test_private_answers_close_only_selected_colleague_question(client):
    with store.connect() as db:
        case_id, cfg = arrange(db)
        assert command(db, case_id, 700, "/ask 701 Посадка у гостиницы?", cfg)
        assert command(db, case_id, 700, "/ask 701 Есть детское кресло?", cfg)
        tasks = db.execute("SELECT id FROM tasks WHERE staff_id=701 ORDER BY id").fetchall()
        assert len(tasks) == 2
        ident = tasks[1]["id"]
        assert command(db, case_id, 702, f"/answer {ident} Чужой ответ", cfg)
        assert command(db, case_id, 701, f"/answer {ident} Кресло будет", cfg)
        assert command(db, case_id, 701, f"/answer {ident} Дубликат", cfg)
        assert db.execute("SELECT id FROM tasks WHERE closed IS NULL").fetchall() == tasks[:1]
        assert db.execute("SELECT owner FROM cases WHERE id=%s", (case_id,)).fetchone()["owner"] == 700
        rows = db.execute("SELECT author,body,public,actor FROM messages ORDER BY id").fetchall()
        assert rows[-1] == {"author": "staff_note", "body": "Кресло будет", "public": False, "actor": 701}
        assert len(rows) == 3 and all(not entry["public"] for entry in rows)


def test_invitation_reminder_is_once_and_preserves_owner(client):
    with store.connect() as db:
        case_id, cfg = arrange(db)
        assert command(db, case_id, 700, "/transfer 701", cfg)
        assert team.remind_invitations(db) == 0
        db.execute("UPDATE invitations SET reminder_due_at=now()-interval '1 second'")
        assert team.remind_invitations(db) == 1
        assert team.remind_invitations(db) == 0
        assert db.execute("SELECT owner FROM cases").fetchone()["owner"] == 700
        assert db.execute("SELECT state FROM invitations").fetchone()["state"] == "pending"


def test_reply_draft_requires_selection_and_confirmation(client):
    with store.connect() as db:
        case_id, cfg = arrange(db)
        assert staff_navigation.navigate(db, 700, "Кресло будет", None, cfg)
        ident = db.execute("SELECT id FROM staff_drafts").fetchone()["id"]
        assert staff_navigation.navigate(db, 700, f"/send-draft {ident}", None, cfg)
        assert db.execute("SELECT id FROM messages").fetchone() is None
        assert staff_navigation.navigate(db, 700, f"/draft {ident} {case_id}", None, cfg)
        assert db.execute("SELECT id FROM messages").fetchone() is None
        assert staff_navigation.navigate(db, 700, f"/edit-draft {ident} Кресло подтверждено", None, cfg)
        assert staff_navigation.navigate(db, 701, f"/send-draft {ident}", None, cfg)
        assert db.execute("SELECT id FROM messages").fetchone() is None
        assert staff_navigation.navigate(db, 700, f"/send-draft {ident}", None, cfg)
        assert staff_navigation.navigate(db, 700, f"/send-draft {ident}", None, cfg)
        assert db.execute("SELECT body FROM messages WHERE public").fetchall() == [
            {"body": "Сотрудник Виаполя · Кресло подтверждено"}
        ]


def test_staff_translation_sends_only_reviewed_fragment(client, monkeypatch):
    original = "Позвоните мне на +375291234567"
    safe = "Позвоните мне на <телефон>"
    reviewed = []
    monkeypatch.setattr(privacy, "entity_spans", lambda *args: [])

    def blocked(cfg, role, prompt, fragment):
        reviewed.append((role, fragment))
        return "BLOCK"

    def approved(cfg, role, prompt, fragment):
        reviewed.append((role, fragment))
        return "SAFE" if role == "controller" else "Call me at <телефон>"

    with store.connect() as db:
        case_id, cfg = arrange(db, "en")
        cfg["models"]["controller"]["name"] = "fixture-privacy"
        cfg["models"]["primary"]["url"] = "http://127.0.0.1:1"
        monkeypatch.setattr(staff_translation.dialogue, "_call_model", blocked)
        assert staff_translation.translate(cfg, case_id, original, "en") is None
        assert reviewed == [("controller", safe)]

        monkeypatch.setattr(staff_translation.dialogue, "_call_model", approved)
        assert command(db, case_id, 700, f"/translate-reply {original}", cfg)
        assert reviewed[1:] == [("controller", safe), ("primary", safe)]
        assert db.execute("SELECT id FROM messages WHERE public").fetchone() is None
        assert db.execute("SELECT body FROM messages WHERE author='draft'").fetchone()["body"] == original
        assert db.execute("SELECT body FROM staff_drafts").fetchone()["body"] == "Call me at <телефон>"


def test_tourist_message_translation_uses_the_language_of_each_original(client, monkeypatch):
    originals = ("На 17.07.2032 это стоит 120 BYN?", "Does it cost 120 BYN on 17.07.2032?")
    targets = ("Перевести на английский", "Перевести на русский")
    with store.connect() as db:
        case_id, _ = arrange(db, "en")
    for seq, source in enumerate(originals, start=801):
        assert client.post("/internal/telegram/public/updates", json=update(seq, 101, source)).is_success
    staff_update(client, 803, 700, "/history", thread=30)
    with store.connect() as db:
        rows = db.execute("""
            SELECT id,body FROM messages WHERE author='tourist' ORDER BY id
        """).fetchall()
        commands = db.execute("""
            SELECT args FROM outbox WHERE target=700 AND case_id=%s AND method='sendMessage' ORDER BY id
        """, (case_id,)).fetchall()
        assert [row["body"] for row in rows] == list(originals)
        for row, label in zip(rows, targets):
            attached, = [item["args"] for item in commands if item["args"]["text"] == row["body"]]
            assert any(button["text"].endswith(label) and button["callback_data"] == f"/translate {row['id']}"
                       for keys in attached["reply_markup"]["inline_keyboard"] for button in keys)
        history = next(item["args"] for item in commands if all(x in item["args"]["text"] for x in originals))
        assert [button["callback_data"] for keys in history["reply_markup"]["inline_keyboard"] for button in keys
                if button["callback_data"].startswith("/translate ")] == [f"/translate {row['id']}" for row in rows]

    translated = {"en": originals[1], "ru": originals[0]}
    monkeypatch.setattr(staff_translation, "translate", lambda _cfg, _case, _source, lang: translated[lang])
    staff_update(client, 804, 700, f"/translate {rows[0]['id']}", thread=30, callback=True)
    staff_update(client, 805, 700, f"/translate {rows[1]['id']}", thread=30, callback=True)
    monkeypatch.setattr(staff_translation, "translate", lambda *_: None)
    staff_update(client, 806, 700, f"/translate {rows[0]['id']}", thread=30, callback=True)

    with store.connect() as db:
        sent = db.execute("""
            SELECT args->>'text' AS text FROM outbox WHERE target=700 AND case_id=%s
                AND method='sendMessage' ORDER BY id DESC LIMIT 3
        """, (case_id,)).fetchall()
        assert [row["text"] for row in reversed(sent)] == [
            f"Оригинал\n{originals[0]}\n\nПеревод\n{originals[1]}",
            f"Оригинал\n{originals[1]}\n\nПеревод\n{originals[0]}",
            "Перевод сейчас недоступен. Оригинал сохранён.",
        ]
        assert db.execute("SELECT body FROM messages WHERE author='tourist' ORDER BY id").fetchall() == [
            {"body": source} for source in originals
        ]
        assert db.execute("SELECT id FROM outbox WHERE bot='public' AND args->>'text' LIKE 'Оригинал%%'").fetchone() is None


@pytest.mark.parametrize(("lang", "primary_ok"), [("ru", True), ("en", False)])
def test_summary_and_draft_use_the_configured_dialogue_models(client, monkeypatch, lang, primary_ok):
    monkeypatch.setattr(privacy, "entity_spans", lambda *args: [])
    source = "Pick-up at 08:30?" if lang == "ru" else "Сбор в 08:30?"
    translated = "Сбор в 08:30?" if lang == "ru" else "Pick-up at 08:30?"
    edited = "Сбор в 08:45." if lang == "ru" else "Pick-up at 08:45."
    with store.connect() as db:
        case_id, cfg = arrange(db, lang)
        cfg["models"] = turn()["cfg"]["models"]
        db.execute("UPDATE settings SET value=%s", (Jsonb(cfg),))
        case = db.execute("SELECT * FROM cases WHERE id=%s", (case_id,)).fetchone()
        transfer = db.execute("""
            INSERT INTO transfers(id,case_id,requested,revision) VALUES (%s,%s,%s,1) RETURNING *
        """, (uuid4(), case_id, source)).fetchone()
        routing.deliver_summary(db, case, transfer, 700)
        original = db.execute("SELECT args FROM outbox WHERE target=700 AND transfer=%s",
                              (transfer["id"],)).fetchone()["args"]
        callback, = [b["callback_data"] for row in original["reply_markup"]["inline_keyboard"] for b in row
                     if b["callback_data"].startswith("/translate-summary ")]
        current_language = "en" if lang == "ru" else "ru"
        db.execute("UPDATE cases SET state=%s,lang=%s WHERE id=%s", (Jsonb({"people": 17}), current_language, case_id))

    phrase = f"{source} +375291234567"
    context = turn(lang)
    context.update(case_id=case_id, profile={}, text=phrase)
    with provider(monkeypatch, answer=translated, primary_ok=primary_ok) as calls:
        assert staff_translation.dialogue.consult_model(context, ["group size"]) == translated
        staff_update(client, 901, 701, callback, callback=True, thread=31)
        staff_update(client, 902, 700, callback, callback=True, thread=30)
        with store.connect() as db:
            db.execute("UPDATE cases SET lang=%s WHERE id=%s", (lang, case_id))
        staff_update(client, 903, 700, f"/translate-reply {phrase}", thread=30)
    expected = [
        ("http://primary.invalid/v1/chat/completions", "Bearer synthetic-primary", "privacy"),
        ("http://primary.invalid/v1/chat/completions", "Bearer synthetic-primary", "dialogue"),
    ]
    if not primary_ok:
        expected.append(("http://fallback.invalid/v1/chat/completions", "Bearer synthetic-fallback", "reserve"))
    assert [(url, auth, body["model"]) for url, auth, body in calls] == expected * 3
    summary_instruction = calls[len(expected) + 1][2]["messages"][0]["content"]
    assert ("into English" if lang == "ru" else "into Russian") in summary_instruction
    assert "291234567" not in str(calls)
    assert "<телефон>" in calls[-1][2]["messages"][-1]["content"]

    with store.connect() as db:
        messages = [r["text"] for r in db.execute("""
            SELECT args->>'text' AS text FROM outbox WHERE target=700 AND method='sendMessage' ORDER BY id
        """)]
        assert f"Оригинал\n{original['text']}\n\nПеревод\n{translated}" in messages
        assert not db.execute("SELECT 1 FROM messages WHERE public").fetchone()
        assert db.execute("SELECT 1 FROM outbox WHERE target=701 AND args->>'text' LIKE 'Это резюме недоступно%%'").fetchone()
        draft = db.execute("SELECT id,body FROM staff_drafts WHERE chat=700").fetchone()
        assert draft["body"] == translated

    staff_update(client, 904, 700, f"/edit-draft {draft['id']} {edited}", thread=30)
    staff_update(client, 905, 700, f"/send-draft {draft['id']}", callback=True, thread=30)
    staff_update(client, 906, 700, f"/send-draft {draft['id']}", callback=True, thread=30)
    with store.connect() as db:
        prefix = "Сотрудник Виаполя" if lang == "ru" else "Viapol staff"
        assert db.execute("SELECT body,actor FROM messages WHERE public").fetchall() == [
            {"body": f"{prefix} · {edited}", "actor": 700},
        ]


def test_topic_summary_precedes_card_which_is_pinned_once_and_edited_in_place(client):
    with store.connect() as db:
        case_id, cfg = arrange(db)
        case = db.execute("SELECT * FROM cases WHERE id=%s", (case_id,)).fetchone()
        transfer = db.execute("""
            INSERT INTO transfers(id,case_id,requested,revision)
            VALUES(%s,%s,'Детское кресло',(SELECT revision FROM settings)) RETURNING *
        """, (uuid4(), case_id)).fetchone()
        routing.deliver_summary(db, case, transfer, 700)

    def next_command(method):
        response = client.post("/internal/telegram/staff/next")
        assert response.status_code == 200, response.text
        cmd = response.json()
        assert cmd["method"] == method
        return cmd

    def acknowledge(cmd, message_id=None):
        body = {"lease": cmd["lease"], "message_id": message_id}
        response = client.post(f"/internal/telegram/staff/{cmd['id']}/ack", json=body)
        assert response.status_code == 200, response.text

    summary = next_command("sendMessage")
    assert summary["args"]["text"].startswith("Просьба: Детское кресло")
    assert summary["args"]["message_thread_id"] == 30
    acknowledge(summary, 500)
    card = next_command("sendMessage")
    assert f"№{case_id}" in card["args"]["text"]
    acknowledge(card, 501)
    acknowledge(card, 501)
    pin = next_command("pinChatMessage")
    assert pin["args"] == {"chat_id": 700, "message_id": 501, "disable_notification": True}
    acknowledge(pin)

    with store.connect() as db:
        store.message(db, case_id, "tourist", "А где посадка?")
        staff_navigation.refresh_cards(db, case_id, [700], cfg)
        staff_navigation.refresh_cards(db, case_id, [700], cfg)

    edit = next_command("editMessageText")
    assert edit["args"]["message_id"] == 501
    assert "А где посадка?" in edit["args"]["text"]
    assert "message_thread_id" not in edit["args"]
    acknowledge(edit, 501)
    assert client.post("/internal/telegram/staff/next").json() == {}

    with store.connect() as db:
        store.message(db, case_id, "tourist", "Мы будем у гостиницы")
        staff_navigation.refresh_cards(db, case_id, [700], cfg)

    missing = next_command("editMessageText")
    path = f"/internal/telegram/staff/{missing['id']}"
    assert client.post(path + "/begin", json={"lease": missing["lease"]}).json() == {"send": True}
    failure = {"lease": missing["lease"], "outcome": "message_gone"}
    assert client.post(path + "/fail", json=failure).json() == {"recorded": True}
    assert client.post(path + "/fail", json=failure).json() == {"recorded": True}
    replacement = next_command("sendMessage")
    assert replacement["args"]["message_thread_id"] == 30
    assert "Мы будем у гостиницы" in replacement["args"]["text"]
    acknowledge(replacement, 502)
    new_pin = next_command("pinChatMessage")
    assert new_pin["args"]["message_id"] == 502
    acknowledge(new_pin)
    assert client.post("/internal/telegram/staff/next").json() == {}


def test_take_dialog_version_fences_concurrent_actions(client):
    with store.connect() as db:
        case_id, cfg = arrange(db)
        version = db.execute("SELECT assignment_version FROM cases").fetchone()["assignment_version"]
        assert command(db, case_id, 701, f"/take {version}", cfg)
        assert command(db, case_id, 702, f"/take {version}", cfg)
        assert command(db, case_id, 702, "/take", cfg)
        assert db.execute("SELECT owner FROM cases").fetchone()["owner"] == 701
        assert db.execute("SELECT count(*) AS n FROM messages WHERE public").fetchone()["n"] == 1


def test_handoff_buttons_confirm_assignment_show_history_and_allow_reply(client):
    with store.connect() as db:
        case_id, cfg = arrange(db)
        case = db.execute("SELECT * FROM cases WHERE id=%s", (case_id,)).fetchone()
        store.message(db, case_id, "tourist", "Есть места на этот выезд?")
        store.message(db, case_id, "tourist", "pick:old-selection")
        routing.handoff(db, case, case["state"], "Уточнить выезд", cfg)
    summary = client.post("/internal/telegram/staff/next").json()
    assert summary["args"]["chat_id"] == 700
    assert summary["args"]["message_thread_id"] == 30
    path = f"/internal/telegram/staff/{summary['id']}"
    assert client.post(path + "/begin", json={"lease": summary["lease"]}).json() == {"send": True}
    receipt = {"lease": summary["lease"], "message_id": 91}
    assert client.post(path + "/ack", json=receipt).json() == {"sent": True}
    assert client.post(path + "/ack", json=receipt).json() == {"sent": True}
    with store.connect() as db:
        before_buttons = db.execute("SELECT max(id) AS id FROM outbox").fetchone()["id"]
    buttons = {button["callback_data"].partition(" ")[0]: button
               for row in summary["args"]["reply_markup"]["inline_keyboard"] for button in row}
    assert buttons["/take"]["text"] == "👤 Взять диалог"
    assert buttons["/history"]["text"] == "💬 Переписка"

    def press(seq, staff, thread, action="/take"):
        callback = {
            "id": f"staff-{seq}", "from": {"id": staff}, "data": buttons[action]["callback_data"],
            "message": {"message_id": 91, "chat": {"id": staff, "type": "private"},
                        "message_thread_id": thread},
        }
        response = client.post("/internal/telegram/staff/updates",
                               json={"update_id": seq, "callback_query": callback})
        assert response.json() == {"stored": True}

    press(301, 700, 30)
    press(302, 700, 30)
    press(303, 701, 31)
    press(304, 700, 30, "/history")
    with store.connect() as db:
        case = db.execute("SELECT owner,mode,assignment_version FROM cases WHERE id=%s", (case_id,)).fetchone()
        assert case == {"owner": 700, "mode": "human", "assignment_version": 2}
        replies = db.execute("""
            SELECT target,args->>'text' AS text FROM outbox WHERE bot='staff' AND case_id=%s
                AND method='sendMessage' AND in_topic AND id>%s ORDER BY id
        """, (case_id, before_buttons)).fetchall()
        assert replies[:3] == [
            {"target": 700, "text": "Вы ведёте этот диалог. Ответьте туристу в этой теме."},
            {"target": 700, "text": "Вы уже ведёте этот диалог."},
            {"target": 701, "text": "Назначение уже изменилось. Диалог ведёт Сотрудник 700."},
        ]
        assert len(replies) == 4
        assert replies[3]["target"] == 700
        assert "Турист · Есть места на этот выезд?" in replies[3]["text"]
        assert "Турист · Хочу поехать" in replies[3]["text"]
        assert "pick:old-selection" not in replies[3]["text"]

    reply = update(305, 700, "На этот выезд есть места.")
    reply["message"]["message_thread_id"] = 30
    assert client.post("/internal/telegram/staff/updates", json=reply).json() == {"stored": True}
    delivered = []
    while command := client.post("/internal/telegram/public/next").json():
        assert command["args"]["chat_id"] == 101
        path = f"/internal/telegram/public/{command['id']}"
        assert client.post(path + "/begin", json={"lease": command["lease"]}).json() == {"send": True}
        assert client.post(path + "/ack", json={"lease": command["lease"]}).json() == {"sent": True}
        delivered.append(command["args"]["text"])
    assert delivered.count("Сотрудник Виаполя получил ваше обращение.") == 1
    assert delivered[-1] == "Сотрудник Виаполя · На этот выезд есть места."
