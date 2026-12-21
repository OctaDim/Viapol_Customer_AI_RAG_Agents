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


def test_direct_transfer_updates_one_leader_and_preserves_the_original_deadline(client):
    with store.connect() as db:
        case_id, _ = arrange(db)
        db.execute("UPDATE staff SET available=false WHERE chat=702")
        due = db.execute("""
            INSERT INTO transfers(id,case_id,requested,due_at,revision)
            VALUES (%s,%s,'Уточнить место посадки',now()+interval '10 minutes',1) RETURNING due_at
        """, (uuid4(), case_id)).fetchone()["due_at"]
    staff_update(client, 501, 700, "/transfer", callback=True, thread=30)
    with store.connect() as db:
        menu = db.execute("""
            SELECT args FROM outbox WHERE target=700 AND method='sendMessage' AND in_topic ORDER BY id DESC LIMIT 1
        """).fetchone()["args"]
        [choice] = [button['callback_data'] for row in menu['reply_markup']['inline_keyboard'] for button in row]
    staff_update(client, 502, 700, choice, callback=True, thread=30)
    staff_update(client, 502, 700, choice, callback=True, thread=30)
    staff_update(client, 503, 700, choice, callback=True, thread=30)
    with store.connect() as db:
        assert db.execute("SELECT owner,assignment_version FROM cases").fetchone() == {"owner": 701, "assignment_version": 1}
        assert db.execute("SELECT due_at FROM transfers").fetchall() == [{"due_at": due}]
        notices = db.execute("SELECT args FROM outbox WHERE target=701 AND in_topic AND method='sendMessage'").fetchall()
        assert sum("Уточнить место посадки" in notice["args"]["text"] and "Ориентир ответа" in notice["args"]["text"]
                   for notice in notices) == 1
        assert not any('/accept' in str(notice) for notice in notices)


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
        routing.handoff(db, case, {"people": 2}, "Проверить наличие мест")
        assert db.execute("SELECT chat FROM transfer_recipients ORDER BY chat").fetchall() == [
            {"chat": 700}, {"chat": 800},
        ]
        db.execute("UPDATE cases SET state=jsonb_set(state,'{people}','3') WHERE id=%s", (case_id,))
        prior = db.execute("SELECT id,basis_at,due_at FROM transfers").fetchone()

    staff_update(client, 904, 700, "/break")
    staff_update(client, 905, 700, button["callback_data"] if daily else callbacks[0], callback=True)
    staff_update(client, 906, 701, callbacks[1], callback=True)
    staff_update(client, 907, 701, callbacks[1], callback=True)
    with store.connect() as db:
        assert db.execute("SELECT chat,available FROM staff WHERE chat=ANY(%s) ORDER BY chat",
                          ([700, 701, 702],)).fetchall() == [
            {"chat": 700, "available": True}, {"chat": 701, "available": True},
            {"chat": 702, "available": False},
        ]
        feedback = db.execute("""
            SELECT target,args->>'text' AS text FROM outbox WHERE target IN (700,701) AND case_id IS NULL
                AND method='sendMessage'
        """).fetchall()
        for chat in (700, 701):
            assert feedback.count({"target": chat, "text": first}) == (2 if chat == 700 else 1)
            assert feedback.count({"target": chat, "text": again}) == (0 if chat == 700 else 1)
        assert any(row["target"] == 701 and "провер" in row["text"].lower() for row in feedback
                   if not row["text"].startswith("Проверка связи"))
        recipients = db.execute("SELECT chat FROM transfer_recipients ORDER BY chat").fetchall()
        assert recipients == [{"chat": 700}, {"chat": 701}, {"chat": 800}]
        late_summary = db.execute("SELECT args->>'text' AS text FROM outbox WHERE target=701 AND transfer=%s",
                                  (prior["id"],)).fetchone()
        assert "Участники: 3" in late_summary["text"]
        assert db.execute("SELECT id,basis_at,due_at FROM transfers").fetchone() == prior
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
        routing.handoff(db, case, case["state"], "Проверить наличие мест")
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


def test_transfer_rechecks_recipient_status_and_assignment_version(client):
    with store.connect() as db:
        case_id, cfg = arrange(db)
        assert command(db, case_id, 700, "/transfer", cfg)
        db.execute("UPDATE staff SET available=false WHERE chat IN (701,702)")
        assert command(db, case_id, 700, "/transfer 701 0", cfg)
        assert command(db, case_id, 700, "/transfer 702 9", cfg)
        case = db.execute("SELECT owner,assignment_version FROM cases").fetchone()
        assert case == {"owner": 700, "assignment_version": 0}
        rows = db.execute("SELECT args->>'text' AS text FROM outbox WHERE target=700 ORDER BY id").fetchall()
        assert any(row["text"] == "Нет доступных сотрудников." for row in rows)
        assert any("Назначение уже изменилось" in row["text"] for row in rows)


def test_booking_is_recorded_only_after_separate_confirmation_by_current_owner(client):
    chosen = {"key": "a", "title": "Nesvizh", "date": "2030-06-01"}
    with store.connect() as db:
        arrange(db, "en")
        db.execute("UPDATE cases SET state=%s", (Jsonb({"chosen": chosen}),))
    staff_update(client, 601, 700, "/book", callback=True, thread=30)
    with store.connect() as db:
        assert not db.execute("SELECT 1 FROM bookings").fetchone()
        confirm = db.execute("""
            SELECT args #>> '{reply_markup,inline_keyboard,0,0,callback_data}' AS action FROM outbox
            WHERE target=700 AND method='sendMessage' AND in_topic ORDER BY id DESC LIMIT 1
        """).fetchone()["action"]
    staff_update(client, 602, 700, "/transfer 701 0", callback=True, thread=30)
    staff_update(client, 603, 700, confirm, callback=True, thread=30)
    staff_update(client, 604, 702, confirm, callback=True, thread=32)
    staff_update(client, 605, 701, confirm, callback=True, thread=31)
    with store.connect() as db:
        assert not db.execute("SELECT 1 FROM bookings").fetchone()
    staff_update(client, 606, 701, "/book-confirm 1 0", callback=True, thread=31)
    staff_update(client, 607, 701, "/book-confirm 1 0", callback=True, thread=31)
    for seq, operation in enumerate(("/book Z-105", "/move same", "/cancel", "/number X"), 608):
        staff_update(client, seq, 701, operation, thread=31)
    with store.connect() as db:
        booking = db.execute("SELECT status,number,departure FROM bookings").fetchone()
        assert booking == {"status": "booked", "number": "", "departure": chosen}
        assert db.execute("SELECT kind,actor FROM booking_events").fetchall() == [{"kind": "book", "actor": 701}]
        assert db.execute("SELECT owner,mode FROM cases").fetchone() == {"owner": 701, "mode": "human"}
        assert not db.execute("SELECT 1 FROM messages WHERE public AND body LIKE '%Booking confirmed%'").fetchone()


def test_phone_transition_closes_waiting_once_without_confirming_booking(client):
    with store.connect() as db:
        case_id, _ = arrange(db)
        db.execute("INSERT INTO transfers(id,case_id,requested,revision) VALUES(%s,%s,'Уточнить посадку',1)",
                   (uuid4(),case_id))
        db.execute("INSERT INTO tasks(case_id,staff_id,kind) VALUES(%s,700,'reply')", (case_id,))
    staff_update(client, 7010, 701, "/phone", callback=True, thread=31)
    staff_update(client, 7011, 700, "/phone", callback=True, thread=30)
    staff_update(client, 7012, 700, "/phone", callback=True, thread=30)
    with store.connect() as db:
        assert db.execute("SELECT outcome,answered IS NOT NULL AS answered FROM transfers").fetchone() == {
            "outcome": "phone", "answered": True,
        }
        assert not db.execute("SELECT 1 FROM tasks WHERE closed IS NULL").fetchone()
        assert not db.execute("SELECT 1 FROM bookings").fetchone()
        assert db.execute("SELECT body FROM messages WHERE public").fetchall() == [{"body": "Переведено в звонок."}]


def test_private_notes_preserve_owner_and_tourist_history(client):
    with store.connect() as db:
        case_id, cfg = arrange(db)
        before = db.execute("SELECT owner,assignment_version FROM cases").fetchone()
        assert command(db, case_id, 700, "/note Посадка у гостиницы", cfg)
        assert command(db, case_id, 800, "/note Уточнила по телефону", cfg)
        for command_text in ("/ask 701 Уточните остановку", "/add Турист не должен это видеть"):
            assert command(db, case_id, 800, command_text, cfg)
        assert db.execute("SELECT owner,assignment_version FROM cases").fetchone() == before
        assert db.execute("SELECT author,public,actor FROM messages ORDER BY id").fetchall() == [
            {"author": "staff_note", "public": False, "actor": 700},
            {"author": "staff_note", "public": False, "actor": 800},
        ]
        assert not db.execute("SELECT 1 FROM outbox WHERE bot='public'").fetchone()


def test_role_filters_use_open_response_and_leave_assignment_untouched(client):
    with store.connect() as db:
        own, cfg = arrange(db)
        other, waiting = [row["id"] for row in db.execute(
            "INSERT INTO cases(lang,owner,mode) VALUES ('ru',701,'human'),('ru',NULL,'waiting') RETURNING id"
        )]
        for ident in (own, other, waiting):
            db.execute("""
                INSERT INTO transfers(id,case_id,requested,revision,due_at)
                VALUES(%s,%s,'Ожидание',1,now()-interval '1 minute')
            """, (uuid4(), ident))
        db.execute("INSERT INTO tasks(case_id,staff_id,kind) VALUES (%s,700,'reply'),(%s,701,'reply')", (own, other))
        before = db.execute("SELECT id,owner,assignment_version FROM cases ORDER BY id").fetchall()
        for chat, action, visible in ((700,"/mine",{own}), (700,"/waiting",{waiting}), (700,"/hot",{own,waiting}),
                                      (800,"/working",{own,other}), (800,"/hot",{own,other,waiting})):
            staff_navigation.list_cases(db, chat, action, "", cfg)
            result = db.execute("SELECT args->>'text' AS text FROM outbox ORDER BY id DESC LIMIT 1").fetchone()["text"]
            assert {ident for ident in (own, other, waiting) if f"№{ident} ·" in result} == visible
        assert db.execute("SELECT id,owner,assignment_version FROM cases ORDER BY id").fetchall() == before


def test_topic_replacement_starts_with_summary_and_fences_the_old_thread(client):
    base = "/internal/telegram/staff"
    with store.connect() as db:
        case_id, _ = arrange(db)
        other = store.channel_case(db, "telegram", "102", "ru")["id"]
        db.execute("INSERT INTO topics(staff_id,case_id,thread) VALUES(700,%s,44)", (other,))
        due = db.execute("""
            INSERT INTO transfers(id,case_id,requested,due_at,revision)
            VALUES(%s,%s,'Проверить остановку',now()+interval '1 hour',1) RETURNING due_at
        """, (uuid4(), case_id)).fetchone()["due_at"]
        first = routing.staff_text(db, 700, case_id, "Уже записанное уточнение")
        other_message = routing.staff_text(db, 700, other, "Независимый диалог")

    def claim(ident=None):
        result = client.post(base + "/next").json()
        if ident is not None:
            assert result["id"] == ident
        assert client.post(f"{base}/{result['id']}/begin", json={"lease": result["lease"]}).json() == {"send": True}
        return result

    sent = claim(first)
    assert sent["args"]["message_thread_id"] == 30
    assert client.post(f"{base}/{first}/fail", json={"lease": sent["lease"], "outcome": "retry"}).is_success
    neighbor = claim(other_message)
    assert neighbor["args"]["message_thread_id"] == 44
    assert client.post(f"{base}/{other_message}/ack", json={"lease": neighbor["lease"], "message_id": 440}).is_success
    with store.connect() as db:
        assert db.execute("SELECT thread FROM topics WHERE case_id=%s AND staff_id=700", (case_id,)).fetchone()["thread"] == 30
        db.execute("UPDATE outbox SET deadline=now()-interval '1 second' WHERE id=%s", (first,))
    sent = claim(first)
    failure = {"lease": sent["lease"], "outcome": "topic_gone"}
    assert client.post(f"{base}/{first}/fail", json=failure).json() == {"recorded": True}
    staff_update(client, 801, 700, "/phone 0", callback=True, thread=30)
    create = claim()
    assert create["method"] == "createForumTopic"
    receipt = {"lease": create["lease"], "thread": 93}
    for _ in range(2):
        assert client.post(f"{base}/{create['id']}/ack", json=receipt).json() == {"sent": True}
    summary = claim()
    assert summary["args"]["message_thread_id"] == 93
    assert summary["args"]["text"].startswith("Просьба: Проверить остановку")
    assert "topic_recovery" not in summary["args"]
    assert client.post(f"{base}/{summary['id']}/ack", json={"lease": summary["lease"], "message_id": 450}).is_success
    staff_update(client, 802, 700, "Посадка у вокзала", thread=93)
    with store.connect() as db:
        card = db.execute("""
            SELECT o.args FROM topics t JOIN outbox o ON t.card_outbox=o.id
            WHERE t.case_id=%s AND t.staff_id=700 AND t.thread=93
        """, (case_id,)).fetchone()["args"]
        assert any(button["callback_data"] == "/phone 0" for row in card["reply_markup"]["inline_keyboard"]
                   for button in row)
        feedback = db.execute("""
            SELECT args FROM outbox WHERE args->>'text' LIKE 'Эта тема больше не привязана%'
        """).fetchone()["args"]
        assert "message_thread_id" not in feedback
        assert db.execute("SELECT owner,assignment_version FROM cases WHERE id=%s", (case_id,)).fetchone() == {
            "owner": 700, "assignment_version": 0,
        }
        assert db.execute("SELECT due_at,outcome FROM transfers WHERE case_id=%s", (case_id,)).fetchone() == {
            "due_at": due, "outcome": None,
        }
        assert db.execute("SELECT count(*) AS n FROM messages WHERE author='staff' AND case_id=%s", (case_id,)).fetchone()["n"] == 1
        assert db.execute("SELECT count(*) AS n FROM outbox WHERE method='createForumTopic' AND case_id=%s",
                          (case_id,)).fetchone()["n"] == 1


def test_admin_can_take_reply_and_pass_to_the_next_leader(client):
    with store.connect() as db:
        case_id, _ = arrange(db)
    staff_update(client, 901, 800, "/take 0", callback=True, thread=40)
    staff_update(client, 902, 701, "/take 0", callback=True, thread=31)
    staff_update(client, 903, 800, "Публичный ответ администратора", thread=40)
    staff_update(client, 904, 800, "/transfer 701 1", callback=True, thread=40)
    staff_update(client, 905, 800, "Запоздалый ответ", thread=40)
    assert client.post("/internal/telegram/public/updates", json=update(901, 101, "Следующая просьба")).is_success
    with store.connect() as db:
        assert db.execute("SELECT owner,assignment_version FROM cases WHERE id=%s", (case_id,)).fetchone() == {
            "owner": 701, "assignment_version": 2,
        }
        assert db.execute("SELECT author,actor,public FROM messages WHERE author IN ('admin','draft') ORDER BY id").fetchall() == [
            {"author": "admin", "actor": 800, "public": True}, {"author": "draft", "actor": 800, "public": False},
        ]
        assert db.execute("SELECT target FROM outbox WHERE args->>'text'='Следующая просьба'").fetchall() == [{"target":701}]


def test_concurrent_admin_take_and_direct_transfer_change_the_owner_once(client):
    from threading import Barrier

    with store.connect() as db:
        case_id, _ = arrange(db)
    start = Barrier(2)

    def act(seq, chat, text, thread):
        start.wait(timeout=5)
        staff_update(client, seq, chat, text, callback=True, thread=thread)

    with ThreadPoolExecutor(max_workers=2) as tasks:
        staff = tasks.submit(act, 991, 700, "/transfer 701 0", 30)
        admin = tasks.submit(act, 992, 800, "/take 0", 40)
        staff.result(timeout=10)
        admin.result(timeout=10)
    with store.connect() as db:
        case = db.execute("SELECT owner,assignment_version FROM cases WHERE id=%s", (case_id,)).fetchone()
        assert case["owner"] in {701, 800} and case["assignment_version"] == 1
        notices = db.execute("SELECT body FROM messages WHERE case_id=%s AND public", (case_id,)).fetchall()
        assert len(notices) == 1 and notices[0]["body"].startswith("Разговор продолжает")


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


def test_return_to_assistant_button_confirms_in_the_owners_topic_once(client):
    with store.connect() as db:
        case_id, cfg = arrange(db)
        case = db.execute("SELECT * FROM cases WHERE id=%s", (case_id,)).fetchone()
        staff_navigation.case_card(db, case, 700, cfg)
    card = client.post("/internal/telegram/staff/next").json()
    buttons = card["args"]["reply_markup"]["inline_keyboard"]
    [action] = [button["callback_data"] for row in buttons for button in row if "Вернуть помощнику" in button["text"]]
    receipt = {"lease": card["lease"], "message_id": 501}
    assert client.post(f"/internal/telegram/staff/{card['id']}/ack", json=receipt).json() == {"sent": True}
    for _ in range(2):
        staff_update(client, 501, 700, action, callback=True, thread=30)
    with store.connect() as db:
        assert db.execute("SELECT owner,mode FROM cases").fetchone() == {"owner": None, "mode": "ai"}
        assert db.execute("""
            SELECT target,args->>'text' AS text FROM outbox WHERE bot='public'
        """).fetchall() == [{"target": 101, "text": "Подбор снова ведёт помощник."}]
        assert db.execute("""
            SELECT target,in_topic,args->>'text' AS text FROM outbox
            WHERE bot='staff' AND method='sendMessage' AND id>%s
        """, (card["id"],)).fetchall() == [{"target": 700, "in_topic": True, "text": "Диалог возвращён помощнику."}]


@pytest.mark.parametrize("fields,expected", [
    ({}, "2032-06-01"),
    ({"start_time": ""}, "2032-06-01"),
    ({"start_time": "08:45"}, "2032-06-01 08:45"),
])
def test_card_shows_only_the_published_departure_time(fields, expected):
    card = {"title": "Несвиж", "date": "2032-06-01", **fields}
    assert routing.card_text(card, "en").splitlines()[2] == f"{expected} · Fare to be confirmed"


def test_topic_summary_precedes_card_which_is_pinned_once_and_edited_in_place(client):
    with store.connect() as db:
        case_id, cfg = arrange(db)
        chosen = {"title": "Несвиж", "date": "2032-06-01", "start_time": "08:45"}
        case = db.execute("UPDATE cases SET state=%s WHERE id=%s RETURNING *",
                          (Jsonb({"chosen": chosen}), case_id)).fetchone()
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
    assert "2032-06-01 08:45" in summary["args"]["text"]
    assert summary["args"]["message_thread_id"] == 30
    acknowledge(summary, 500)
    card = next_command("sendMessage")
    assert f"№{case_id}" in card["args"]["text"]
    assert "2032-06-01 08:45" in card["args"]["text"]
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
        db.execute("UPDATE cases SET owner=NULL,mode='waiting' WHERE id=%s", (case_id,))
        version = db.execute("SELECT assignment_version FROM cases").fetchone()["assignment_version"]
        assert command(db, case_id, 701, f"/take {version}", cfg)
        assert command(db, case_id, 702, f"/take {version}", cfg)
        assert command(db, case_id, 702, "/take", cfg)
        assert db.execute("SELECT owner FROM cases").fetchone()["owner"] == 701
        assert db.execute("SELECT count(*) AS n FROM messages WHERE public").fetchone()["n"] == 1


def test_handoff_buttons_confirm_assignment_show_history_and_allow_reply(client):
    with store.connect() as db:
        case_id, _ = arrange(db)
        case = db.execute("SELECT * FROM cases WHERE id=%s", (case_id,)).fetchone()
        store.message(db, case_id, "tourist", "Есть места на этот выезд?")
        store.message(db, case_id, "tourist", "pick:old-selection")
        routing.handoff(db, case, case["state"], "Уточнить выезд")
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
