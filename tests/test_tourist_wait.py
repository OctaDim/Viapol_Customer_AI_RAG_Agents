"""R23, R24 and AE175. Silence is scoped to a delivered, unanswered question."""
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from itertools import product

from fastapi.testclient import TestClient
from psycopg.types.json import Jsonb

from services.api.viapol import admin_settings, delivery, ingress, jobs, routing, store
from services.api.viapol.app import app
from tests.test_telegram_isolation import client as client  # noqa: PLC0414
from tests.test_telegram_isolation import update

QUESTION = "Подскажите удобную дату поездки."
PHONE = "+375 " + "00 " * 4 + "00"
LOGIN = "synthetic_traveller"


def settings(db, minutes=60, phone=True, login=True):
    cfg = store.config(db)
    cfg["handoff"].update(tourist_inactivity_minutes=minutes, inactivity_allow_phone=phone,
                          inactivity_allow_telegram_username=login)
    cfg["team"]["administrator_telegram_ids"] = [804]
    db.execute("UPDATE settings SET value=%s", (Jsonb(cfg),))
    store.sync_staff(db, cfg)
    return cfg


def ask(db, number, cfg, *, phone=False, login=False, question=True, delivered=True):
    event = update(number, number, "Нас четверо")
    event["message"]["from"]["first_name"] = "Synthetic"
    if login:
        event["message"]["from"]["username"] = LOGIN
    assert ingress.accept(db, "public", event)
    case = store.channel_case(db, "telegram", str(number), "ru")
    incoming = db.execute("UPDATE inbox SET done=true WHERE case_id=%s RETURNING event", (case["id"],)).fetchone()
    reply = QUESTION if question else "В программе есть экскурсия «Что такое ремесло?»."
    profile = {"phone": PHONE} if phone else {}
    turn = {"reply": reply, "profile": profile, "asks_tourist": question, "substantive": False}
    ident = routing.publish_turn(db, case, "Нас четверо", cfg, turn,
                                 message_id=incoming["event"]["public_input_id"])
    if delivered:
        delivery.record_public_delivery(db, ident, db.execute("SELECT now() AS t").fetchone()["t"])
    return case["id"], ident


def due(db, case):
    return db.execute("SELECT inactivity_due_at FROM cases WHERE id=%s", (case,)).fetchone()["inactivity_due_at"]


def test_switches_and_current_contact_at_exact_boundary(client):
    with store.connect() as db:
        now = db.execute("SELECT now() AS t").fetchone()["t"]
        for index, (minutes, allow_phone, allow_login) in enumerate(product([5, 60], [False, True], [False, True])):
            cfg = settings(db, minutes, allow_phone, allow_login)
            expected = set()
            cases = []
            for offset, (phone, login) in enumerate(product([False, True], repeat=2)):
                case, _ = ask(db, 1000 + index * 10 + offset, cfg, phone=phone, login=login)
                cases.append(case)
                if phone and allow_phone or login and allow_login:
                    expected.add(case)
                assert due(db, case) == now + timedelta(minutes=minutes)
            db.execute("UPDATE cases SET inactivity_due_at=now()+interval '1 second' WHERE id=ANY(%s)", (cases,))
            assert jobs.run(db, "inactivity") == 0
            db.execute("UPDATE cases SET inactivity_due_at=now() WHERE id=ANY(%s)", (cases,))
            assert jobs.run(db, "inactivity") == len(expected)
            assert jobs.run(db, "inactivity") == 0
            rows = db.execute("SELECT * FROM transfers WHERE case_id=ANY(%s)", (cases,)).fetchall()
            assert {row["case_id"] for row in rows} == expected
            for row in rows:
                assert QUESTION in row["requested"]
                body = db.execute("SELECT args->>'text' AS body FROM outbox WHERE transfer=%s",
                                  (row["id"],)).fetchone()["body"]
                assert QUESTION in body
                assert (allow_phone and PHONE in body) or (allow_login and "@" + LOGIN in body)
                assert allow_phone or PHONE not in body
                assert allow_login or LOGIN not in body
                assert row["answered"] is None
            db.execute("UPDATE cases SET mode='closed' WHERE id=ANY(%s)", (cases,))


def test_deadline_needs_delivery_and_is_bound_to_question(client):
    with store.connect() as db:
        cfg = settings(db)
        case, _ = ask(db, 601, cfg, phone=True, question=False)
        assert due(db, case) is None
        case, ident = ask(db, 602, cfg, phone=True, delivered=False)
        assert due(db, case) is None
        sent = db.execute("SELECT now()+interval '5 minutes' AS t").fetchone()["t"]
        settings(db, 5)
        delivery.record_public_delivery(db, ident, sent)
        delivery.record_public_delivery(db, ident, sent + timedelta(hours=1))
        assert due(db, case) == sent + timedelta(minutes=60)
        current = store.channel_case(db, "telegram", "602", "ru")
        routing.public(db, current, "system", "Статус")
        routing.public(db, current, "ai", "Дополнение")
        assert due(db, case) == sent + timedelta(minutes=60)
        routing.publish_turn(db, current, "Ответ", cfg, {"profile": current["state"], "reply": "Всё включено."})
        delivery.record_public_delivery(db, ident, sent)
        assert due(db, case) is None


def test_removal_foreign_contact_and_accepted_input_prevent_transfer(client):
    with store.connect() as db:
        cfg = settings(db)
        removed, _ = ask(db, 603, cfg, phone=True)
        foreign, _ = ask(db, 604, cfg, login=True)
        queued, ident = ask(db, 605, cfg, phone=True)
        db.execute("UPDATE cases SET inactivity_due_at=now()-interval '1 hour'")
        db.execute("UPDATE cases SET state=state-'phone' WHERE id=%s", (removed,))
        db.execute("UPDATE inbox SET event=jsonb_set(event,'{message,from,id}','999') WHERE case_id=%s", (foreign,))
        assert ingress.accept(db, "public", update(606, 605, "В мае"))
        delivery.record_public_delivery(db, ident, db.execute("SELECT now() AS t").fetchone()["t"])
        assert due(db, queued) is None
        assert jobs.run(db, "inactivity") == 0
        assert db.execute("SELECT count(*) AS n FROM transfers").fetchone()["n"] == 0


def test_concurrent_workers_start_one_transfer_and_late_input_keeps_case(client):
    with store.connect() as db:
        case, _ = ask(db, 607, settings(db), login=True)
        db.execute("UPDATE cases SET inactivity_due_at=now()")

    def fire(_):
        with store.connect() as db:
            return jobs.run(db, "inactivity")

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(fire, [1, 2])) == [0, 1]
    with store.connect() as db:
        assert ingress.accept(db, "public", update(608, 607, "В июле"))
        assert db.execute("SELECT case_id FROM inbox WHERE seq='608'").fetchone()["case_id"] == case
        assert jobs.run(db, "inactivity") == 0
        assert db.execute("SELECT case_id FROM transfers").fetchall() == [{"case_id": case}]
        assert not db.execute("SELECT FROM deliveries").fetchone()


def test_upgrade_preserves_configured_wait(client):
    with store.connect() as db:
        old = store.config(db)
        old["handoff"]["tourist_inactivity_minutes"] = 17
        for key in ("inactivity_allow_phone", "inactivity_allow_telegram_username"):
            old["handoff"].pop(key, None)
        db.execute("UPDATE settings SET value=%s", (Jsonb(old),))
    with TestClient(app), store.connect() as db:
        cfg = store.config(db)
        assert cfg["handoff"]["tourist_inactivity_minutes"] == 17
        assert cfg["handoff"]["inactivity_allow_phone"] is True
        assert cfg["handoff"]["inactivity_allow_telegram_username"] is True
        for key, value in [("tourist_inactivity_minutes", 0), ("inactivity_allow_phone", 1),
                           ("inactivity_allow_telegram_username", "yes")]:
            _, errors = admin_settings.validate({"handoff": {key: value}}, cfg, replace=False)
            assert any(row["key"] == "handoff." + key for row in errors)


def test_claimed_message_beats_job_and_replacement_question_gets_own_timer(client):
    with store.connect() as db:
        cfg = settings(db)
        case, _ = ask(db, 610, cfg, login=True)
        db.execute("UPDATE cases SET inactivity_due_at=now()")
    with store.connect() as db, ThreadPoolExecutor(max_workers=1) as pool:
        assert ingress.accept(db, "public", update(611, 610, "В июне"))

        def fire():
            with store.connect() as worker:
                return jobs.run(worker, "inactivity")

        assert pool.submit(fire).result(timeout=4) == 0
    with store.connect() as db:
        assert jobs.run(db, "inactivity") == 0
        assert due(db, case) is None
        current = store.channel_case(db, "telegram", "610", "ru")
        reply = routing.publish_turn(db, current, "В июне", cfg, {
            "profile": current["state"], "reply": "Сколько взрослых?", "asks_tourist": True,
        })
        delivery.record_public_delivery(db, reply, db.execute("SELECT now() AS t").fetchone()["t"])
        db.execute("UPDATE cases SET inactivity_due_at=now()")
        # The most recent private sender has removed the username.
        assert jobs.run(db, "inactivity") == 0


def test_legacy_deadline_needs_a_matching_question_and_inactive_cases_are_excluded(client):
    with store.connect() as db:
        settings(db, minutes=5)
        for i, (text, pending) in enumerate([("Обычный ответ", {}), ("Ответ", {"question": QUESTION}),
                                             (QUESTION, {"question": QUESTION})]):
            case = store.channel_case(db, "telegram", str(620+i), "ru")
            db.execute("""
                UPDATE cases SET state=%s,last_tourist=now()-interval '1 day',inactivity_due_at=now()
                WHERE id=%s
            """, (Jsonb({"phone": PHONE, "pending_clarification": pending}), case["id"]))
            store.message(db, case["id"], "ai", text, primary_answer=True)
        db.execute("UPDATE cases SET last_tourist=now()-interval '400 days' WHERE id=%s", (case["id"],))
        assert jobs.run(db, "inactivity") == 0


def test_transfer_outside_hours_and_late_change_use_same_topic(client, monkeypatch):
    from datetime import datetime

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.fromisoformat("2027-01-10T23:55:00+03:00").astimezone(tz)

    monkeypatch.setattr(routing, "datetime", Clock)
    with store.connect() as db:
        cfg = settings(db, 5)
        ident, _ = ask(db, 630, cfg, phone=True)
        db.execute("UPDATE cases SET inactivity_due_at=now()")
        assert jobs.run(db, "inactivity") == 1
        first = db.execute("SELECT * FROM transfers").fetchone()
        assert first["deadline_basis"] == "opening"
        assert first["due_at"] == datetime.fromisoformat("2027-01-11T10:00:00+03:00")
        assert first["answered"] is None
        assert ingress.accept(db, "public", update(631, 630, "Нас пятеро"))
        current = store.channel_case(db, "telegram", "630", "ru")
        assert current["mode"] == "waiting" and current["owner"] is None
        routing.publish_turn(db, current, "Нас пятеро", cfg,
                             {"profile": current["state"] | {"people": 5}, "reply": "Учту пятерых."})
        assert db.execute("SELECT * FROM transfers").fetchall() == [first]
        assert db.execute("SELECT count(*) AS n FROM topics WHERE case_id=%s", (ident,)).fetchone()["n"] == 1
        assert db.execute("""
            SELECT FROM outbox WHERE case_id=%s AND bot='staff'
                AND args->>'text' LIKE 'Уточнение туриста%%Участники: 5%%'
        """, (ident,)).fetchone() is not None


def test_web_publishes_a_question_before_waiting_and_a_direct_request_skips_filter(client):
    from tests.test_dialogue_graph import channel_session

    with store.connect() as db:
        settings(db, 5, False, False)
    for channel in ("widget", "pwa"):
        case, send = channel_session(client, channel, "ru")
        send(1, "/manual")
        with store.connect() as db:
            answer = db.execute("""
                SELECT created_at FROM messages WHERE case_id=%s AND primary_answer ORDER BY id DESC LIMIT 1
            """, (case,)).fetchone()
            assert due(db, case) == answer["created_at"] + timedelta(minutes=5)
        send(2, "/staff")
        with store.connect() as db:
            assert due(db, case) is None
            assert db.execute("SELECT count(*) AS n FROM transfers WHERE case_id=%s", (case,)).fetchone()["n"] == 1


def test_legacy_parser_cannot_promote_a_third_party_number_to_callback_contact():
    from services.api.viapol import dialogue

    result = dialogue.understand({"text": "Телефон музея " + PHONE, "profile": {}, "lang": "ru"})
    assert "phone" not in result["profile"]


def test_replacement_wait_uses_its_own_receipt_across_midnight(client):
    from datetime import datetime

    for uid, zone in ((651, "UTC"), (652, "Europe/Minsk")):
        with store.connect() as db:
            db.execute("SELECT set_config('TimeZone',%s,true)", (zone,))
            cfg = settings(db, 5)
            case, first = ask(db, uid, cfg, login=True)
            assert ingress.accept(db, "public", update(uid + 20, uid, "На майские"))
            current = store.channel_case(db, "telegram", str(uid), "ru")
            replacement = routing.publish_turn(db, current, "На майские", cfg, {
                "profile": current["state"], "reply": "Уточните число участников.", "asks_tourist": True,
            })
            sent = datetime.fromisoformat("2027-01-10T20:59:30+00:00")
            delivery.record_public_delivery(db, first, sent)
            assert due(db, case) is None
            delivery.record_public_delivery(db, replacement, sent)
            assert due(db, case) == datetime.fromisoformat("2027-01-11T00:04:30+03:00")
            delivery.record_public_delivery(db, first, sent + timedelta(hours=1))
            assert due(db, case) == sent + timedelta(minutes=5)


def test_unbound_input_behind_navigation_defers_decision_until_routing(client):
    with store.connect() as db:
        case, _ = ask(db, 670, settings(db), phone=True)
        db.execute("UPDATE cases SET inactivity_due_at=now()")
        assert ingress.accept(db, "public", update(671, 670, "/cases"))
        assert ingress.accept(db, "public", update(672, 670, "Суббота подходит"))
        assert db.execute("SELECT case_id FROM inbox WHERE seq='672'").fetchone()["case_id"] is None
        assert jobs.run(db, "inactivity") == 0
        assert due(db, case) is not None
        db.execute("UPDATE inbox SET done=true WHERE seq='671'")
        ingress.bind_tourist_turn(db, "672", update(672, 670, "Суббота подходит"), "670")
        assert due(db, case) is None
        assert jobs.run(db, "inactivity") == 0
