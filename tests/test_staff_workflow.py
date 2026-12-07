"""Staff permissions, handover and booking lifecycle in isolated PostgreSQL."""
from datetime import datetime
from uuid import uuid4
from zoneinfo import ZoneInfo

from psycopg.types.json import Jsonb

from services.api.viapol import routing, staff_navigation, staff_translation, store, team
from tests.test_telegram_isolation import client, update  # pytest fixture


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


def test_booked_ai_answer_audit_and_staff_correction(client):
    with store.connect() as db:
        case_id, cfg = arrange(db)
        departure = {"key":"b", "title":"Несвиж", "route":"Несвиж", "date":"2030-06-08"}
        db.execute("UPDATE cases SET state=%s", (Jsonb({"chosen":departure}),))
        assert command(db, case_id, 700, "/book A-17", cfg)
        case = db.execute('SELECT * FROM cases WHERE id=%s', (case_id,)).fetchone()
        team.public_reply(db, case, 700, "Подтверждаю, место сбора у гостиницы в 08:30.", cfg)
        assert command(db, case_id, 700, "/ai", cfg)

    def tourist_asks(seq):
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
    monkeypatch.setattr(staff_translation.privacy, "prepare_fragment", lambda *args: safe)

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
    buttons = {button["text"]: button["callback_data"] for row in summary["args"]["reply_markup"]["inline_keyboard"]
               for button in row}

    def press(seq, staff, thread, label="Взять диалог"):
        callback = {
            "id": f"staff-{seq}", "from": {"id": staff}, "data": buttons[label],
            "message": {"message_id": 91, "chat": {"id": staff, "type": "private"},
                        "message_thread_id": thread},
        }
        response = client.post("/internal/telegram/staff/updates",
                               json={"update_id": seq, "callback_query": callback})
        assert response.json() == {"stored": True}

    press(301, 700, 30)
    press(302, 700, 30)
    press(303, 701, 31)
    press(304, 700, 30, "Переписка")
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
