"""Feedback on the original channel even when the assistant is silent."""
import pytest

from services.api.viapol import catalog_progress, ingress, routing, store
from tests.test_case_context import incoming
from tests.test_catalog_progress import resolve_telegram, telegram_command
from tests.test_staff_workflow import arrange
from tests.test_telegram_isolation import client as client  # noqa: PLC0414
from tests.test_telegram_isolation import update
from tests.test_web_journey import new_session


def accept_staff(client, outcome=None):
    command = client.post("/internal/telegram/staff/next").json()
    assert command["args"]["text"] in {"Добрый день", "Hello"}
    assert "forwarded_input" not in command["args"]
    path = f"/internal/telegram/staff/{command['id']}"
    lease = {"lease": command["lease"]}
    assert client.post(path + "/begin", json=lease).json()["send"]
    if outcome:
        assert client.post(path + "/fail", json=lease | {"outcome": outcome}).is_success
    else:
        assert client.post(path + "/ack", json=lease | {"message_id": 101}).is_success
    return path, lease


@pytest.mark.parametrize("lang", ["ru", "en"])
@pytest.mark.parametrize("outcome", [None, "unknown", "retry"])
def test_owner_greeting_and_private_receipt(client, lang, outcome):
    with store.connect() as db:
        case, _ = arrange(db, lang)
    api = "/internal/telegram/public/updates"
    client.post(api, json=update(1, 101, "/start"))
    start = telegram_command(client)
    assert ("сотрудник" if lang == "ru" else "staff") in start["args"]["text"].lower()
    resolve_telegram(client, start)
    data = update(2, 101, "Добрый день" if lang == "ru" else "Hello")
    client.post(api, json=data)
    client.post(api, json=data)
    status = telegram_command(client)
    assert status["method"] == "sendMessage"
    assert ("Передаю" if lang == "ru" else "Forwarding") in status["args"]["text"]
    resolve_telegram(client, status, message_id=81)
    path, lease = accept_staff(client, outcome)
    result = telegram_command(client)
    assert result["method"] == "editMessageText"
    assert result["args"]["message_id"] == 81
    success = "отправлено" if lang == "ru" else "sent to"
    assert (success in result["args"]["text"].lower()) == (not outcome)
    resolve_telegram(client, result)
    assert not telegram_command(client)
    if outcome == "unknown":
        assert client.post(path + "/ack", json=lease | {"message_id": 101}).is_success
        confirmed = telegram_command(client)
        assert success in confirmed["args"]["text"].lower()
        resolve_telegram(client, confirmed)
    with store.connect() as db:
        assert db.execute("SELECT mode,owner FROM cases WHERE id=%s", (case,)).fetchone() == {
            "mode": "human", "owner": 700}
        assert db.execute("SELECT count(*) AS n FROM transfers").fetchone()["n"] == 0
        assert db.execute("SELECT author FROM messages WHERE public").fetchall() == [{"author": "tourist"}]


@pytest.mark.parametrize("outcome", [None, "message_gone", "unknown"])
def test_replace_plain_answer_or_recover_without_duplicate(client, outcome):
    turn = incoming()
    with store.connect() as db:
        case = db.execute("SELECT * FROM cases WHERE id=%s", (turn["case_id"],)).fetchone()
        catalog_progress.report(db, case, turn, "searching")
    resolve_telegram(client, telegram_command(client), message_id=55)
    with store.connect() as db:
        answer = routing.public(db, case, "ai", "Какой день вам удобен?")
        catalog_progress.replace_answer(db, turn, answer)
        ingress.complete(db, turn)
    edit = telegram_command(client)
    assert edit["method"] == "editMessageText"
    assert edit["args"] == {"chat_id": 51, "message_id": 55, "text": "Какой день вам удобен?"}
    resolve_telegram(client, edit, outcome=outcome)
    if outcome == "message_gone":
        result = telegram_command(client)
        assert result["method"] == "sendMessage"
        assert result["args"] == {"chat_id": 51, "text": "Какой день вам удобен?"}
        resolve_telegram(client, result)
    assert not telegram_command(client)


@pytest.mark.parametrize("channel", ["pwa", "widget"])
def test_web_forwarding_tracks_actual_staff_receipt(client, channel):
    with store.connect() as db:
        arrange(db)
    case, headers = new_session(client, channel, "en")
    with store.connect() as db:
        db.execute("UPDATE cases SET owner=700,mode='human' WHERE id=%s", (case,))
        db.execute("INSERT INTO topics(staff_id,case_id,thread) VALUES (700,%s,410)", (case,))
    client.post("/v1/messages", headers=headers, json={"lang": "en", "text": "Hello", "case": case,
                                                       "operation": "e82116ff-33ee-44df-9ae3-1b5fb700e400"})

    def phase():
        return client.get("/v1/history", headers=headers).json()["progress"]["phase"]
    assert phase() == "forwarding"
    accept_staff(client)
    assert phase() == "forwarded"
    with store.connect() as db:
        row = db.execute("SELECT * FROM cases WHERE id=%s", (case,)).fetchone()
        routing.public(db, row, "staff", "Good afternoon!")
    assert phase() == "idle"


def test_pending_private_note_upgrade_preserves_existing_topics(client, monkeypatch):
    from services.api.viapol import migrate
    from tests.test_web_journey import legacy_schema

    with legacy_schema(monkeypatch, "0026_published_departure_context"):
        store_config = store.initial_settings()
        from psycopg.types.json import Jsonb
        with store.connect() as db:
            db.execute("INSERT INTO settings(value) VALUES (%s)", (Jsonb(store_config),))
            case, _ = arrange(db)
        with monkeypatch.context() as env:
            upgrade = migrate.upgrade

            def abort(connection):
                upgrade(connection)
                raise RuntimeError("interruption")

            env.setattr(migrate, "upgrade", abort)
            with pytest.raises(RuntimeError, match="interruption"):
                store.setup()
        with store.connect() as db:
            assert migrate.revisions(db) == ["0026_published_departure_context"]
            assert "awaiting_note" not in db.execute("SELECT * FROM topics LIMIT 1").fetchone()
        store.setup()
        with store.connect() as db:
            assert migrate.revisions(db) == ["0027_private_note"]
            assert db.execute("SELECT thread,awaiting_note FROM topics WHERE case_id=%s AND staff_id=700",
                              (case,)).fetchone() == {"thread": 30, "awaiting_note": False}
            db.execute("UPDATE topics SET awaiting_note=true WHERE case_id=%s AND staff_id=700", (case,))
        store.setup()
        with store.connect() as db:
            assert db.execute("SELECT thread FROM topics WHERE awaiting_note").fetchall() == [{"thread": 30}]


def test_next_input_is_visible_before_queue_is_released(client):
    active = incoming()
    with store.connect() as db:
        ingress.accept(db, "public", update(2, 51, "Ещё один вопрос"))
    waiting = telegram_command(client)
    assert "очеред" in waiting["args"]["text"]
    resolve_telegram(client, waiting, message_id=301)
    with store.connect() as db:
        ingress.complete(db, active)
    second = ingress.claim("public")
    with store.connect() as db:
        case = db.execute("SELECT * FROM cases WHERE id=%s", (second["case_id"],)).fetchone()
        catalog_progress.report(db, case, second, "searching")
    changed = telegram_command(client)
    assert changed["method"] == "editMessageText" and changed["args"]["message_id"] == 301
    resolve_telegram(client, changed)
    with store.connect() as db:
        answer = routing.public(db, case, "ai", "Уточните пожелания")
        catalog_progress.replace_answer(db, second, answer)
        ingress.complete(db, second)
    result = telegram_command(client)
    assert result["method"] == "editMessageText" and result["args"]["message_id"] == 301
    assert result["args"]["text"] == "Уточните пожелания"
    resolve_telegram(client, result)
    assert not telegram_command(client)


@pytest.mark.parametrize("late", [False, True])
def test_staff_answer_retires_pending_forward_even_after_late_receipt(client, late):
    with store.connect() as db:
        case, _ = arrange(db)
    client.post("/internal/telegram/public/updates", json=update(1, 101, "Добрый день"))
    status = telegram_command(client)
    path = f"/internal/telegram/public/{status['id']}"
    body = {"lease": status["lease"], "message_id": 91}
    assert client.post(path + "/begin", json=body).json()["send"]
    if not late:
        assert client.post(path + "/ack", json=body).is_success
    with store.connect() as db:
        row = db.execute("SELECT * FROM cases WHERE id=%s", (case,)).fetchone()
        routing.public(db, row, "staff", "Добрый день!")
    if late:
        assert client.post(path + "/ack", json=body).is_success
    methods = []
    for _ in range(2):
        command = telegram_command(client)
        methods.append(command["method"])
        if command["method"] == "deleteMessage":
            assert command["args"]["message_id"] == 91
        else:
            assert command["args"]["text"] == "Добрый день!"
        resolve_telegram(client, command)
    assert sorted(methods) == ["deleteMessage", "sendMessage"]
    accept_staff(client)
    assert not telegram_command(client)


@pytest.mark.parametrize("change", ["revoked", "reassigned"])
def test_no_forward_to_former_recipient(client, change):
    with store.connect() as db:
        case, _ = arrange(db)
    client.post("/internal/telegram/public/updates", json=update(1, 101, "Добрый день"))
    command = client.post("/internal/telegram/staff/next").json()
    with store.connect() as db:
        if change == "revoked":
            db.execute("""UPDATE settings SET value=jsonb_set(value,'{staff,telegram_ids}','[]')""")
        else:
            db.execute("UPDATE cases SET owner=701 WHERE id=%s", (case,))
    path = f"/internal/telegram/staff/{command['id']}/begin"
    assert client.post(path, json={"lease": command["lease"]}).json() == {"send": False}
