"""AE188. A pinned staff card follows the case across repeated handoffs."""
from psycopg.types.json import Jsonb

from services.api.viapol import availability, routing, staff_navigation, store, team
from tests.test_staff_workflow import arrange, command
from tests.test_telegram_isolation import client as client  # noqa: PLC0414


def current(db, ident):
    return db.execute("SELECT * FROM cases WHERE id=%s FOR UPDATE", (ident,)).fetchone()


def pinned(db):
    ident, cfg = arrange(db)
    db.execute("UPDATE cases SET owner=NULL, mode='ai' WHERE id=%s", (ident,))
    for chat in (700, 701, 800):
        payload = staff_navigation.card_payload(db, current(db, ident), chat, cfg)
        db.execute("UPDATE topics SET card_message=staff_id+100,card_payload=%s WHERE staff_id=%s",
                   (Jsonb(payload), chat))
    return ident, cfg


def topics(db):
    return {r["staff_id"]: r for r in db.execute("SELECT * FROM topics WHERE card_message IS NOT NULL")}


def actions(topic):
    return {button["callback_data"] for line in topic["card_payload"]["reply_markup"]["inline_keyboard"]
            for button in line}


def test_three_handoffs_refresh_every_recipient_without_reopening(client):
    with store.connect() as db:
        ident, cfg = pinned(db)
        for i in range(3):
            case = current(db, ident)
            routing.handoff(db, case, case["state"], "Нужен сотрудник")
            case = current(db, ident)
            take = f"/take {case['assignment_version']}"
            assert all(take in actions(row) for row in topics(db).values())
            assert command(db, ident, 700, take, cfg)
            assert command(db, ident, 701, take, cfg)
            assigned = current(db, ident)
            assert assigned["owner"] == 700
            cards = topics(db)
            assert f"/ai {assigned['assignment_version']}" in actions(cards[700])
            assert not any(key.startswith("/take") for key in actions(cards[701]))
            assert f"/take {assigned['assignment_version']}" in actions(cards[800])
            assert command(db, ident, 700, f"/ai {assigned['assignment_version']}", cfg)
            for chat, row in topics(db).items():
                assert row["card_message"] == chat + 100
                assert "Отвечает помощник" in row["card_payload"]["text"]
            assert db.execute("SELECT count(*) n FROM transfers").fetchone()["n"] == i + 1
        assert not db.execute("SELECT 1 FROM outbox WHERE method='createForumTopic'").fetchone()


def test_pause_removes_take_and_old_callback_cannot_acquire(client, monkeypatch):

    monkeypatch.setattr(availability, "check_opening", lambda _, now: now)
    with store.connect() as db:
        ident, cfg = pinned(db)
        routing.handoff(db, current(db, ident), {}, "Консультация")
        case = current(db, ident)
        version = f"/take {case['assignment_version']}"
        staff_navigation.refresh_cards(db, ident, [700], cfg)
        assert version in actions(topics(db)[700])
        assert availability.change_availability(db, cfg, 700, "/break", True)
        assert command(db, ident, 700, version, cfg)
        assert current(db, ident)["owner"] is None
        assert version not in actions(topics(db)[700])
        assert version in actions(topics(db)[800])
        assert availability.change_availability(db, cfg, 700, "/resume", True)
        assert version in actions(topics(db)[700])


def test_delayed_card_edit_does_not_replace_current_actions(client):
    with store.connect() as db:
        ident, cfg = pinned(db)
        db.execute("UPDATE cases SET mode='waiting',assignment_version=assignment_version+1 WHERE id=%s", (ident,))
        staff_navigation.refresh_cards(db, ident, [700], cfg)
    cmd = client.post("/internal/telegram/staff/next").json()
    assert cmd["method"] == "editMessageText"
    with store.connect() as db:
        team.assign(db, current(db, ident), 701, cfg)
    path = f"/internal/telegram/staff/{cmd['id']}/begin"
    assert client.post(path, json={"lease": cmd["lease"]}).json() == {"send": False}


def test_customer_changes_and_booking_refresh_cards_atomically(client):
    with store.connect() as db:
        ident, cfg = pinned(db)
        profile = {"people": 5, "chosen": {"title": "Мир", "date": "2032-04-01"}}
        routing.publish_turn(db, current(db, ident), "Нас пятеро", cfg, {"profile": profile, "reply": "Учту."})
        assert "5" in topics(db)[800]["card_payload"]["text"]
        team.assign(db, current(db, ident), 700, cfg)
        case = current(db, ident)
        code = f"{case['assignment_version']} {case['selection_version']}"
        assert "/book " + code in actions(topics(db)[700])
        command(db, ident, 700, "/book-confirm " + code, cfg)
        assert all("Бронь оформлена" in row["card_payload"]["text"] for row in topics(db).values())
        assert "/book " + code not in actions(topics(db)[700])


def test_delivery_rechecks_shift_after_lease_and_updates_pending_card(client):
    with store.connect() as db:
        ident, cfg = arrange(db)
        db.execute("UPDATE cases SET owner=NULL,mode='waiting' WHERE id=%s", (ident,))
        staff_navigation.case_card(db, current(db, ident), 700, cfg)
    base = "/internal/telegram/staff"
    first = client.post(base + "/next").json()
    assert "Взять диалог" in str(first["args"])
    with store.connect() as db:
        db.execute("UPDATE staff SET available=false WHERE chat=700")
    assert client.post(f"{base}/{first['id']}/begin", json={"lease": first["lease"]}).json() == {"send": False}
    revised = client.post(base + "/next").json()
    assert "Взять диалог" not in str(revised["args"]) and revised["method"] == "sendMessage"
    assert "staff_card" not in revised["args"]


def test_uncertain_card_creation_waits_for_receipt_instead_of_duplicate(client):
    with store.connect() as db:
        ident, cfg = arrange(db)
        staff_navigation.case_card(db, current(db, ident), 700, cfg)
    base = "/internal/telegram/staff"
    first = client.post(base + "/next").json()
    path = f"{base}/{first['id']}"
    lease = {"lease": first["lease"]}
    assert client.post(path + "/begin", json=lease).json()["send"]
    assert client.post(path + "/fail", json=lease | {"outcome": "unknown"}).json()["recorded"]
    with store.connect() as db:
        db.execute("UPDATE outbox SET deadline=now()-interval '1 minute'")
        staff_navigation.refresh_cards(db, ident, [700], cfg)
    assert client.post(base + "/next").json() == {}
    for _ in range(2):
        assert client.post(path + "/ack", json=lease | {"message_id": 555}).json() == {"sent": True}
    with store.connect() as db:
        assert topics(db)[700]["card_message"] == 555
        assert db.execute("SELECT count(*) n FROM outbox WHERE method='pinChatMessage'").fetchone()["n"] == 1


def test_repeat_handoff_does_not_broadcast_new_request_to_staff_on_break(client):
    with store.connect() as db:
        ident, _ = pinned(db)
        db.execute("UPDATE staff SET available=false WHERE chat=700")
        store.message(db, ident, "tourist", "Уточнить детское кресло")
        routing.handoff(db, current(db, ident), {}, "Уточнить детское кресло")
        cards = topics(db)
        assert "детское кресло" in cards[701]["card_payload"]["text"]
        assert "детское кресло" not in cards[700]["card_payload"]["text"]
        assert not db.execute("""
            SELECT 1 FROM outbox WHERE target=700 AND args->>'text' LIKE '%%детское кресло%%'
        """).fetchone()
