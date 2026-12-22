"""Exercise case-scoped input, topic ordering and restart on an isolated PostgreSQL."""
import json
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from threading import Event
from unittest.mock import patch
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from services.api.viapol import store
from services.api.viapol.app import app


@pytest.fixture
def client(monkeypatch):
    dsn = os.environ.get("VIAPOL_TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("Provide an isolated VIAPOL_TEST_DATABASE_URL")
    monkeypatch.setenv("VIAPOL_DATABASE_URL", dsn)
    monkeypatch.setenv("VIAPOL_PUBLIC_SERVICE_TOKEN", "test-public")
    monkeypatch.setenv("VIAPOL_STAFF_SERVICE_TOKEN", "test-staff")
    schema = "test_" + uuid4().hex
    with store.connect() as db:
        db.execute("CREATE SCHEMA " + schema)
    with monkeypatch.context() as local:
        local.setenv("PGOPTIONS", "-c search_path=" + schema)
        class BotClient(TestClient):
            def post(self, url, **kwargs):
                if url.startswith("/internal/telegram/"):
                    role = url.split("/")[3]
                    kwargs.setdefault("headers", {"Authorization": "Bearer test-" + role})
                return super().post(url, **kwargs)
        with BotClient(app) as api:
            yield api
    with store.connect() as db:
        db.execute("DROP SCHEMA " + schema + " CASCADE")


def update(seq, chat, text):
    return {"update_id": seq, "message": {"chat": {"type": "private", "id": chat},
            "from": {"id": chat}, "text": text}}


def mock_model(monkeypatch, respond):
    import asyncio

    from services.api.viapol import dialogue

    async def invoke(settings, role, instruction, content, *, report=None):
        options = {"report": report} if report else {}
        return await asyncio.to_thread(respond, settings, role, instruction, content, **options)

    monkeypatch.setattr(dialogue, "_call_model_async", invoke)


def fake_telegram_model(monkeypatch, responses):
    from psycopg.types.json import Jsonb

    from services.api.viapol import privacy

    with store.connect() as db:
        cfg = store.config(db)
        cfg["models"]["controller"]["name"] = "privacy"
        cfg["models"]["primary"] = {"name": "model", "url": "http://model.invalid/v1"}
        db.execute("UPDATE settings SET value=%s", (Jsonb(cfg),))
    monkeypatch.setattr(privacy, "entity_spans", lambda *args: [])

    def call_model(settings, role, instruction, content):
        if role == "controller":
            return "SAFE"
        payload = json.loads(content)
        response = responses[payload["fragments"][0]]
        return json.dumps(response(payload) if callable(response) else response)

    mock_model(monkeypatch, call_model)


def test_webhook_authenticates_role_and_reuses_the_durable_inbox(client):
    from psycopg.types.json import Jsonb

    bots = {"public": "tourist", "staff": "staff"}
    with store.connect() as db:
        settings = store.config(db)
        for bot, role in bots.items():
            settings["telegram_ingress"][role] = {
                "mode": "webhook", "webhook_url": f"https://example.test/telegram/webhook/{bot}",
            }
        db.execute("UPDATE settings SET value=%s", (Jsonb(settings),))

    def control(bot):
        return client.get(f"/internal/transport/{bot}",
                          headers={"Authorization": "Bearer test-" + bot}).json()["webhook"]

    public = control("public")
    staff = control("staff")
    header = "X-Telegram-Bot-Api-Secret-Token"
    event = update(501, 19, "Help me choose a tour")
    assert public["secret"] != staff["secret"]
    endpoint = "/telegram/webhook/public"
    assert client.post(endpoint, json=event, headers={header: staff["secret"]}).status_code == 403
    assert client.post(endpoint, json=event).status_code == 403
    for malformed in ({}, event | {"update_id": "501"}, event | {"message": []}):
        assert client.post(endpoint, json=malformed, headers={header: public["secret"]}).status_code == 422
        assert client.post("/internal/telegram/public/updates", json=malformed).status_code == 422
    with store.connect() as db:
        assert db.execute("SELECT 1 FROM inbox WHERE bot='public'").fetchone() is None

    registered = client.post("/internal/telegram/public/webhook-state",
                             json={"action": "registered", "url": public["target"]})
    assert registered.status_code == 200
    assert control("public")["active"] == public["target"]
    assert control("staff")["active"] == ""
    assert client.post(endpoint, json=event, headers={header: public["secret"]}).json() == {"stored":True}
    assert client.post("/internal/telegram/public/updates", json=event).json() == {"stored":True}
    with store.connect() as db:
        records = db.execute("SELECT seq,done FROM inbox WHERE bot='public'").fetchall()
        assert records == [{"seq": "501", "done": True}]


def test_only_the_unavailable_webhook_falls_back_and_requires_an_explicit_return(client):
    from psycopg.types.json import Jsonb

    directions = {"public": "tourist", "staff": "staff"}
    urls = {bot: f"https://example.test/telegram/webhook/{bot}" for bot in directions}
    with store.connect() as db:
        cfg = store.config(db)
        for bot, role in directions.items():
            cfg["telegram_ingress"][role] = {"mode": "webhook", "webhook_url": urls[bot]}
        db.execute("UPDATE settings SET value=%s", (Jsonb(cfg),))

    def control(bot):
        return client.get(f"/internal/transport/{bot}",
                          headers={"Authorization": "Bearer test-" + bot}).json()["webhook"]

    def post(bot, action, **detail):
        result = client.post(f"/internal/telegram/{bot}/webhook-state",
                             json={"action": action, "url": urls[bot], **detail})
        assert result.status_code == 200, result.text

    for bot in directions:
        assert not control(bot)["active"]
        post(bot, "registered")
    start = int(datetime.now(UTC).timestamp())
    with store.connect() as db:
        db.execute("UPDATE telegram_receivers SET last_error_at=%s", (start - 1000,))
    post("public", "observed", last_error=start - 900, pending=2)
    post("public", "observed", last_error=start - 599, pending=0)
    assert not control("public")["fallback"]
    post("public", "observed", last_error=start - 500, pending=3)
    post("public", "observed", last_error=start - 201, pending=3)
    assert not control("public")["fallback"]
    post("public", "observed", last_error=start - 200, pending=2)
    assert control("public")["fallback"]
    post("public", "fallback")
    assert control("public")["target"] == control("public")["active"] == ""
    assert control("staff")["target"] == control("staff")["active"] == urls["staff"]
    with store.connect() as db:
        cfg = store.config(db)
        assert cfg["telegram_ingress"]["tourist"] == {"mode": "long_polling", "webhook_url": urls["public"]}
        assert db.execute("SELECT reason FROM telegram_receivers WHERE bot='public'").fetchone()["reason"] == "webhook_unavailable"
        cfg["telegram_ingress"]["tourist"]["mode"] = "webhook"
        db.execute("UPDATE settings SET value=%s", (Jsonb(cfg),))
    assert control("public")["target"] == urls["public"]
    assert control("public")["active"] == ""
    post("public", "registered")
    assert control("public")["active"] == urls["public"]


def test_queued_tomorrow_uses_message_date_after_minsk_midnight(client, monkeypatch):
    from services.api.viapol import dialogue, ingress

    class FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 12, 7, 21, 15, tzinfo=UTC).astimezone(tz)

    monkeypatch.setattr(dialogue, "datetime", FrozenDatetime)
    day = "2026-12-08"
    def tomorrow(payload):
        assert payload["message_dates"] == ["2026-12-07"]
        return {"intent": "plan", "date_options": [{"start": day, "end": day}]}

    fake_telegram_model(monkeypatch, {
        "Хочу на экскурсию 2 человека": {"intent": "plan", "people": 2},
        "завтра": tomorrow,
    })
    departure = {"key": "one", "date": day, "price": "180 BYN", "seats": "2", "route": "Несвиж",
                     "title": "Несвиж", "photo": "", "url": "https://viapol.by/test", "cached": False, "checked": day}
    monkeypatch.setattr(dialogue.catalog, "refresh", lambda db, cfg: [departure])

    with store.connect() as db:
        for seq, text in [(1, "Хочу на экскурсию 2 человека"), (2, "завтра")]:
            event = update(seq, 101, text)
            event["message"]["date"] = int(datetime(2026, 12, 7, 20, 45, tzinfo=UTC).timestamp())
            assert ingress.accept(db, "public", event)
    assert ingress.execute(ingress.claim("public"))
    assert ingress.execute(ingress.claim("public"))
    with store.connect() as db:
        profile = db.execute("SELECT state FROM cases").fetchone()["state"]
        assert (profile["people"], profile.get("start"), profile.get("end")) == (2, day, day)
        assert [card["date"] for card in profile["options"]] == [day]
        assert db.execute("SELECT bool_and(done) AS done FROM inbox").fetchone()["done"]


def test_partial_catalog_refresh_preserves_unseen_departure_and_its_check_time(client, monkeypatch):
    import httpx

    from services.api.viapol import catalog

    url = "https://viapol.by/test"

    def published(day, seats):
        return (f'<tr class=tourTrbelassmb><td><a id="VApublish_ahref_t45" href="/tour.htm">Несвиж</a>'
                f'<div id="VApublish_pldc_{day}">{seats}</div><td class=tourTdbelassmb5>Несвиж'
                "<td class=tourTdbelassmb6>180")

    friday, saturday = "2032-01-02", "2032-01-03"
    pages = iter([
        "<html>" + published(friday, 5) + published(saturday, 4) + "</html>",
        "<html>" + published(saturday, 3),
        "<html>" + published(saturday, 2) + "</html>",
    ])
    monkeypatch.setattr("viapol_mcp.site.fetch", lambda *_args, **_kwargs: httpx.Response(
        200, request=httpx.Request("GET", url), text=next(pages)))
    with store.connect() as db:
        config = store.config(db) | {"source": {"test": url}}
        first = {row["date"]: row for row in catalog.refresh(db, config)}
        observed = catalog.refresh(db, config)
        assert not observed.complete_sources
        partial = {row["date"]: row for row in observed}
        assert partial[friday]["cached"]
        assert partial[friday]["checked"] == first[friday]["checked"]
        assert not partial[saturday]["cached"]
        assert partial[saturday]["seats"] == "3"
        complete = catalog.refresh(db, config)
        assert complete.complete_sources == {url}
        assert [row["date"] for row in complete] == [saturday]
        assert complete[0]["seats"] == "2"


def test_slow_search_does_not_delay_second_case(client, monkeypatch):
    started, proceed, finished = Event(), Event(), Event()
    fake_telegram_model(monkeypatch, {
        "Несвиж, нас 4, 2032-01-01": {
            "intent": "plan", "route": "Несвиж", "people": 4,
            "date_options": [{"start": "2032-01-01", "end": "2032-01-01"}],
        },
        "Help me choose a tour": {"intent": "clarify"},
    })

    def search(db, cfg):
        started.set()
        assert proceed.wait(6)
        return []

    with patch("services.api.viapol.catalog.refresh", search), ThreadPoolExecutor(2) as pool:
        first = pool.submit(client.post, "/internal/telegram/public/updates",
                            json=update(1, 101, "Несвиж, нас 4, 2032-01-01"))
        try:
            assert started.wait(3), "API did not start the accepted search"
            second = pool.submit(client.post, "/internal/telegram/public/updates",
                                 json=update(2, 102, "Help me choose a tour"))
            second.add_done_callback(lambda _: finished.set())
            assert finished.wait(2), "The second case waited for the first"
            assert second.result().status_code == 200
            with store.connect() as db:
                assert db.execute("SELECT done FROM inbox WHERE seq='2'").fetchone()["done"]
        finally:
            proceed.set()
        assert first.result().status_code == 200


def test_handoff_without_configured_recipients_is_saved_without_a_deadline_promise(client):
    response = client.post('/internal/telegram/public/updates', json=update(1, 101, '/staff'))
    assert response.is_success
    with store.connect() as db:
        assert db.execute('SELECT mode FROM cases').fetchone()['mode'] == 'waiting'
        assert db.execute('SELECT count(*) AS count FROM transfers').fetchone()['count'] == 1
        bodies = [row['body'] for row in db.execute("SELECT body FROM messages WHERE author='system'")]
        assert any('Обращение сохранено' in body and 'передать' in body for body in bodies)
        assert all('Ориентир ответа' not in body for body in bodies)
        assert not db.execute("SELECT 1 FROM outbox WHERE bot='staff'").fetchone()


def test_one_leased_topic_does_not_block_other_topic(client):
    from services.api.viapol import routing

    with store.connect() as db:
        db.execute("""UPDATE settings SET value=jsonb_set(value,'{staff,telegram_ids}','[700]')""")
        db.execute("INSERT INTO staff(chat) VALUES (700)")
        for chat in [101, 102]:
            case = store.channel_case(db, "telegram", str(chat), "ru")["id"]
            db.execute("INSERT INTO topics(staff_id,case_id,thread) VALUES (700,%s,%s)", (case, chat))
            routing.queue(db, "staff", 700, "sendMessage", {"text": str(chat)}, case, topic=True)
    first = client.post("/internal/telegram/staff/next").json()
    assert first["args"]["message_thread_id"] == 101
    assert client.post(f"/internal/telegram/staff/{first['id']}/begin", json={"lease": first["lease"]}).json() == {"send": True}
    second = client.post("/internal/telegram/staff/next").json()
    assert second["args"]["message_thread_id"] == 102
    second_receipt = {"lease": second["lease"], "message_id": 201}
    assert client.post(f"/internal/telegram/staff/{second['id']}/begin", json=second_receipt).json() == {"send": True}
    assert client.post(f"/internal/telegram/staff/{second['id']}/ack", json=second_receipt).json() == {"sent": True}


@pytest.mark.parametrize("legacy_parts", [False, True])
def test_restart_keeps_unprocessed_event_and_lease_fences_old_attempt(client, legacy_parts):
    from services.api.viapol import ingress
    with store.connect() as db:
        ingress.accept(db, "public", update(12, 101, "Привет"))
        if legacy_parts:
            db.execute("UPDATE inbox SET turn_parts=jsonb_build_array(work_text) WHERE seq='12'")
    first = ingress.claim("public")
    assert first
    with store.connect() as db:
        db.execute("UPDATE inbox SET attempt_until=now()-interval '1 second' WHERE seq='12'")
    second = ingress.claim("public")
    assert second and second["attempt_id"] != first["attempt_id"]
    assert not ingress.execute(first)
    assert ingress.execute(second)
    with store.connect() as db:
        assert db.execute("SELECT count(*) AS n FROM messages WHERE author='tourist'").fetchone()["n"] == 1
        assert db.execute("SELECT done FROM inbox WHERE seq='12'").fetchone()["done"]


def test_airflow_recovers_other_chats_and_staff_while_one_search_waits(client, monkeypatch):
    from services.api.viapol import catalog, ingress

    monkeypatch.setenv("VIAPOL_AIRFLOW_SERVICE_TOKEN", "fixture-recovery")
    ready, release, other_chat, staff = Event(), Event(), Event(), Event()
    fake_telegram_model(monkeypatch, {
        "Несвиж на двоих 2032-01-01": {"intent": "plan", "people": 2, "route": "Несвиж",
                                      "date_options": [{"start": "2032-01-01", "end": "2032-01-01"}]},
        "С чего начать?": {"intent": "clarify"},
    })

    def search(db, settings):
        ready.set()
        assert release.wait(10)
        return []

    execute = ingress.execute

    def observe(item):
        result = execute(item)
        if result is True:
            if (item["bot"], item["seq"]) == ("public", "2"):
                other_chat.set()
            if (item["bot"], item["seq"]) == ("staff", "1"):
                staff.set()
        return result

    monkeypatch.setattr(catalog, "refresh", search)
    monkeypatch.setattr(ingress, "execute", observe)
    with store.connect() as db:
        ingress.accept(db, "public", update(1, 101, "Несвиж на двоих 2032-01-01"))
    stale = ingress.claim("public")
    with store.connect() as db:
        db.execute("UPDATE inbox SET attempt_until=now()-interval '1 second' WHERE bot='public' AND seq='1'")
        ingress.accept(db, "public", update(2, 102, "С чего начать?"))
        ingress.accept(db, "staff", update(1, 700, "/start"))

    endpoint = "/internal/jobs/recover-events"
    headers = {"Authorization": "Bearer fixture-recovery", "Idempotency-Key": "recover-after-stop"}
    with ThreadPoolExecutor(1) as pool:
        response = pool.submit(client.post, endpoint, headers=headers)
        try:
            assert ready.wait(5)
            assert other_chat.wait(3), "An independent tourist chat waited for the stalled search"
            assert staff.wait(3), "Staff reception waited for the stalled tourist search"
        finally:
            release.set()
        result = response.result(timeout=10)
    assert result.is_success and client.post(endpoint, headers=headers).json() == result.json()
    assert not ingress.execute(stale)
    with store.connect() as db:
        assert db.execute("SELECT count(*) AS n FROM inbox WHERE bot IN ('public','staff') AND done").fetchone()["n"] == 3
        assert db.execute("SELECT count(*) AS n FROM messages WHERE author='ai'").fetchone()["n"] == 2


def test_recovery_discards_uncommitted_result_and_keeps_committed_delivery(client, monkeypatch, caplog):
    from services.api.viapol import ingress

    request = "С чего начать?"
    fake_telegram_model(monkeypatch, {request: {"intent": "clarify"}})
    monkeypatch.setenv("VIAPOL_AIRFLOW_SERVICE_TOKEN", "fixture-recovery")
    with store.connect() as db:
        ingress.accept(db, "public", update(12, 101, request))
    first = ingress.claim("public")
    calculated, release = Event(), Event()
    calculate = ingress.calculate
    attempts = []

    def pause_before_commit(case, cfg, item, **kwargs):
        result = calculate(case, cfg, item, **kwargs)
        attempts.append(item["attempt_id"])
        if item["attempt_id"] == first["attempt_id"]:
            calculated.set()
            assert release.wait(10)
        return result

    monkeypatch.setattr(ingress, "calculate", pause_before_commit)
    endpoint = "/internal/jobs/recover-events"
    headers = {"Authorization": "Bearer fixture-recovery", "Idempotency-Key": "recover-uncommitted-reply"}
    with ThreadPoolExecutor(1) as pool:
        old = pool.submit(ingress.execute, first)
        try:
            assert calculated.wait(5)
            with store.connect() as db:
                assert db.execute("SELECT 1 FROM messages WHERE author='ai'").fetchone() is None
                db.execute("UPDATE inbox SET attempt_until=now()-interval '1 second' WHERE bot='public' AND seq='12'")
            assert client.post(endpoint, headers=headers).is_success
        finally:
            release.set()
        assert not old.result(timeout=10)

    timings = [json.loads(r.message) for r in caplog.records if r.name == "viapol.timing"]
    assert {e["result"] for e in timings if e["stage"] == "dialogue_turn"} == {"success", "refused"}
    headers["Idempotency-Key"] = "recover-committed-reply"
    assert client.post(endpoint, headers=headers).is_success
    assert len(set(attempts)) == len(attempts) == 2
    with store.connect() as db:
        assert db.execute("SELECT done,attempts FROM inbox WHERE bot='public' AND seq='12'").fetchone() == {"done": True, "attempts": 2}
        assert db.execute("SELECT count(*) AS n FROM messages WHERE author='ai'").fetchone()["n"] == 1
        delivery = db.execute("SELECT id FROM outbox WHERE bot='public' AND target=101 AND status='ready'").fetchall()
        assert len(delivery) == 1
    assert client.post("/internal/telegram/public/next").json()["id"] == delivery[0]["id"]


def test_expired_outgoing_lease_distinguishes_unstarted_and_uncertain_delivery(client):
    from services.api.viapol import routing

    with store.connect() as db:
        first, second = [row["id"] for row in db.execute("INSERT INTO cases(lang) VALUES ('ru'),('ru') RETURNING id")]
        first_send = routing.queue(db, "staff", 700, "sendMessage", {"text": "Отправление А"}, first)
    base = "/internal/telegram/staff"
    original = client.post(base + "/next").json()
    with store.connect() as db:
        db.execute("UPDATE outbox SET deadline=now()-interval '1 second' WHERE id=%s", (first_send,))
    claimed = client.post(base + "/next").json()
    assert claimed["id"] == first_send and claimed["lease"] != original["lease"]
    with store.connect() as db:
        assert db.execute("SELECT failure_outcome FROM outbox WHERE id=%s", (first_send,)).fetchone()["failure_outcome"] is None
    assert client.post(f"{base}/{first_send}/begin", json={"lease": claimed["lease"]}).json() == {"send": True}
    with store.connect() as db:
        db.execute("UPDATE outbox SET deadline=now()-interval '1 second' WHERE id=%s", (first_send,))
        second_send = routing.queue(db, "staff", 700, "sendMessage", {"text": "Отправление Б"}, second)
    assert client.post(base + "/next").json()["id"] == second_send
    with store.connect() as db:
        failed = db.execute("SELECT failure_outcome, attempts FROM outbox WHERE id=%s", (first_send,)).fetchone()
        assert failed == {"failure_outcome": "unknown", "attempts": 1}
    late = {"lease": claimed["lease"], "message_id": 501}
    assert client.post(f"{base}/{first_send}/begin", json=late).json() == {"send": False}
    assert client.post(f"{base}/{first_send}/ack", json=late).json() == {"sent": True}
    assert client.post(f"{base}/{first_send}/ack", json=late).json() == {"sent": True}


def test_old_unknown_system_notice_is_not_reissued_when_retry_becomes_due(client):
    from services.api.viapol import routing

    lease = uuid4()
    with store.connect() as db:
        case = store.channel_case(db, "telegram", "101", "en")
        notice = routing.public(db, case, "system", "Viapol staff received your request.")
        db.execute("""
            UPDATE outbox SET failure_outcome='unknown',reported_lease=%s,deadline=now()-interval '1 second'
            WHERE public_message=%s
        """, (lease, notice))
        cmd = db.execute("SELECT id FROM outbox WHERE public_message=%s", (notice,)).fetchone()
    assert client.post("/internal/telegram/public/next").json() == {}
    path = f"/internal/telegram/public/{cmd['id']}/ack"
    assert client.post(path, json={"lease": str(uuid4()), "message_id": 451}).status_code == 409
    for invalid in (True, 0, -1, "451"):
        assert client.post(path, json={"lease": str(lease), "message_id": invalid}).status_code == 422
    for _ in range(2):
        assert client.post(path, json={"lease": str(lease), "message_id": 451}).json() == {"sent": True}


@pytest.mark.parametrize("lost", ["unknown", "worker_exit"])
def test_system_notice_waits_for_late_receipt_without_blocking_same_chat(client, lost):
    from services.api.viapol import routing

    with store.connect() as db:
        case = store.channel_case(db, "telegram", "101", "ru")
        routing.public(db, case, "system", "Подбор снова ведёт помощник.")
        routing.public(db, case, "ai", "Следующий ответ")
    base = "/internal/telegram/public"
    notice = client.post(base + "/next").json()
    assert notice["args"]["text"] == "Подбор снова ведёт помощник."
    path = f"{base}/{notice['id']}"
    receipt = {"lease": notice["lease"]}
    assert client.post(path + "/ack", json=receipt | {"message_id": 501}).status_code == 409
    assert client.post(path + "/begin", json=receipt).json() == {"send": True}
    if lost == "unknown":
        assert client.post(path + "/fail", json=receipt | {"outcome": "unknown"}).json() == {"recorded": True}
    else:
        with store.connect() as db:
            db.execute("UPDATE outbox SET deadline=now()-interval '1 second' WHERE id=%s", (notice["id"],))
    store.setup()
    following = client.post(base + "/next").json()
    assert following and following["args"]["text"] == "Следующий ответ"
    other = f"{base}/{following['id']}"
    assert client.post(other + "/begin", json={"lease": following["lease"]}).json() == {"send": True}
    failure = {"lease": following["lease"], "outcome": "chat_unavailable"}
    assert client.post(other + "/fail", json=failure).json() == {"recorded": True}
    with store.connect() as db:
        assert db.execute("""
            SELECT failure_outcome,sent_at,telegram_message_id FROM outbox WHERE id=%s
        """, (notice["id"],)).fetchone() == {"failure_outcome": "unknown", "sent_at": None, "telegram_message_id": None}
        db.execute("UPDATE outbox SET deadline=now()-interval '1 second'")
    retry = client.post(base + "/next").json()
    assert retry["id"] == following["id"] and retry["lease"] != following["lease"]
    assert client.post(path + "/begin", json=receipt).json() == {"send": False}
    assert client.post(path + "/ack", json=receipt).status_code == 422
    for _ in range(2):
        assert client.post(path + "/ack", json=receipt | {"message_id": 501}).json() == {"sent": True}
    with store.connect() as db:
        assert db.execute("SELECT status,telegram_message_id FROM outbox WHERE id=%s", (notice["id"],)).fetchone() == {
            "status": "sent", "telegram_message_id": 501,
        }


def test_staff_chat_failure_delays_its_other_topics_without_blocking_another_chat(client):
    from services.api.viapol import routing

    with store.connect() as db:
        db.execute("""UPDATE settings SET value=jsonb_set(value,'{staff,telegram_ids}','[700,701]')""")
        db.execute("INSERT INTO staff(chat) VALUES (700),(701)")
        first, second = [row["id"] for row in db.execute("INSERT INTO cases(lang) VALUES ('ru'),('ru') RETURNING id")]
        db.execute("INSERT INTO topics(staff_id,case_id,thread) VALUES (700,%s,17), (700,%s,18), (701,%s,19)",
                   (first, second, second))
        topic_a = routing.queue(db, "staff", 700, "sendMessage", {"text": "А"}, first, topic=True)
        topic_b = routing.queue(db, "staff", 700, "sendMessage", {"text": "Б"}, second, topic=True)
        other_chat = routing.queue(db, "staff", 701, "sendMessage", {"text": "В"}, second, topic=True)
    base = "/internal/telegram/staff"
    command = client.post(base + "/next").json()
    assert command["id"] == topic_a
    receipt = {"lease": command["lease"]}
    assert client.post(f"{base}/{topic_a}/begin", json=receipt).json() == {"send": True}
    failure = client.post(f"{base}/{topic_a}/fail", json=receipt | {"outcome": "chat_unavailable"})
    assert failure.status_code == 200 and failure.json() == {"recorded": True}
    assert client.post(base + "/next").json()["id"] == other_chat
    with store.connect() as db:
        pending = db.execute("""
            SELECT deadline>now() AS delayed,failure_outcome,attempts FROM outbox WHERE id=%s
        """, (topic_b,)).fetchone()
        assert pending == {"delayed": True, "failure_outcome": "chat_unavailable", "attempts": 0}


def test_crashed_last_attempt_exhausts_only_its_stream(client):
    from services.api.viapol import ingress
    with store.connect() as db:
        db.execute("""UPDATE settings SET value=jsonb_set(value,
                   '{telegram_ingress,max_processing_attempts}', '1'::jsonb)""")
        ingress.accept(db, "public", update(21, 101, "Подберите поездку"))
    first = ingress.claim("public")
    with store.connect() as db:
        db.execute("UPDATE inbox SET attempt_until=now()-interval '1 second' WHERE seq='21'")
        ingress.accept(db, "public", update(22, 102, "Help me choose a trip"))
    next_one = ingress.claim("public")
    assert next_one["seq"] == "22"
    assert ingress.execute(next_one)
    assert not ingress.execute(first)
    with store.connect() as db:
        row = db.execute("SELECT attempts,failed FROM inbox WHERE seq='21'").fetchone()
        assert row == {"attempts": 1, "failed": True}


@pytest.mark.parametrize("new_message", ["Нас пятеро", "Расскажите о Виаполе"])
def test_midflight_input_preserves_only_independent_results(client, monkeypatch, new_message):
    started, proceed = Event(), Event()
    calls = []
    fake_telegram_model(monkeypatch, {
        "Несвиж, нас 4, 2032-01-01": {
            "intent": "plan", "route": "Несвиж", "people": 4,
            "date_options": [{"start": "2032-01-01", "end": "2032-01-01"}],
        },
        "Нас пятеро": {"intent": "plan", "people": 5},
        "Расскажите о Виаполе": {"intent": "company"},
    })

    def search(db, cfg):
        calls.append(True)
        if len(calls) == 1:
            started.set()
            assert proceed.wait(8)
        return [{"key": "one","date": "2032-01-01","price": "180 BYN","seats": "4","route": "Несвиж",
                     "title": "Семейный Несвиж","photo": "","url": "https://viapol.by/test","cached": False,
                     "checked": "2032-01-01"}]

    with patch("services.api.viapol.catalog.refresh", search), ThreadPoolExecutor(2) as pool:
        first = pool.submit(client.post,"/internal/telegram/public/updates",
                            json=update(31, 101, "Несвиж, нас 4, 2032-01-01"))
        try:
            assert started.wait(3)
            change = client.post("/internal/telegram/public/updates",json=update(32,101,new_message))
            assert change.status_code == 200
        finally:
            proceed.set()
        assert first.result().status_code == 200
    with store.connect() as db:
        case=db.execute("SELECT state FROM cases").fetchone()
        texts=[r["body"] for r in db.execute("SELECT body FROM messages WHERE author='ai' ORDER BY id")]
        from services.api.viapol import diagnostics

        ident = db.execute("SELECT id FROM cases").fetchone()["id"]
        first_turn, second_turn = list(diagnostics.details(db, ident))
        if new_message == "Нас пятеро":
            assert first_turn.publication.successor == second_turn.inputs[0]
            assert second_turn.publication.result == "answered"
            assert case["state"]["people"] == 5 and case["state"]["options"] == []
            assert not case["state"].get("previous_options")
            assert any("вас 5" in body for body in texts)
            assert not any("Семейный Несвиж" in body for body in texts)
        else:
            assert case["state"]["people"] == 4
            assert [card["title"] for card in case["state"]["options"]] == ["Семейный Несвиж"]
            assert len(texts) == 3
            assert len(first_turn.publication.cards) == 1
            assert "Семейный Несвиж" in texts[1]
        assert not db.execute("SELECT 1 FROM inbox WHERE event ? 'deferred_search'").fetchone()


def test_only_current_healthcheck_can_set_available(client):
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from psycopg.types.json import Jsonb

    from services.api.viapol import jobs
    with store.connect() as db:
        cfg=store.config(db)
        now=datetime.now(ZoneInfo(cfg["work_calendar"]["timezone"]))
        cfg["staff"]["telegram_ids"]=[700,701]
        cfg["work_calendar"]["exceptions"][now.date().isoformat()]={"hours":["00:00-23:59"]}
        db.execute("UPDATE settings SET value=%s",(Jsonb(cfg),)); store.sync_staff(db,cfg)
        jobs.run(db,"health-check")
        cmd=db.execute("SELECT args FROM outbox WHERE target=700").fetchone()["args"]
        callback=cmd["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
    def act(seq,who,text,callback_button=False):
        m=update(seq,who,text)
        if callback_button:
            msg=m.pop("message")
            m["callback_query"]={"message":msg,"from":msg["from"],"data":text,"id":str(seq)}
        assert client.post("/internal/telegram/staff/updates",json=m).status_code==200
    act(101,700,"/ready")
    act(102,701,callback,True)
    with store.connect() as db:
        assert not any(r["available"] for r in db.execute("SELECT available FROM staff"))
    act(103,700,callback,True)
    act(104,700,"/break")
    with store.connect() as db:
        assert db.execute("SELECT available FROM staff WHERE chat=700").fetchone()["available"] is False
    act(105,701,callback,True)
    act(106,700,callback,True)
    with store.connect() as db:
        row=db.execute("SELECT available,checked FROM staff WHERE chat=700").fetchone()
        assert row=={"available":True,"checked":now.date()}


def test_manual_restart_from_two_interfaces_replays_once(client):
    from services.api.viapol import ingress
    with store.connect() as db:
        db.execute("""INSERT INTO accounts(login,password,role,telegram_chat)
                   VALUES('anna',%s,'admin',700),('ivan',%s,'super',701)""",
                   (store.password_hash('test'),store.password_hash('test')))
        db.execute("UPDATE settings SET value=jsonb_set(value,'{telegram_ingress,max_processing_attempts}','1')")
        ingress.accept(db,"public",update(90,201,"Подберите поездку"))
    ingress.fail(ingress.claim("public"))
    with store.connect() as db:
        failure=db.execute("SELECT id FROM failures").fetchone()['id']
        commands=db.execute("SELECT id,target FROM outbox WHERE bot='staff' AND method='sendMessage' ORDER BY target").fetchall()
        assert [c['target'] for c in commands] == [700,701]
    for c in commands:
        claim=client.post('/internal/telegram/staff/next').json()
        client.post(f"/internal/telegram/staff/{claim['id']}/ack",json={"lease":claim["lease"],"message_id":c['target']+10}).raise_for_status()
    query={"update_id":91,"callback_query":{"id":"91","data":f"/retry {failure}","from":{"id":700},
          "message":{"message_id":710,"chat":{"id":700,"type":"private"}}}}
    with ThreadPoolExecutor(2) as callers:
        bot=callers.submit(client.post,'/internal/telegram/staff/updates',json=query)
        panel=callers.submit(client.post,f'/admin/event-failures/{failure}/retry',auth=('ivan','test'))
        assert bot.result().is_success and panel.result().is_success
    with store.connect() as db:
        assert db.execute("SELECT attempts,done FROM inbox WHERE bot='public' AND seq='90'").fetchone()=={'attempts':1,'done':True}
        row=db.execute('SELECT actor,completed FROM failures WHERE id=%s',(failure,)).fetchone()
        assert row['actor'] in ('anna','ivan') and row['completed']
        edits=db.execute("SELECT target,args FROM outbox WHERE method='editMessageText' ORDER BY id").fetchall()
        assert len(edits)==4
        for e in edits:
            assert e['args']['message_id']==e['target']+10 and row['actor'] in e['args']['text']
        assert db.execute("SELECT count(*) AS n FROM outbox WHERE bot='staff' AND method='sendMessage'").fetchone()["n"] == 2

    query["update_id"] = 92
    query["callback_query"]["id"] = "92"
    client.post("/internal/telegram/staff/updates", json=query).raise_for_status()
    with store.connect() as db:
        status = db.execute("""
            SELECT args->>'text' AS text FROM outbox WHERE bot='staff' AND method='answerCallbackQuery'
                AND args->>'callback_query_id'='92'
        """).fetchone()
        assert status == {"text": f"Обработка завершена успешно. Повтор запустил {row['actor']}."}
        assert db.execute("SELECT count(*) AS n FROM outbox WHERE bot='staff' AND method='sendMessage'").fetchone()["n"] == 2


def test_previous_owner_grace_reassigns_without_resetting_deadline(client):
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo

    from services.api.viapol import availability
    with store.connect() as db:
        cfg=store.config(db)
        zone=ZoneInfo(cfg["work_calendar"]["timezone"])
        today=datetime.now(zone).replace(hour=9,minute=0,second=0,microsecond=0)
        cfg["staff"]["telegram_ids"]=[700,701]
        cfg["work_calendar"]["exceptions"][today.date().isoformat()]={"hours":["09:00-17:00"]}
        cfg["work_calendar"]["previous_owner_check_grace_minutes"]=15
        store.sync_staff(db,cfg)
        db.execute("UPDATE staff SET checked=%s,check_date=%s,available=true WHERE chat=701",(today.date(),today.date()))
        case=store.channel_case(db,"telegram","201","ru")
        db.execute("UPDATE cases SET mode='human',owner=700 WHERE id=%s",(case['id'],))
        db.execute("UPDATE cases SET assigned_at=%s WHERE id=%s",(today-timedelta(days=1),case['id']))
        deadline=today+timedelta(hours=2)
        db.execute("INSERT INTO transfers(id,case_id,requested,due_at,revision) VALUES(%s,%s,'Звонок',%s,1)",
                   (uuid4(),case['id'],deadline))
        availability.health_check(db,cfg,now=today+timedelta(minutes=14))
        assert db.execute("SELECT owner FROM cases WHERE id=%s",(case['id'],)).fetchone()['owner']==700
        availability.health_check(db,cfg,now=today+timedelta(minutes=15))
        availability.health_check(db,cfg,now=today+timedelta(minutes=16))
        assert db.execute("SELECT owner,mode FROM cases WHERE id=%s",(case['id'],)).fetchone()=={"owner":None,"mode":"waiting"}
        transfers=db.execute("SELECT due_at FROM transfers WHERE case_id=%s",(case['id'],)).fetchall()
        assert len(transfers)==2 and all(transfer["due_at"]==deadline for transfer in transfers)
        assert db.execute("SELECT count(*) AS n FROM transfer_recipients WHERE chat=701").fetchone()["n"]==1



def test_unmapped_staff_topic_enters_recovery_without_public_reply(client):
    from psycopg.types.json import Jsonb

    from services.api.viapol import ingress
    with store.connect() as db:
        cfg=store.config(db)
        cfg['staff']['telegram_ids']=[700]
        cfg['telegram_ingress']['max_processing_attempts']=1
        db.execute("UPDATE settings SET value=%s",(Jsonb(cfg),))
        store.sync_staff(db,cfg)
        event=update(912,700,'Цена за ребёнка?')
        event['message']['message_thread_id']=25
        ingress.accept(db,'staff',event)
    result=ingress.process_one('staff')
    assert result['retry']
    with store.connect() as db:
        assert db.execute("SELECT failed FROM inbox WHERE bot='staff' AND seq='912'").fetchone()['failed']
        assert db.execute("SELECT count(*) AS n FROM outbox WHERE bot='public'").fetchone()['n']==0

def test_existing_prototype_migrates_in_place_with_pending_topic(client,monkeypatch):
    """Exercise the production adoption path, including a pre-Alembic unfinished event."""
    from psycopg.types.json import Jsonb

    from services.api.viapol import ingress
    schema='legacy_'+uuid4().hex
    with store.connect() as db:
        db.execute("CREATE SCHEMA "+schema)
    try:
        with monkeypatch.context() as local:
            local.setenv("PGOPTIONS","-c search_path="+schema)
            with store.connect() as db:
                db.execute((store.ROOT/'viapol/schema.sql').read_text())
                cfg=store.local_defaults()
                cfg['transport'].pop('assignment_wait_seconds')
                cfg['telegram_ingress'].pop('attempt_lease_seconds')
                cfg['telegram_ingress'].pop('attempt_heartbeat_seconds')
                cfg['staff']['telegram_ids']=[700]
                db.execute("INSERT INTO settings(value,revision) VALUES(%s,7)",(Jsonb(cfg),))
                store.sync_staff(db,cfg)
                case = db.execute("INSERT INTO cases(lang) VALUES('ru') RETURNING id").fetchone()
                db.execute("INSERT INTO channels VALUES('telegram','201',%s)", (case["id"],))
                db.execute("INSERT INTO topics(staff_id,case_id,thread) VALUES(700,%s,2011)",(case['id'],))
                db.execute("INSERT INTO inbox(bot,seq,event) VALUES('public','915',%s)",(Jsonb(update(915,201,'Здравствуйте')),))
            store.setup(); store.setup()
            claimed=ingress.claim('public')
            assert claimed['stream_key']=='201' and ingress.execute(claimed)
            with store.connect() as db:
                assert db.execute("SELECT count(*) AS n FROM cases").fetchone()['n']==1
                assert db.execute("SELECT thread FROM topics WHERE case_id=%s",(case['id'],)).fetchone()['thread']==2011
                assert db.execute("SELECT revision FROM settings").fetchone()['revision']==7
                assert db.execute("SELECT done FROM inbox WHERE seq='915'").fetchone()['done']
                assert db.execute("SELECT count(*) AS n FROM messages WHERE author='tourist'").fetchone()['n']==1
    finally:
        with store.connect() as db:
            db.execute("DROP SCHEMA "+schema+" CASCADE")

def test_targeted_wakeup_waits_for_duplicate_event_lock(client):
    """A concurrent command must not silently consume the only targeted wake-up."""
    from services.api.viapol import ingress
    with store.connect() as db:
        ingress.accept(db,'public',update(916,202,'Здравствуйте'))
    called=Event()
    def wake():
        called.set()
        return ingress.run_stream('public','202')
    with ThreadPoolExecutor(1) as pool:
        with store.connect() as held:
            held.execute("SELECT seq FROM inbox WHERE bot='public' AND seq='916' FOR UPDATE")
            running=pool.submit(wake)
            assert called.wait(3)
            assert ingress.claim('public') is None
        running.result(timeout=10)
    with store.connect() as db:
        assert db.execute("SELECT done FROM inbox WHERE seq='916'").fetchone()['done']


def test_expired_callback_never_blocks_public_text(client):
    with store.connect() as db:
        from services.api.viapol.routing import queue

        queue(db, "public", 101, "answerCallbackQuery", {"callback_query_id": "expired"})
        queue(db, "public", 101, "sendMessage", {"text": "Staff answer"})
    callback = client.post("/internal/telegram/public/next").json()
    assert callback["method"] == "answerCallbackQuery"
    assert client.post(f"/internal/telegram/public/{callback['id']}/begin",
                       json={"lease": callback["lease"]}).json()["send"]
    answer = client.post("/internal/telegram/public/next").json()
    assert answer["args"]["text"] == "Staff answer"
    assert client.post(f"/internal/telegram/public/{callback['id']}/fail",
                       json={"lease": callback["lease"], "outcome": "retry"}).json()["recorded"]
    with store.connect() as db:
        assert db.execute("SELECT status FROM outbox WHERE id=%s",
                          (callback["id"],)).fetchone()["status"] == "expired"


def test_change_after_handoff_keeps_deadline_and_topic(client):
    from psycopg.types.json import Jsonb

    from services.api.viapol.routing import publish_turn

    with store.connect() as db:
        cfg = store.config(db)
        cfg['staff']['telegram_ids'] = [777]
        db.execute('UPDATE settings SET value=%s', (Jsonb(cfg),))
        store.sync_staff(db, cfg)
        store.channel_case(db, "telegram", "111", "ru")
        case = db.execute("UPDATE cases SET mode='waiting', state=%s RETURNING *",
                          (Jsonb({"people": 4}),)).fetchone()
        transfer = uuid4()
        db.execute("INSERT INTO topics(staff_id,case_id,thread) VALUES (777,%s,55)", (case["id"],))
        db.execute("INSERT INTO transfers(id,case_id,requested,due_at,revision) "
                   "VALUES (%s,%s,'Хочу Несвиж',now()+interval '1 hour',1)",
                   (transfer,case["id"]))
        db.execute("INSERT INTO transfer_recipients VALUES (%s,777)", (transfer,))
        old = db.execute("SELECT due_at FROM transfers").fetchone()["due_at"]
        publish_turn(db, case, "Нас пятеро, позвоните", cfg, {
            "profile": {"people": 5}, "reply": "Уточнение принято", "handoff": True})
        current = db.execute("SELECT id,due_at FROM transfers").fetchall()
        assert current == [{"id": transfer, "due_at": old}]
        command = db.execute("SELECT args,case_id FROM outbox WHERE bot='staff'").fetchone()
        assert "Участники: 5" in command["args"]["text"]
        assert "позвоните" in command["args"]["text"]
        assert command["case_id"] == case["id"]


def test_delayed_catalog_response_cannot_replace_fresh_snapshot(client, monkeypatch):
    import httpx

    from services.api.viapol import catalog

    started, release = Event(), Event()
    url = "https://viapol.by/fixture"
    request = httpx.Request("GET", url)
    cfg = {"source": {"tours": url}, "timeouts": {"viapol_website_seconds": 1}}

    def schedule(seats):
        html = ('<tr class="tourTrbelassmb"><td><a id="VApublish_ahref_t12" href="/trip.htm">Tour</a>'
                f'<div id="VApublish_pldc_2032-01-01">{seats}</div>'
                '<td class=tourTdbelassmb5>Несвиж<td class=tourTdbelassmb6>180<tr>')
        return httpx.Response(200, text=html, request=request)

    def source(*args, **kwargs):
        if not started.is_set():
            started.set()
            assert release.wait(5)
            return schedule(5)
        return schedule(2)

    monkeypatch.setattr("viapol_mcp.site.fetch", source)

    def refresh():
        with store.connect() as db:
            db.autocommit = True
            return catalog.refresh(db, cfg)

    with ThreadPoolExecutor(2) as pool:
        older = pool.submit(refresh)
        try:
            assert started.wait(3)
            assert refresh()[0]["seats"] == "2"
        finally:
            release.set()
        assert older.result()[0]["seats"] == "2"
    with store.connect() as db:
        saved = db.execute("SELECT rows FROM snapshots WHERE source=%s", (url,)).fetchone()["rows"]
        assert saved[0]["seats"] == "2"
