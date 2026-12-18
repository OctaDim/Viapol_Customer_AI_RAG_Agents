"""Durable web input and delivery isolated to the original tourist channel."""
import os
from contextlib import contextmanager
from uuid import uuid4

import pytest
from psycopg.types.json import Jsonb

from services.api.viapol import store
from tests.test_telegram_isolation import client as client  # noqa: PLC0414
from tests.test_telegram_isolation import update


def new_session(client, channel, lang="ru"):
    response = client.post("/v1/sessions", json={"lang": lang, "channel": channel})
    assert response.status_code == 200, response.text
    data = response.json()
    return data["case"], {"Authorization": "Bearer " + data["token"]}


def test_old_membership_cannot_open_another_channels_case(client):
    case, widget = new_session(client, "widget")
    other, pwa = new_session(client, "pwa")
    identity = store.digest(pwa["Authorization"].removeprefix("Bearer "))
    with store.connect() as db:
        db.execute("INSERT INTO memberships VALUES ('web',%s,%s)", (identity, case))
        store.message(db, case, "staff", "Только в виджете")
    assert client.get(f"/v1/history?case={case}", headers=pwa).status_code == 403
    assert client.get(f"/v1/events?case={case}", headers=pwa).status_code == 403
    assert client.post(f"/v1/cases/{case}", headers=pwa).status_code == 403
    assert client.get("/v1/cases", headers=pwa).json() == [other]
    assert client.get("/v1/history", headers=widget).json()["messages"][0]["body"] == "Только в виджете"
    assert client.post("/v1/links", headers=widget, json={"target": "pwa"}).status_code == 404


@contextmanager
def legacy_schema(monkeypatch, revision):
    from alembic import command
    from alembic.config import Config

    from services.api.viapol import migrate

    schema = "legacy_origin_" + uuid4().hex
    with store.connect() as db:
        db.execute("CREATE SCHEMA " + schema)
    try:
        with monkeypatch.context() as env:
            env.setenv("PGOPTIONS", f"-c search_path={schema}")
            with migrate.startup_connection(os.environ["VIAPOL_DATABASE_URL"]) as (connection, _), connection.begin():
                options = Config()
                options.set_main_option("script_location", str(migrate.DIRECTORY))
                options.attributes["connection"] = connection
                command.upgrade(options, revision)
            yield
    finally:
        with store.connect() as db:
            db.execute("DROP SCHEMA " + schema + " CASCADE")


def test_upgrade_keeps_verified_origin_and_retires_foreign_pending_work(client, monkeypatch):
    widget_token, pwa_token = "legacy-widget-token", "legacy-pwa-token"
    widget_key, pwa_key = (store.digest(token) for token in (widget_token, pwa_token))
    widget = {"Authorization": f"Bearer {widget_token}"}
    pwa = {"Authorization": f"Bearer {pwa_token}"}
    with legacy_schema(monkeypatch, "0022_retire_catalog_options"):
        with store.connect() as db:
            settings = store.initial_settings()
            settings["conversation"].update(draft_ttl_hours=36, link_ttl_minutes=15)
            del settings["handoff"]["staff_draft_ttl_hours"]
            db.execute("INSERT INTO settings(value) VALUES (%s)", (Jsonb(settings),))
            ids = db.execute("INSERT INTO cases(lang) VALUES ('ru'),('en'),('ru') RETURNING id").fetchall()
            origin, own_pwa, unknown = (row["id"] for row in ids)
            db.execute("INSERT INTO web_sessions VALUES (%s,'widget'),(%s,'pwa')", (widget_key, pwa_key))
            db.execute("INSERT INTO channels VALUES ('web',%s,%s),('web',%s,%s),('telegram','9181',%s)",
                       (widget_key, origin, pwa_key, origin, origin))
            db.execute("""
                INSERT INTO memberships VALUES ('web',%s,%s),('web',%s,%s),('web',%s,%s)
            """, (pwa_key, own_pwa, widget_key, unknown, pwa_key, unknown))
            db.execute("""
                INSERT INTO links(token,source_kind,source_identity,case_id,target,expires,claimant,used)
                VALUES ('web-link','web',%s,%s,'pwa',now(),%s,true),
                       ('telegram-link','web',%s,%s,'telegram',now(),'9181',true)
            """, (widget_key, origin, pwa_key, pwa_key, origin))
            db.execute("INSERT INTO messages(case_id,author,body) VALUES (%s,'staff','Ответ в виджете')", (origin,))
            db.execute("""
                INSERT INTO inbox(bot,seq,case_id,stream_key,event) VALUES
                ('web','31',%s,%s,jsonb_build_object('identity',%s::text)),
                ('web','32',%s,%s,jsonb_build_object('identity',%s::text))
            """, (origin, str(origin), pwa_key, origin, str(origin), widget_key))
        store.setup()
        assert client.get("/v1/history", headers=widget).json()["messages"][0]["body"] == "Ответ в виджете"
        assert client.get("/v1/history", headers=pwa).json()["case"] == own_pwa
        for headers in (widget, pwa):
            assert client.get(f"/v1/history?case={unknown}", headers=headers).status_code == 403
        with store.connect() as db:
            assert db.execute("SELECT seq,done FROM inbox ORDER BY seq").fetchall() == [
                {"seq": "31", "done": True}, {"seq": "32", "done": False},
            ]
            assert not db.execute("SELECT 1 FROM channels WHERE kind='telegram'").fetchone()
            assert not set(store.config(db)["conversation"]) & {"draft_ttl_hours", "link_ttl_minutes"}
            assert store.config(db)["handoff"]["staff_draft_ttl_hours"] == 36


@pytest.mark.parametrize(("lang", "request_text"), [
    ("ru", "Подберите экскурсию"),
    ("en", "Find a tour"),
])
def test_web_clients_keep_independent_history_and_idempotency(client, lang, request_text):
    case, widget = new_session(client, "widget", lang)
    other, pwa = new_session(client, "pwa", lang)
    operation = str(uuid4())
    body = {"text": request_text, "lang": lang, "case": case, "operation": operation}
    for _ in range(2):
        assert client.post("/v1/messages", headers=widget, json=body).status_code == 200
    history = client.get(f"/v1/history?case={case}", headers=widget).json()
    assert [m["body"] for m in history["messages"] if m["author"] == "tourist"] == [request_text]
    assert all(m["case"] == case and m["kind"] == "message" for m in history["messages"])
    assert client.post("/v1/messages", headers=widget, json=body | {"text": "Different"}).status_code == 409
    assert client.post("/v1/messages", headers=pwa, json=body).status_code == 403
    assert client.get(f"/v1/messages/{operation}?case={case}", headers=pwa).status_code == 403
    assert client.get(f"/v1/messages/{operation}?case={case}", headers=widget).json()["accepted"]
    assert client.get(f"/v1/history?case={case}", headers=widget | {"X-Viapol-Channel": "pwa"}).status_code == 401
    assert client.get(f"/v1/history?case={other}", headers=pwa).json()["messages"] == []
    for invalid in (body | {"mode": "manual"}, body | {"operation": "invalid"}):
        assert client.post("/v1/messages", headers=widget, json=invalid).status_code == 422
    for action in ("claim", "confirm", "status"):
        assert client.post(f"/v1/links/{action}", headers=pwa, json={"token": "obsolete"}).status_code == 404


def test_obsolete_conflict_action_does_not_change_web_case(client):
    from tests.test_confirm_departure import START, row

    case, widget = new_session(client, "widget")
    original = row(START)
    with store.connect() as db:
        db.execute("UPDATE cases SET state=%s WHERE id=%s", (Jsonb({"chosen": original}), case))
    result = client.post("/v1/messages", headers=widget, json={
        "operation": str(uuid4()), "text": "keep:retired-action", "case": case, "lang": "ru",
    })
    assert result.status_code == 200
    history = client.get("/v1/history", headers=widget).json()
    assert "больше недоступно" in history["messages"][-1]["body"]
    with store.connect() as db:
        assert db.execute("SELECT state FROM cases WHERE id=%s", (case,)).fetchone()["state"]["chosen"] == original
        assert not db.execute("SELECT 1 FROM transfers WHERE case_id=%s", (case,)).fetchone()


@pytest.mark.parametrize("channel", ["widget", "pwa"])
def test_staff_delivery_needs_no_view_receipt(client, channel):
    from services.api.viapol import routing, web

    case, headers = new_session(client, channel)
    with store.connect() as db:
        row = db.execute("SELECT * FROM cases WHERE id=%s", (case,)).fetchone()
        first = routing.public(db, row, "staff", "Первый ответ")
        store.message(db, case, "staff_note", "Только команде", public=False)
        following = routing.public(db, row, "admin", "Следующий ответ")
    key = web.BrowserAccess(store.digest(headers["Authorization"].removeprefix("Bearer ")), channel)
    rows, notices, _, _ = web.stream_batch(key, case, first, 0)
    assert [(m["id"], m["body"]) for m in rows] == [(following, "Следующий ответ")]
    assert notices == []
    assert web.stream_batch(key, case, following, 0)[0] == []
    assert client.post(f"/v1/messages/{first}/seen", headers=headers, json={}).status_code == 404
    with store.connect() as db:
        assert not db.execute("SELECT 1 FROM outbox WHERE bot='staff' OR bot='public'").fetchone()
        assert db.execute("SELECT to_regclass('web_receipts') AS tracked").fetchone()["tracked"] is None


def second_case(headers, channel):
    identity = store.digest(headers["Authorization"].removeprefix("Bearer "))
    with store.connect() as db:
        return db.execute("""
            INSERT INTO cases(lang,origin_channel,origin_identity) VALUES ('en',%s,%s) RETURNING id
        """, (channel, identity)).fetchone()["id"]


def test_pwa_notices_open_other_cases_of_the_same_session(client):
    from services.api.viapol import routing, web

    first, pwa = new_session(client, "pwa")
    other, widget = new_session(client, "widget")
    second = second_case(pwa, "pwa")
    with store.connect() as db:
        for case, text in ((other, "Widget only"), (second, "Open the other PWA dialogue")):
            routing.public(db, db.execute("SELECT * FROM cases WHERE id=%s", (case,)).fetchone(), "staff", text)
    pwa_key = web.BrowserAccess(store.digest(pwa["Authorization"].removeprefix("Bearer ")), "pwa")
    widget_key = web.BrowserAccess(store.digest(widget["Authorization"].removeprefix("Bearer ")), "widget")
    notice, = web.stream_batch(pwa_key, first, 0, 0)[1]
    assert notice["case"] == second
    assert web.stream_batch(pwa_key, first, 0, notice["id"])[1] == []
    assert web.stream_batch(widget_key, other, 0, 0)[1] == []
    assert client.post(f"/v1/cases/{second}", headers=pwa).json()["case"] == second
    assert client.get("/v1/history", headers=pwa).json()["messages"][0]["body"] == "Open the other PWA dialogue"
    assert client.post(f"/v1/cases/{first}", headers=pwa).status_code == 200
    assert client.get("/v1/history", headers=pwa).json()["messages"] == []


@pytest.mark.parametrize(("days", "admin_copy", "allowed"), [
    (179, False, True),
    (180, False, False),
    (364, True, True),
    (365, True, False),
])
def test_retention_blocks_expired_history_before_cleanup(client, days, admin_copy, allowed):
    current, pwa = new_session(client, "pwa")
    previous = second_case(pwa, "pwa")
    with store.connect() as db:
        db.execute("""
            UPDATE cases SET last_tourist=now()-%s*interval '1 day',
                admin_delivered_at=CASE WHEN %s THEN now() END
            WHERE id=%s
        """, (days, admin_copy, previous))
        store.message(db, previous, "tourist", "Earlier conversation")
    history = client.get(f"/v1/history?case={previous}", headers=pwa)
    listing = client.get("/v1/cases", headers=pwa)
    if allowed:
        assert history.json()["messages"][0]["body"] == "Earlier conversation"
        assert listing.json() == sorted([current, previous])
    else:
        assert history.status_code == 410
        assert listing.json() == [current]
        assert client.get("/v1/history", headers=pwa).json()["case"] == current


@pytest.mark.parametrize("web_channel", ["widget", "pwa"])
@pytest.mark.parametrize("lang", ["ru", "en"])
def test_old_telegram_link_and_foreign_number_preserve_the_active_dialogue(client, web_channel, lang):
    from services.api.viapol import routing

    chat = 1042
    web_case, headers = new_session(client, web_channel, lang)
    with store.connect() as db:
        telegram_case = store.channel_case(db, "telegram", str(chat), lang)
        db.execute("INSERT INTO memberships VALUES ('telegram',%s,%s)", (str(chat), web_case))
        routing.public(db, telegram_case, "staff", "Only in Telegram")
        store.message(db, web_case, "tourist", "Only in the web browser")
    for seq, text in enumerate(("/start link_obsolete", "/continue widget", "/confirm obsolete", f"/switch {web_case}"), 1):
        assert client.post("/internal/telegram/public/updates", json=update(seq, chat, text)).status_code == 200
    assert client.get(f"/v1/history?case={telegram_case['id']}", headers=headers).status_code == 403
    with store.connect() as db:
        assert db.execute("SELECT case_id FROM channels WHERE kind='telegram' AND identity=%s", (str(chat),)).fetchone() == {
            "case_id": telegram_case["id"],
        }
        sent = db.execute("SELECT args FROM outbox WHERE bot='public' AND target=%s", (chat,)).fetchall()
        assert not any("Only in the web browser" in row["args"].get("text", "") for row in sent)


def test_browser_origin_follows_saved_settings_without_restart(client):
    origin = 'http://widget.example.test:8020'
    headers = {'Origin':origin, 'Access-Control-Request-Method':'POST',
               'Access-Control-Request-Headers': 'Authorization, X-Viapol-Channel'}
    assert client.options('/v1/sessions', headers=headers).status_code == 400
    admin = ('fixture-owner', 'fixture-password')
    with store.connect() as db:
        db.execute("INSERT INTO accounts(login,password,role) VALUES (%s,%s,'super')",
                   (admin[0], store.password_hash(admin[1])))
    revision = client.get('/admin/config', auth=admin).json()['revision']
    payload = {'revision': revision, 'patch': {'web': {'origins': [origin]},
                                               'conversation': {'pending_message_ttl_hours': 6}}}
    preview = client.post('/admin/preview', auth=admin, json=payload).raise_for_status().json()
    applied = client.post('/admin/apply', auth=admin, json=payload | {
        'preview': preview['preview'], 'password': admin[1],
    })
    assert applied.raise_for_status().json()['changed']
    allowed = client.options('/v1/sessions', headers=headers)
    assert allowed.status_code == 200
    assert allowed.headers['Access-Control-Allow-Origin'] == origin
    store.setup()
    for role in ('pwa', 'widget'):
        _, session = new_session(client, role)
        history = client.get('/v1/history', headers=session).json()
        assert history['settings']['pending_message_ttl_hours'] == 6
        assert 'draft_ttl_hours' not in history['settings']
    assert client.options('/v1/sessions', headers=headers).headers['Access-Control-Allow-Origin'] == origin
