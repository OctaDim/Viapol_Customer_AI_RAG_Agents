"""Catalog progress during real graph turns, with the site and Telegram isolated."""
import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from threading import Event, Lock
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
import pytest
from psycopg.types.json import Jsonb

from services.api.viapol import (
    catalog,
    catalog_progress,
    dialogue,
    domain_mcp,
    ingress,
    store,
)
from services.api.viapol.app import app
from tests.test_case_context import incoming
from tests.test_case_context import tools as tools  # noqa: PLC0414
from tests.test_confirm_departure import START
from tests.test_dialogue_graph import DAY, observation
from tests.test_model_privacy import configure_telegram_models
from tests.test_telegram_isolation import client as client  # noqa: PLC0414
from tests.test_telegram_isolation import mock_model, update
from tests.test_web_journey import new_session
from tests.test_web_ui import ApiFixture
from tests.test_web_ui import browser as browser  # noqa: PLC0414
from tests.test_web_ui import web_servers as web_servers  # noqa: PLC0414

SOURCE = "https://viapol.by/test"
TEXT = {"ru": f"Хочу на экскурсию на {START} 2 человека",
        "en": f"Find a tour for 2 people on {START}"}
LABELS = {
    "ru": "Проверяю ваш запрос…",
    "en": "Checking your request…",
}


@pytest.fixture
def held_catalog(client, monkeypatch):
    started, release_source, reading, release_saved = (Event() for _ in range(4))
    source_result = {"reachable": True}
    published = (
        '<html><tr class="tourTrbelassmb"><td><a id="VApublish_ahref_t45" href="/tour.htm">Несвиж</a>'
        f'<div id="VApublish_pldc_{START}">5</div><td class=tourTdbelassmb5>Несвиж'
        '<td class=tourTdbelassmb6>180</html>'
    )
    request = httpx.Request("GET", SOURCE)
    with store.connect() as db:
        cfg = store.config(db) | {"source": {"test": SOURCE}}
        db.execute("UPDATE settings SET value=%s", (Jsonb(cfg),))
        db.execute("INSERT INTO snapshots(source,checked,rows) VALUES (%s,now(),%s)",
                   (SOURCE, Jsonb(catalog.parse_page(published, SOURCE))))

    def source(url, **_):
        assert url == SOURCE
        started.set()
        assert release_source.wait(25)
        if source_result["reachable"]:
            return httpx.Response(200, text=published, request=request)
        raise httpx.ConnectError("site unavailable", request=request)

    original_snapshot_rows = catalog.snapshot_rows

    def snapshot_rows(*args, **kwargs):
        if kwargs.get("cached"):
            reading.set()
            assert release_saved.wait(25)
        return original_snapshot_rows(*args, **kwargs)

    monkeypatch.setattr("viapol_mcp.site.fetch", source)
    monkeypatch.setattr(catalog, "snapshot_rows", snapshot_rows)
    yield source_result, started, release_source, reading, release_saved


async def first_sse_progress(headers, case):
    """Open the actual ASGI endpoint and close after its first progress event."""
    disconnected = asyncio.Event()
    messages = []

    async def receive():
        await disconnected.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        body = message.get("body", b"").decode()
        if body.startswith("event: progress\n"):
            messages.append(json.loads(body.split("data: ")[1]))
            disconnected.set()

    scope = {"type": "http", "http_version": "1.1", "asgi": {"spec_version": "2.3"},
             "method": "GET", "scheme": "http", "path": "/v1/events",
             "query_string": f"case={case}".encode(),
             "headers": [(key.lower().encode(), value.encode()) for key, value in headers.items()]}
    await asyncio.wait_for(app(scope, receive, send), 15)
    return messages[0]


@pytest.mark.parametrize("channel", ["pwa", "widget"])
@pytest.mark.parametrize("lang", ["ru", "en"])
@pytest.mark.parametrize("reachable", [True, False])
def test_web_progress_restores_phase_operation_and_request(client, held_catalog, channel, lang, reachable):
    config, started, release_source, reading, release_saved = held_catalog
    config["reachable"] = reachable
    case, headers = new_session(client, channel, lang)
    operation = str(uuid4())

    def history():
        return client.get(f"/v1/history?case={case}", headers=headers).json()

    def send():
        return client.post("/v1/messages", headers=headers, json={
            "case": case, "operation": operation, "text": TEXT[lang], "lang": lang,
        })

    with ThreadPoolExecutor() as pool:
        processing = pool.submit(send)
        try:
            assert started.wait(15)
            pending = history()
            request, = pending["messages"]
            assert request["body"] == TEXT[lang]
            progress = {"phase": "searching", "operation": operation, "request": request["id"]}
            assert pending.get("progress") == progress
            assert asyncio.run(first_sse_progress(headers, case)) == progress
            release_source.set()
            if not reachable:
                assert reading.wait(15)
                progress["phase"] = "saved_schedule"
                assert history()["progress"] == progress
                assert asyncio.run(first_sse_progress(headers, case)) == progress
        finally:
            release_source.set()
            release_saved.set()
        assert processing.result().status_code == 200

    result = history()
    assert result["progress"] == {"phase": "idle", "operation": None, "request": None}
    assert result["options"][0]["date"] == START
    assert result["options"][0]["cached"] == (not reachable)
    assert bool(result["options"][0]["checked"])
    assert reading.is_set() is (not reachable)
    assert all(message["body"] != LABELS[lang] for message in result["messages"])


def telegram_command(client):
    return client.post("/internal/telegram/public/next").json()


def resolve_telegram(client, command, *, message_id=None, outcome=None):
    path = f"/internal/telegram/public/{command['id']}"
    body = {"lease": command["lease"]}
    assert client.post(path + "/begin", json=body).json() == {"send": True}
    if outcome:
        response = client.post(path + "/fail", json=body | {"outcome": outcome})
    else:
        if message_id is None and command["method"] in {"sendMessage", "sendPhoto"}:
            message_id = 1000 + command["id"]
        response = client.post(path + "/ack", json=body | {"message_id": message_id})
    assert response.status_code == 200, response.text


@pytest.mark.parametrize("channel", ["telegram", "pwa", "widget"])
@pytest.mark.parametrize("lang", ["ru", "en"])
def test_status_precedes_controller_and_survives_model_switch(client, tools, monkeypatch, channel, lang):
    configure_telegram_models()
    checking, checked, fallback, release = (Event() for _ in range(4))
    calls = []

    def model(settings, role, instruction, content):
        calls.append(role)
        if role == "controller":
            checking.set()
            assert checked.wait(15)
            return "SAFE"
        if role == "primary":
            return dialogue.turn_limits.Failure("timeout")
        fallback.set()
        assert release.wait(15)
        return json.dumps({"intent": "plan", "people": 2, "date_options": [{"start": DAY, "end": DAY}]})

    monkeypatch.setattr(dialogue.privacy, "entity_spans", lambda *args: [])
    mock_model(monkeypatch, model)
    monkeypatch.setattr(domain_mcp, "catalog_for_period", lambda query: observation())
    text = f"Нас двое на {DAY}" if lang == "ru" else f"Two people on {DAY}"
    operation = str(uuid4())
    with ThreadPoolExecutor() as pool:
        if channel == "telegram":
            with store.connect() as db:
                case = store.channel_case(db, channel, "51", lang)["id"]
            response = pool.submit(client.post, "/internal/telegram/public/updates", json=update(1, 51, text))
        else:
            case, headers = new_session(client, channel, lang)
            response = pool.submit(client.post, "/v1/messages", headers=headers, json={
                "case": case, "lang": lang, "text": text, "operation": operation,
            })
        try:
            assert checking.wait(10)
            if channel == "telegram":
                status = telegram_command(client)
                assert status.get("args") == {"chat_id": 51, "text": LABELS[lang]}
                resolve_telegram(client, status, message_id=43)
            else:
                initial = asyncio.run(first_sse_progress(headers, case))
                assert initial["phase"] == "searching" and initial["operation"] == operation
            checked.set()
            assert fallback.wait(10)
            assert calls == ["controller", "primary", "fallback"]
            if channel == "telegram":
                assert not telegram_command(client)
            else:
                pending = client.get("/v1/history", headers=headers).json()
                assert pending["progress"] == initial and not pending["options"] and not pending["draft"]
                assert [row["body"] for row in pending["messages"]] == [text]
        finally:
            checked.set()
            release.set()
        assert response.result().is_success

    if channel == "telegram":
        cleanup = telegram_command(client)
        assert cleanup["method"] == "deleteMessage" and cleanup["args"]["message_id"] == 43
        resolve_telegram(client, cleanup)
        assert telegram_command(client)["args"]["text"] != LABELS[lang]
    else:
        result = client.get("/v1/history", headers=headers).json()
        assert result["progress"]["phase"] == "idle" and result["options"][0]["date"] == DAY
        request, reply, card = result["messages"]
        assert request["body"] == text and reply["author"] == "ai" and reply["body"] != LABELS[lang]
        assert card["author"] == "ai" and DAY in card["body"]


@pytest.mark.parametrize("expired", [False, True])
@pytest.mark.parametrize("late_receipt", [False, True])
def test_retry_keeps_one_status_and_rejects_stale_attempt(client, expired, late_receipt):
    item = incoming()
    with store.connect() as db:
        case = db.execute("SELECT * FROM cases WHERE id=%s", (item["case_id"],)).fetchone()
        catalog_progress.report(db, case, item, "searching")
    status = telegram_command(client)
    path = f"/internal/telegram/public/{status['id']}"
    receipt = {"lease": status["lease"]}
    assert client.post(path + "/begin", json=receipt).json() == {"send": True}

    def acknowledge():
        assert client.post(path + "/ack", json=receipt | {"message_id": 15}).json() == {"sent": True}

    if not late_receipt:
        acknowledge()
    if expired:
        with store.connect() as db:
            db.execute("UPDATE inbox SET attempt_until=now()")
    else:
        ingress.fail(item)
        with store.connect() as db:
            db.execute("UPDATE inbox SET next_attempt=NULL")
    if late_receipt:
        acknowledge()
    retry = ingress.claim("public")
    assert retry["attempt_id"] != item["attempt_id"]
    with store.connect() as db:
        catalog_progress.report(db, case, retry, "searching")
        catalog_progress.report(db, case, item, "saved_schedule")
        catalog_progress.finish(db, item)
        assert catalog_progress.current(db, case["id"])["phase"] == "searching"
    assert not telegram_command(client)
    with store.connect() as db:
        ingress.complete(db, retry)
    cleanup = telegram_command(client)
    assert cleanup["method"] == "deleteMessage" and cleanup["args"]["message_id"] == 15
    resolve_telegram(client, cleanup)
    assert not telegram_command(client)


def test_exhausted_attempt_removes_the_status_before_the_delay_notice(client):
    item = incoming()
    with store.connect() as db:
        case = db.execute("SELECT * FROM cases WHERE id=%s", (item["case_id"],)).fetchone()
        catalog_progress.report(db, case, item, "searching")
        db.execute("UPDATE inbox SET attempts=%s", (store.config(db)["telegram_ingress"]["max_processing_attempts"],))
    resolve_telegram(client, telegram_command(client), message_id=13)
    ingress.fail(item)
    cleanup = telegram_command(client)
    assert cleanup["method"] == "deleteMessage" and cleanup["args"]["message_id"] == 13
    resolve_telegram(client, cleanup)
    assert "Ответ задерживается" in telegram_command(client)["args"]["text"]
    with store.connect() as db:
        assert catalog_progress.current(db, case["id"])["phase"] == "delayed"


@pytest.mark.parametrize("lang", ["ru", "en"])
@pytest.mark.parametrize("reachable", [True, False])
def test_telegram_updates_one_temporary_status_and_removes_it(client, held_catalog, lang, reachable):
    config, started, release_source, reading, release_saved = held_catalog
    config["reachable"] = reachable
    with store.connect() as db:
        case = store.channel_case(db, "telegram", "205", lang)
        db.execute("UPDATE cases SET state=%s WHERE id=%s", (Jsonb({"manual": True}), case["id"]))

    def send():
        return client.post("/internal/telegram/public/updates", json=update(49, 205, TEXT[lang]))

    message_id = 414
    with ThreadPoolExecutor() as pool:
        processing = pool.submit(send)
        try:
            assert started.wait(15)
            searching = telegram_command(client)
            assert searching.get("method") == "sendMessage", searching
            assert searching["args"] == {"chat_id": 205, "text": LABELS[lang]}
            resolve_telegram(client, searching, message_id=message_id)
            release_source.set()
            if not reachable:
                assert reading.wait(15)
                assert not telegram_command(client)
        finally:
            release_source.set()
            release_saved.set()
        assert processing.result().status_code == 200

    methods = []
    while command := telegram_command(client):
        methods.append(command["method"])
        if command["method"] == "deleteMessage":
            assert command["args"] == {"chat_id": 205, "message_id": message_id}
        resolve_telegram(client, command)
    assert methods.count("deleteMessage") == 1
    assert "sendMessage" in methods or "sendPhoto" in methods
    assert "editMessageText" not in methods
    with store.connect() as db:
        history = db.execute("SELECT body FROM messages WHERE public").fetchall()
    assert all(message["body"] != LABELS[lang] for message in history)


def test_replaced_web_operation_keeps_new_progress_after_late_fallback(client, held_catalog, monkeypatch):
    _, _, release_source, _, release_saved = held_catalog
    release_source.set()
    release_saved.set()
    from viapol_mcp.site import fetch as source
    first_started, second_started = Event(), Event()
    release_first, release_second = Event(), Event()
    guard = Lock()

    def delayed(url, **options):
        with guard:
            first = not first_started.is_set()
            (first_started if first else second_started).set()
        if first:
            assert release_first.wait(25)
            raise httpx.ConnectError("late failure of the old search")
        assert release_second.wait(25)
        return source(url, **options)

    monkeypatch.setattr("viapol_mcp.site.fetch", delayed)
    case, headers = new_session(client, "widget")
    original, replacement = str(uuid4()), str(uuid4())
    correction = "Теперь нас 3 человека"

    def post(text, operation):
        result = client.post("/v1/messages", headers=headers, json={
            "case": case, "operation": operation, "text": text, "lang": "ru",
        })
        assert result.status_code == 200, result.text

    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(post, TEXT["ru"], original)
        try:
            assert first_started.wait(15)
            assert asyncio.run(first_sse_progress(headers, case))["operation"] == original
            second = pool.submit(post, correction, replacement)
            assert second_started.wait(15)
            initial = client.get("/v1/history", headers=headers).json()
            request = next(record for record in initial["messages"] if record["body"] == correction)
            expected = {"phase": "searching", "operation": replacement, "request": request["id"]}
            assert initial["progress"] == expected
            release_first.set()
            first.result()
            assert asyncio.run(first_sse_progress(headers, case)) == expected
        finally:
            release_first.set()
            release_second.set()
        second.result()
    assert client.get("/v1/history", headers=headers).json()["progress"]["phase"] == "idle"
    with store.connect() as db:
        assert db.execute("SELECT state FROM cases WHERE id=%s", (case,)).fetchone()["state"]["people"] == 3


def test_late_telegram_send_receipt_cleans_its_status_without_holding_the_result(client, held_catalog):
    _, started, release_source, _, release_saved = held_catalog
    with store.connect() as db:
        case = store.channel_case(db, "telegram", "206", "ru")
        db.execute("UPDATE cases SET state=%s WHERE id=%s", (Jsonb({"manual": True}), case["id"]))

    def send():
        return client.post("/internal/telegram/public/updates", json=update(50, 206, TEXT["ru"]))

    with ThreadPoolExecutor() as pool:
        processing = pool.submit(send)
        try:
            assert started.wait(15)
            searching = telegram_command(client)
            path = f"/internal/telegram/public/{searching['id']}"
            body = {"lease": searching["lease"]}
            assert client.post(path + "/begin", json=body).json() == {"send": True}
        finally:
            release_source.set()
            release_saved.set()
        assert processing.result().status_code == 200

    result = telegram_command(client)
    assert result["method"] in {"sendMessage", "sendPhoto"}
    assert result["id"] != searching["id"]
    resolve_telegram(client, result)

    for _ in range(2):
        assert client.post(path + "/ack", json=body | {"message_id": 511}).json() == {"sent": True}
    methods = []
    while command := telegram_command(client):
        methods.append(command["method"])
        if command["method"] == "deleteMessage":
            assert command["args"] == {"chat_id": 206, "message_id": 511}
            resolve_telegram(client, command, outcome="unknown")
        else:
            resolve_telegram(client, command)
    assert methods.count("deleteMessage") == 1
    assert "editMessageText" not in methods
    assert client.post("/internal/telegram/public/updates", json=update(51, 206, "/start")).status_code == 200
    following = telegram_command(client)
    assert following["method"] == "sendMessage"
    assert following["args"]["text"].startswith("Бот запущен.")


@pytest.mark.parametrize("channel", ["pwa", "widget"])
@pytest.mark.parametrize("lang", ["ru", "en"])
def test_web_status_restores_history_and_follows_sse(browser, web_servers, channel, lang):
    from playwright.sync_api import expect

    case, token, operation = 102, "session-102", str(uuid4())
    fixture = ApiFixture()
    fixture.sessions[token] = {case}
    fixture.active[token] = case
    fixture.message(case, "tourist", TEXT[lang])
    searching = {"phase": "searching", "operation": operation, "request": 1}
    saved = searching | {"phase": "saved_schedule"}
    idle = {"phase": "idle", "operation": None, "request": None}
    headers = {"Access-Control-Allow-Origin": "*"}
    progress = searching
    waiting = []

    def route_api(route, request):
        url = urlsplit(request.url)
        if url.netloc != "viapol-api.test" or request.method == "OPTIONS":
            fixture.route(route, request)
        elif url.path == "/v1/history":
            route.fulfill(headers=headers, json={
                "case": case, "lang": lang, "progress": progress, "settings": fixture.settings,
                "messages": fixture.messages[case], "options": [],
            })
        elif url.path == "/v1/events":
            waiting.append(route)
        else:
            fixture.handle(route, request)

    def publish(state, body=""):
        nonlocal progress
        progress = state
        waiting.pop(0).fulfill(headers=headers, content_type="text/event-stream",
                               body=body + f"event: progress\ndata: {json.dumps(state)}\n\n")

    with browser.new_context(service_workers="block") as context:
        context.route("**/*", route_api)
        context.add_init_script(
            f"localStorage.setItem('viapol:{channel}:token', {json.dumps(json.dumps(token))});"
            f"localStorage.setItem('viapol:{channel}:lang', {json.dumps(json.dumps(lang))});"
        )
        page = context.new_page()
        page.set_default_timeout(8000)
        with page.expect_request(lambda request: "/v1/events?" in request.url and request.method == "GET"):
            response = page.goto(web_servers[channel])
            assert response and response.ok
            assert urlsplit(page.url).netloc == urlsplit(web_servers[channel]).netloc
            view = page
            if channel == "widget":
                page.get_by_role("button", name="Подобрать поездку").click()
                view = page.frame_locator("iframe")
            view.get_by_text(LABELS[lang], exact=True).wait_for()
            view.locator('article[data-id="1"]').filter(has_text=TEXT[lang]).wait_for()
        with page.expect_request(lambda request: "/v1/events?" in request.url and request.method == "GET"):
            publish(saved)
            expect(view.locator("#status")).to_have_text(LABELS[lang])
        page.evaluate("0")  # Dispatch the intercepted reconnect before fulfilling it.
        for phase, label in (
            ("checking", "Проверка продолжается…" if lang == "ru" else "Still checking…"),
            ("checking_program", "Проверяю программу поездки…" if lang == "ru" else "Checking the itinerary…"),
            ("still_checking", "Проверка занимает больше времени…" if lang == "ru" else "This check is taking longer…"),
        ):
            with page.expect_request(lambda request: "/v1/events?" in request.url and request.method == "GET"):
                publish(searching | {"phase": phase})
                expect(view.locator("#status")).to_have_text(label)
                expect(view.locator("#status")).to_be_visible()
                assert view.locator("#status").evaluate("(s) => s.scrollWidth <= s.clientWidth")
            page.evaluate("0")
        reply = {"id": 2, "author": "ai", "body": "Нашёл выезд." if lang == "ru" else "Found a departure."}
        publish(idle, f"id: 2\ndata: {json.dumps(reply)}\n\n")
        view.locator('article[data-id="2"]').filter(has_text=reply["body"]).wait_for()
        expect(view.locator("#status")).to_have_text("")


def test_unknown_status_is_not_duplicated_by_recovery_and_accepts_late_receipt(client):
    item = incoming()
    with store.connect() as db:
        case = db.execute("SELECT * FROM cases WHERE id=%s", (item["case_id"],)).fetchone()
        catalog_progress.report(db, case, item, "searching")
    cmd = telegram_command(client)
    path = f"/internal/telegram/public/{cmd['id']}"
    receipt = {"lease": cmd["lease"]}
    assert client.post(path + "/begin", json=receipt).json()["send"]
    assert client.post(path + "/fail", json=receipt | {"outcome": "unknown"}).json()["recorded"]
    ingress.fail(item)
    with store.connect() as db:
        db.execute("UPDATE inbox SET next_attempt=NULL")
    retry = ingress.claim("public")
    with store.connect() as db:
        catalog_progress.report(db, case, retry, "searching")
    assert not telegram_command(client)
    assert client.post(path + "/ack", json=receipt | {"message_id": 125}).json()["sent"]
    with store.connect() as db:
        ingress.complete(db, retry)
    cleanup = telegram_command(client)
    assert cleanup["method"] == "deleteMessage" and cleanup["args"]["message_id"] == 125


def test_updates_at_thresholds_change_only_existing_message(client):
    item = incoming()
    with store.connect() as db:
        case = db.execute("SELECT * FROM cases WHERE id=%s", (item["case_id"],)).fetchone()
        catalog_progress.report(db, case, item, "searching")
        timeouts = store.config(db)["timeouts"]
    resolve_telegram(client, telegram_command(client), message_id=123)
    with store.connect() as db:
        db.execute("UPDATE cases SET lang='en' WHERE id=%s", (case["id"],))
    for elapsed, expected in ((14.99, None), (15, "checking"), (29.99, None), (30, "checking_program"),
                              (59.99, None), (60, "still_checking"), (90, None)):
        with store.connect() as db:
            catalog_progress.checkpoint(db, case, item, timeouts, elapsed, "read_program")
            if expected:
                assert catalog_progress.current(db, case["id"])["phase"] == expected
        command = telegram_command(client)
        if expected:
            assert command["method"] == "editMessageText" and command["args"]["message_id"] == 123
            assert command["args"]["text"] == catalog_progress.UPDATES[expected]["en"]
            resolve_telegram(client, command)
        else:
            assert not command
    with store.connect() as db:
        ingress.complete(db, item)
        catalog_progress.checkpoint(db, case, item, timeouts, 60, "read_catalog")
    cleanup = telegram_command(client)
    assert cleanup["method"] == "deleteMessage"
    resolve_telegram(client, cleanup)
    assert not telegram_command(client)


def test_running_monitor_reads_the_active_step_and_stops_with_turn(client, monkeypatch):
    from time import monotonic

    from services.api.viapol import diagnostics, turn_limits

    item = incoming()
    with store.connect() as db:
        case = db.execute("SELECT * FROM cases WHERE id=%s", (item["case_id"],)).fetchone()
        catalog_progress.report(db, case, item, "searching")
        cfg = store.config(db)
    timeouts = cfg["timeouts"] | {"dialogue_progress_seconds": 1, "dialogue_detail_seconds": 2,
                                  "dialogue_wait_seconds": 3}
    finished = Event()
    observed = []
    report = catalog_progress.report

    def observe(db, case, item, phase):
        report(db, case, item, phase)
        observed.append(phase)
        if phase == "still_checking":
            finished.set()

    monkeypatch.setattr(catalog_progress, "report", observe)
    with diagnostics.processing(item), turn_limits.scope(cfg) as budget:
        diagnostics.record("read_program", "", monotonic(), "received", kind="tool")
        with catalog_progress.monitor(case, item, timeouts, budget):
            assert finished.wait(6)
    assert observed == ["checking", "checking_program", "still_checking"]
    with store.connect() as db:
        # observe() fires inside the monitor transaction. Synchronize on the
        # inbox lock before reading the committed phase, as completion does.
        assert ingress.held(db, item)
        assert catalog_progress.current(db, case["id"])["phase"] == "still_checking"
        ingress.complete(db, item)
        assert catalog_progress.current(db, case["id"])["phase"] == "idle"
