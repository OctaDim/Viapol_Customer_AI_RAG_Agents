"""Durable web input, confirmed channel linking and receipt isolation."""
from urllib.parse import parse_qs, urlsplit

import pytest
from psycopg.types.json import Jsonb

from services.api.viapol import store
from tests.test_telegram_isolation import client, update  # fixture: isolated PostgreSQL


def new_session(client, channel, lang="ru"):
    response = client.post("/v1/sessions", json={"lang": lang, "channel": channel})
    assert response.status_code == 200, response.text
    data = response.json()
    return data["case"], {"Authorization": "Bearer " + data["token"]}


def link(client, source, target, channel):
    url = client.post("/v1/links", headers=source, json={"target": channel}).json()["url"]
    token = urlsplit(url).fragment.removeprefix("continue=")
    claimed = client.post("/v1/links/claim", headers=target, json={"token": token, "target": channel})
    assert claimed.status_code == 200
    status_body = {"target": channel, "token": token}
    assert client.post("/v1/links/status", headers=target, json=status_body).json() == {"confirmed":False}
    result = client.post("/v1/links/confirm", headers=source, json={"code": claimed.json()["code"]})
    assert result.status_code == 200
    ident = result.json()["case"]
    assert client.post("/v1/links/status", headers=target, json=status_body).json() == {
        "confirmed":True,"case":ident}
    return ident


@pytest.mark.parametrize(("lang", "request_text", "answer"), [
    ("ru", "Подберите экскурсию", "Сколько человек"),
    ("en", "Find a tour", "How many people"),
])
def test_linked_web_clients_continue_the_same_history(client, lang, request_text, answer, monkeypatch):
    from uuid import uuid4
    from services.api.viapol import ingress

    def propagate_processing_failure(item):
        raise

    monkeypatch.setattr(ingress, "fail", propagate_processing_failure)
    case, widget = new_session(client, "widget", lang)
    other, pwa = new_session(client, "pwa", lang)
    assert other != case
    assert client.get(f"/v1/history?case={case}", headers=pwa).status_code == 403
    assert link(client, widget, pwa, "pwa") == case
    operation = str(uuid4())
    body = {"text": request_text, "lang": lang, "case": case, "operation": operation}
    for authorization in (widget, pwa):
        response = client.post("/v1/messages", headers=authorization, json=body)
        assert response.status_code == 200, response.text
    history = client.get(f"/v1/history?case={case}", headers=pwa).json()
    assert [m["body"] for m in history["messages"] if m["author"] == "tourist"] == [request_text]
    assert any(answer in m["body"] for m in history["messages"]), history
    assert client.post("/v1/messages", headers=pwa, json=body | {"text": "Different"}).status_code == 409
    assert client.post(f"/v1/cases/{other}", headers=pwa).status_code == 200
    result = client.get(f"/v1/messages/{operation}?case={case}", headers=pwa)
    assert result.json()["accepted"] is True
    assert client.get("/v1/history", headers=pwa).json()["messages"] == []


def test_linked_web_clients_resolve_the_same_departure_conflict(client, monkeypatch):
    from uuid import uuid4

    from services.api.viapol import catalog
    from tests.test_confirm_departure import NEXT, START, row

    case, widget = new_session(client, "widget")
    _, pwa = new_session(client, "pwa")
    assert link(client, widget, pwa, "pwa") == case
    nesvizh = row(START) | {"title": "Несвиж"}
    mir = row(NEXT) | {"title": "Мир", "route": "Мир", "key": "47"}
    moved = nesvizh | {"date": NEXT}
    monkeypatch.setattr(catalog, "refresh", lambda db, cfg: [nesvizh, mir, moved])
    with store.connect() as db:
        state = {"people": 2, "combine": True, "chosen": mir, "selected_departures": [nesvizh, mir]}
        db.execute("UPDATE cases SET state=%s WHERE id=%s", (Jsonb(state), case))

    def submit(headers, text):
        result = client.post("/v1/messages", headers=headers, json={
            "operation": str(uuid4()), "text": text, "case": case, "lang": "ru",
        })
        assert result.status_code == 200, result.text

    submit(widget, f"Перенести Несвиж на {NEXT}")
    history = client.get(f"/v1/history?case={case}", headers=pwa).json()
    assert [action["text"] for action in history["actions"]] == [f"Несвиж · {NEXT}", f"Мир · {NEXT}"]
    with store.connect() as db:
        current = db.execute("SELECT state FROM cases WHERE id=%s", (case,)).fetchone()["state"]
        assert current["selected_departures"] == [nesvizh, mir]
    submit(pwa, history["actions"][0]["action"])

    with store.connect() as db:
        current = db.execute("SELECT state FROM cases WHERE id=%s", (case,)).fetchone()["state"]
        assert [(card["title"], card["date"]) for card in current["selected_departures"]] == [("Несвиж", NEXT)]
        assert db.execute("SELECT count(*) AS n FROM transfers WHERE case_id=%s", (case,)).fetchone()["n"] == 1


def test_seen_requires_access_channel_and_preserves_first_display(client):
    case, widget = new_session(client, "widget")
    _, pwa = new_session(client, "pwa")
    link(client, widget, pwa, "pwa")
    with store.connect() as db:
        db.execute("INSERT INTO staff(chat) VALUES (701)")
        db.execute("UPDATE cases SET owner=701 WHERE id=%s", (case,))
        row = db.execute("""INSERT INTO messages(case_id,author,body,actor)
                          VALUES (%s,'staff','Ответ',701) RETURNING id""", (case,)).fetchone()
    payload = {"case": case, "channel": "widget", "shown_at": "2026-12-01T10:15:00+02:00", "offset_minutes": 120}
    seen = f"/v1/messages/{row['id']}/seen"
    assert client.post(seen, headers=pwa, json=payload).status_code == 403
    assert client.post(seen, headers=widget, json=payload).json()["recorded"]
    assert not client.post(seen, headers=widget, json=payload | {"shown_at": "2026-12-02T10:15:00+02:00"}).json()["recorded"]
    assert client.post(seen, headers=pwa, json=payload | {"channel": "pwa"}).json()["recorded"]
    with store.connect() as db:
        received = db.execute("SELECT channel,shown_at FROM web_receipts ORDER BY channel").fetchall()
    assert [r["channel"] for r in received] == ["pwa", "widget"]
    assert received[0]["shown_at"] == received[1]["shown_at"]


def test_expired_active_case_preserves_linked_access(client):
    first, widget = new_session(client, "widget")
    second, pwa = new_session(client, "pwa")
    link(client, pwa, widget, "widget")
    with store.connect() as db:
        db.execute("DELETE FROM cases WHERE id=%s", (second,))
    history = client.get("/v1/history", headers=widget)
    assert history.status_code == 200
    assert history.json()["case"] == first
    assert client.post(f"/v1/cases/{first}", headers=widget).status_code == 200


@pytest.mark.parametrize(("days", "admin_copy", "allowed"), [
    (179, False, True),
    (180, False, False),
    (364, True, True),
    (365, True, False),
])
def test_retention_blocks_expired_history_before_cleanup(client, days, admin_copy, allowed):
    current, pwa = new_session(client, "pwa")
    previous, widget = new_session(client, "widget")
    assert link(client, widget, pwa, "pwa") == previous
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


@pytest.mark.parametrize('web_channel', ['widget', 'pwa'])
@pytest.mark.parametrize('source', ['web', 'telegram'])
@pytest.mark.parametrize('lang', ['ru', 'en'])
def test_telegram_web_connection_requires_source_confirmation(client, web_channel, source, lang):
    chat = 1042
    web_case, headers = new_session(client, web_channel, lang)
    with store.connect() as db:
        cfg = store.config(db)
        cfg['channels']['public_bot_username'] = 'viapol_test_bot'
        db.execute('UPDATE settings SET value=%s', (Jsonb(cfg),))
        tg_case = store.channel_case(db, 'telegram', str(chat), lang)['id']
        case = web_case if source == 'web' else tg_case
        if source == 'web':
            store.message(db, case, 'tourist', 'Test route in Nesvizh')
        store.message(db, case, 'staff_note', 'Team only', public=False)

    def telegram(seq, text):
        return client.post('/internal/telegram/public/updates', json=update(seq, chat, text))

    def latest_tg_message():
        with store.connect() as db:
            return db.execute("""SELECT args FROM outbox WHERE bot='public' AND target=%s
                                  AND method='sendMessage' ORDER BY id DESC LIMIT 1""", (chat,)).fetchone()['args']

    if source == 'web':
        url = client.post('/v1/links', headers=headers, json={'target':'telegram'}).json()['url']
        payload = parse_qs(urlsplit(url).query)['start'][0]
        assert telegram(1, '/start ' + payload).status_code == 200
        code = latest_tg_message()['text'].split()[-1]
        assert 'Test route in Nesvizh' not in latest_tg_message()['text']
        assert client.post('/v1/links/confirm', headers=headers, json={'code':code}).json()['case'] == case
        linked = latest_tg_message()
        retry = client.post('/v1/links/confirm', headers=headers, json={'code':code})
        assert retry.status_code == 200 and retry.json()['case'] == case
        assert latest_tg_message() == linked
        _, unrelated = new_session(client, 'widget', lang)
        assert client.post('/v1/links/confirm', headers=unrelated, json={'code':code}).status_code == 410
        assert telegram(2, '/history').status_code == 200
        text = latest_tg_message()['text']
        assert ('You' if lang == 'en' else 'Вы') + ' · Test route in Nesvizh' in text
        assert 'Team only' not in text
    else:
        assert telegram(1, 'Test route in Nesvizh').status_code == 200
        buttons = latest_tg_message()['reply_markup']['inline_keyboard']
        website, app = (('Continue on the website', 'Continue in the app') if lang == 'en' else
                        ('Продолжить на сайте', 'Продолжить в приложении'))
        expected = {
            website: '/continue widget',
            app: '/continue pwa',
        }
        assert {button['text']: button['callback_data'] for row in buttons for button in row
                if button['callback_data'].startswith('/continue')} == expected
        staff = "Talk to Viapol staff" if lang == "en" else "Поговорить с сотрудником"
        assert [button["text"] for row in buttons for button in row
                if button["callback_data"] == "/staff"] == [staff]
        callback = {"id": "choose-channel", "from": {"id": chat},
                    "data": expected[website if web_channel == 'widget' else app],
                    "message": {"chat": {"id": chat, "type": "private"}}}
        response = client.post('/internal/telegram/public/updates',
                               json={"update_id": 2, "callback_query": callback})
        assert response.json() == {"stored": True}
        token = urlsplit(latest_tg_message()['text']).fragment.removeprefix('continue=')
        claim = client.post('/v1/links/claim', headers=headers, json={'target':web_channel,'token':token})
        assert claim.status_code == 200
        assert client.get(f'/v1/history?case={case}', headers=headers).status_code == 403
        assert telegram(3, '/confirm ' + claim.json()['code']).status_code == 200
        history = client.get('/v1/history', headers=headers).json()
        assert history['case'] == case
        assert [msg['body'] for msg in history['messages'] if msg['author'] == 'tourist'] == [
            'Test route in Nesvizh']


def test_browser_origin_follows_saved_settings_without_restart(client):
    origin = 'http://widget.example.test:8020'
    headers = {'Origin':origin, 'Access-Control-Request-Method':'POST'}
    assert client.options('/v1/sessions', headers=headers).status_code == 400
    with store.connect() as db:
        cfg = store.config(db)
        cfg['web']['origins'] = [origin]
        db.execute('UPDATE settings SET value=%s', (Jsonb(cfg),))
    allowed = client.options('/v1/sessions', headers=headers)
    assert allowed.status_code == 200
    assert allowed.headers['Access-Control-Allow-Origin'] == origin
