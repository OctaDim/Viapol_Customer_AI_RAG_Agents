"""Browser acceptance for independent widget and PWA packages, with a local API fixture."""
import json
import os
import re
import shutil
import subprocess
import sys
import time
from contextlib import ExitStack
from datetime import datetime
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4
from zoneinfo import ZoneInfo

import httpx
import psycopg
import pytest
from psycopg import sql

from tests.test_telegram_processes import TOKENS, Providers, free_port, start_process
from tests.test_telegram_processes import test_providers as provider_server

ROOT = Path(__file__).resolve().parents[1]
API_ORIGIN = "http://viapol-api.test"


def wait_ready(url):
    deadline = time.monotonic() + 45
    while time.monotonic() < deadline:
        try:
            if httpx.get(url, timeout=1, trust_env=False).is_success:
                return
        except httpx.TransportError:
            pass
        time.sleep(0.08)
    pytest.fail(f"HTTP service did not become ready: {url}")


def start_web_servers(stack, api_url):
    servers = {}
    for role in ("widget", "pwa"):
        port = free_port()
        folder = ROOT / "services" / role
        env = dict(os.environ, PORT=str(port), VIAPOL_API_URL=api_url, VIAPOL_BIND="127.0.0.1")
        process = subprocess.Popen(
            [sys.executable, str(folder / "main.py")], cwd=folder, env=env,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        stack.callback(process.wait, 5)
        stack.callback(process.terminate)
        origin = f"http://127.0.0.1:{port}"
        servers[role] = origin
        wait_ready(origin + "/runtime.json")
    return servers


@pytest.fixture
def web_servers():
    with ExitStack() as stack:
        yield start_web_servers(stack, API_ORIGIN)

@pytest.fixture
def browser():
    playwright = pytest.importorskip("playwright.sync_api")
    with playwright.sync_playwright() as tools:
        path = Path(os.environ.get("VIAPOL_TEST_CHROMIUM", tools.chromium.executable_path))
        if not path.is_file():
            pytest.skip("Set VIAPOL_TEST_CHROMIUM to the installed Chromium executable")
        with tools.chromium.launch(executable_path=str(path), args=["--no-sandbox"]) as chromium:
            yield chromium


class ApiFixture:
    def __init__(self):
        self.settings = {"show_website_link": False, "pending_message_ttl_hours": 24}
        self.sessions = {}
        self.active = {}
        self.messages = {}
        self.options = {}
        self.operations = {}
        self.calls = []
        self.attempts = []
        self.receipts = []
        self.next_message_id = 1
        self.drop_receipt_once = False
        self.drop_request_once = False

    def message(self, case, author, body):
        record = {"id": self.next_message_id, "author": author, "body": body}
        self.next_message_id += 1
        self.messages.setdefault(case, []).append(record)

    def fixture_options(self):
        return [
            {"key": "a", "title": "Несвиж", "route": "Замок", "date": "2027-04-01",
             "price": "100 BYN", "seats": "6", "duration_days": 1, "url": "https://viapol.by/tour-a"},
            {"key": "b", "title": "Мир", "route": "Несвиж и Мир", "date": "2027-04-02",
             "price": "125 BYN", "seats": "4", "duration_days": 1},
        ]

    def handle(self, route, request):
        headers = {
            "Access-Control-Allow-Origin": "*",
            "Access-Control-Allow-Methods": "GET,POST,OPTIONS",
            "Access-Control-Allow-Headers": "Authorization, Content-Type, X-Viapol-Channel",
        }

        def reply(data, status=200):
            route.fulfill(status=status, headers=headers, content_type="application/json", body=json.dumps(data))

        if request.method == "OPTIONS":
            route.fulfill(status=204, headers=headers)
            return

        url = urlsplit(request.url)
        parameters = parse_qs(url.query)
        token = request.headers.get("authorization", "").removeprefix("Bearer ")
        path = url.path
        body = request.post_data_json or {}
        if path == "/v1/sessions":
            case_id = len(self.sessions) + 100
            token = f"session-{case_id}"
            self.sessions[token] = {case_id}
            self.active[token] = case_id
            reply({"case": case_id, "token": token})
            return
        if token not in self.sessions:
            reply({}, 401)
            return

        case = int(parameters.get("case", [body.get("case", self.active[token])])[0])
        if case not in self.sessions[token]:
            reply({}, 403)
            return
        after = int(parameters.get("after", [0])[0])
        messages = [record for record in self.messages.get(case, []) if record["id"] > after]

        if path == "/v1/history":
            reply({"case": case, "messages": messages, "options": self.options.get(case, []), "settings": self.settings})
        elif path == "/v1/events":
            body = "".join(f"id: {message['id']}\ndata: {json.dumps(message)}\n\n" for message in messages)
            route.fulfill(status=200, headers=headers, content_type="text/event-stream", body=body)
        elif path == "/v1/cases":
            reply(sorted(self.sessions[token]))
        elif path.startswith("/v1/cases/"):
            requested = int(path.rsplit("/", 1)[1])
            if requested not in self.sessions[token]:
                reply({}, 403)
            else:
                self.active[token] = requested
                reply({"case": requested})
        elif path == "/v1/messages":
            self.attempts.append(body["operation"])
            if self.drop_request_once:
                self.drop_request_once = False
                route.abort()
                return
            lookup = case, body["operation"]
            self.calls.append(dict(body))
            if lookup not in self.operations:
                self.operations[lookup] = True
                self.message(case, "tourist", body["text"])
                if body["text"].startswith("pick:"):
                    self.message(case, "ai", "Запрос передан." if body["lang"] == "ru" else "Sent to staff.")
                else:
                    self.options[case] = self.fixture_options()
                    self.message(case, "ai", "Вот варианты." if body["lang"] == "ru" else "Here are matching trips.")
            if self.drop_receipt_once:
                self.drop_receipt_once = False
                route.abort()
            else:
                reply({"accepted": True})
        elif path.endswith("/seen"):
            self.receipts.append((int(path.split("/")[-2]), body))
            reply({"recorded": True})
        elif path.startswith("/v1/messages/"):
            reply({"accepted": (case, path.rsplit("/", 1)[1]) in self.operations})
        else:
            reply({}, 404)

    def install(self, context):
        context.route("**/*", self.route)

    def route(self, route, request):
        url = urlsplit(request.url)
        if url.netloc == "viapol-api.test":
            self.handle(route, request)
        elif url.hostname == "127.0.0.1":
            route.continue_()
        else:
            route.abort()


def test_pwa_english_comparison_and_lost_receipt(browser, web_servers):
    fixture = ApiFixture()
    fixture.drop_receipt_once = True
    with browser.new_context(service_workers="block") as context:
        fixture.install(context)
        page = context.new_page()
        page.goto(web_servers["pwa"])
        page.get_by_label("Язык").select_option("en")
        assert page.locator("#manual, #params, #links").count() == 0
        send_text(page, "Your message", "Send", "Four people in Nesvizh on April 1")
        page.get_by_role("heading", name="Trip options").wait_for()
        page.reload()
        page.get_by_role("button", name="Compare").click()
        assert page.get_by_role("table").get_by_text("125 BYN").is_visible()
        assert len(fixture.calls) == 1
        assert fixture.calls[0]["lang"] == "en"
        assert page.get_by_text("Visit the Viapol website").count() == 0
        assert page.locator("#history article.tourist").count() == 1


@pytest.mark.parametrize("channel", ["pwa", "widget"])
def test_unsent_text_lives_only_in_open_chat_and_sent_text_recovers(browser, web_servers, channel):
    from playwright.sync_api import expect

    fixture = ApiFixture()
    with browser.new_context(viewport={"width": 390, "height": 700}, service_workers="block") as context:
        fixture.install(context)

        def opened():
            page = context.new_page()
            page.goto(web_servers[channel])
            view = page
            if channel == "widget":
                opener = page.get_by_role("button", name="Подобрать поездку")
                opener.focus()
                page.keyboard.press("Enter")
                bounds = page.locator("iframe").bounding_box()
                assert bounds and bounds["width"] == 390 and bounds["height"] == 700
                view = page.frame_locator("iframe")
            view.locator("body[data-ready]").wait_for()
            return page, view

        page, view = opened()
        composer = view.get_by_role("textbox", name="Ваше сообщение")
        context.set_offline(True)
        composer.fill("Неотправленный текст")
        context.set_offline(False)
        expect(composer).to_have_value("Неотправленный текст")
        assert not fixture.calls
        if channel == "widget":
            view.get_by_role("button", name="Свернуть").click()
            opener = page.get_by_role("button", name="Подобрать поездку")
            assert opener.evaluate("(button) => button.getRootNode().activeElement === button")
            opener.click()
            expect(composer).to_have_value("")
        composer.fill("Черновик перед закрытием страницы")
        page.close()
        page, view = opened()
        composer = view.get_by_role("textbox", name="Ваше сообщение")
        expect(composer).to_have_value("")
        assert view.locator("#manual, #links, #params").count() == 0
        context.set_offline(True)
        send_text(view, "Ваше сообщение", "Отправить", "Несвиж, нас четверо")
        expect(view.locator("#pending")).to_contain_text("Ожидает отправки")
        assert not fixture.calls
        page.close()
        context.set_offline(False)
        fixture.drop_request_once = True
        page, view = opened()
        view.get_by_text("Вот варианты.").wait_for()
        assert len(fixture.calls) == 1
        assert fixture.attempts == [fixture.calls[0]["operation"]] * 2
        case = fixture.calls[0]["case"]
        if channel == "widget":
            assert fixture.calls[0]["context"] == "https://viapol.by/assembly/1.1.1.htm"
        fixture.message(case, "staff", "Встречаемся у вокзала.")
        view.get_by_text("Встречаемся у вокзала.").wait_for()
        assert fixture.receipts == []
        assert view.locator("#pending article").count() == 0


@pytest.mark.parametrize("channel", ["pwa", "widget"])
@pytest.mark.parametrize("expired", [False, True])
def test_pending_message_respects_expiry_and_preserves_legacy_send_queue(browser, web_servers, channel, expired):
    from playwright.sync_api import expect

    fixture = ApiFixture()
    token, case, other, operation = "fixture-session", 102, 103, str(uuid4())
    fixture.sessions[token] = {case, other}
    fixture.active[token] = other
    prefix = f"viapol:{channel}:"
    age = 24 * 3_600_000 - (0 if expired else 60_000)
    with browser.new_context(service_workers="block") as context:
        fixture.install(context)
        context.add_init_script(f"""
            if (!localStorage.getItem('{prefix}token')) {{
                localStorage.setItem('{prefix}token', JSON.stringify('{token}'));
                localStorage.setItem('{prefix}activeCase', '{other}');
                localStorage.setItem('{prefix}pending', JSON.stringify({{
                    '{operation}': {{text: 'Нас будет четверо', lang: 'ru', case: {case}, createdAt: Date.now() - {age}}}
                }}));
                for (const key of ['drafts','seen','receipts']) localStorage.setItem('{prefix}' + key, '{{"old":true}}');
            }}
        """)
        page = context.new_page()
        page.goto(web_servers[channel])
        view = page
        if channel == "widget":
            page.get_by_role("button", name="Подобрать поездку").click()
            view = page.frame_locator("iframe")
        switch = view.locator("#case-switch")
        expect(switch).to_have_value(str(other))
        assert fixture.calls == []
        assert view.locator("#pending article").count() == 0
        switch.select_option(str(case))
        if expired:
            expect(view.locator("#status")).to_contain_text("Введите его заново")
            assert fixture.calls == []
        else:
            expect(view.locator("#history")).to_contain_text("Нас будет четверо")
            assert [(call["case"], call["operation"]) for call in fixture.calls] == [(case, operation)]
        storage = view.locator("body").evaluate(f"""() => ['drafts','seen','receipts'].every(
            key => localStorage.getItem('{prefix}' + key) === null
        ) && Object.keys(JSON.parse(localStorage.getItem('{prefix}pending'))).length === 0""")
        assert storage


def send_text(page, label, button, text):
    page.get_by_role("textbox", name=label).fill(text)
    page.get_by_role("button", name=button, exact=True).click()


@pytest.fixture
def dialogue_services(tmp_path):
    dsn = os.getenv("VIAPOL_TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("Requires an isolated VIAPOL_TEST_DATABASE_URL")
    schema = "web_journey_" + uuid4().hex
    bot_pythons = {role: ROOT / "services" / f"{role}_bot" / ".venv/bin/python"
                   for role in ("public", "staff")}
    if not all(path.is_file() for path in bot_pythons.values()):
        pytest.skip("Install both standalone bot packages")
    api_folder = shutil.copytree(
        ROOT / "services/api", tmp_path / "api",
        ignore=shutil.ignore_patterns(".venv", "__pycache__", "*.local.toml", "local", ".env"),
    )
    provider = Providers()
    with psycopg.connect(dsn, autocommit=True) as pg, ExitStack() as stack:
        pg.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
        stack.callback(pg.execute, sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))
        provider_url = stack.enter_context(provider_server(provider))
        api_port = free_port()
        api_url = f"http://127.0.0.1:{api_port}"
        servers = start_web_servers(stack, api_url)
        local = api_folder / "config/local"
        local.mkdir(exist_ok=True)
        office_date = datetime.now(ZoneInfo("Europe/Minsk")).date().isoformat()
        widget_url, pwa_url = servers["widget"], servers["pwa"]
        (local / "web-test.toml").write_text(f'''
[channels]
pwa_url = "{pwa_url}/"
widget_url = "{widget_url}/"
[web]
origins = ["{widget_url}", "{pwa_url}"]
[staff]
telegram_ids = [700]
[team]
administrator_telegram_ids = [800]
[work_calendar.exceptions."{office_date}"]
hours = ["00:00-23:59"]
[source]
excursions = "{provider_url}/schedule"
tours = "{provider_url}/schedule"
seasonal = "{provider_url}/schedule"
[timeouts]
viapol_website_seconds = 40
[transport]
assignment_wait_seconds = 1
lease_seconds = 8
request_timeout_seconds = 5
delivery_concurrency = 2
telegram_url = "{provider_url}"
poll_seconds = 1
retry_seconds = 0.1
idle_poll_seconds = 0.05
web_poll_seconds = 1
[models.primary]
url = "{provider_url}/v1"
name = "primary"
[models.controller]
name = "controller"
''')
        clean = {k: v for k, v in os.environ.items() if not k.startswith(
            ("VIAPOL_", "OPENAI_", "LANGSMITH_", "LANGCHAIN_", "PYTHONPATH"))}
        api_python = ROOT / "services/api/.venv/bin/python"
        python = str(api_python) if api_python.is_file() else sys.executable
        env = dict(clean, VIAPOL_DATABASE_URL=dsn, PGOPTIONS=f"-c search_path={schema}",
                   VIAPOL_AIRFLOW_SERVICE_TOKEN="airflow-fixture", VIAPOL_STAFF_SERVICE_TOKEN="staff-fixture",
                   VIAPOL_PUBLIC_SERVICE_TOKEN="public-fixture", VIAPOL_LLM_PRIMARY_KEY="test-provider")
        start_process(stack, [python, "-m", "uvicorn", "viapol.app:app", "--port", str(api_port), "--no-access-log"],
                      api_folder, env)
        wait_ready(api_url + "/health")
        for role, interpreter in bot_pythons.items():
            bot_env = dict(clean, VIAPOL_API_URL=api_url)
            bot_env[f"VIAPOL_{role.upper()}_SERVICE_TOKEN"] = f"{role}-fixture"
            bot_env[f"VIAPOL_{role.upper()}_BOT_TOKEN"] = TOKENS[role]
            start_process(stack, [str(interpreter), "main.py"], ROOT / "services" / f"{role}_bot", bot_env)
        yield provider, api_url, servers

def check_in_employee(provider, api_url):
    with httpx.Client(timeout=10, trust_env=False) as client:
        client.post(api_url + "/internal/jobs/health-check", headers={
            "Authorization": "Bearer airflow-fixture", "Idempotency-Key": "web-journey-shift"
        }).raise_for_status()
    check = provider.wait_for("staff", 700, lambda m: "Проверка связи" in m["text"])[0]
    provider.push("staff", 700, callback=check["reply_markup"]["inline_keyboard"][0][0]["callback_data"])
    provider.wait_for("staff", 700, lambda m: m["text"] == "Вы на работе и можете принимать обращения")


def open_website(context, servers, role, lang="ru"):
    page = context.new_page()
    page.goto(servers[role])
    view = page
    if role == "widget":
        page.get_by_role("button", name="Подобрать поездку").click()
        view = page.frame_locator("iframe")
    view.locator("body[data-ready]").wait_for()
    if lang == "en":
        view.locator("#lang").select_option("en")
    return page, view


def test_replies_return_to_three_independent_original_channels(browser, dialogue_services):
    from playwright.sync_api import expect

    provider, api_url, servers = dialogue_services
    check_in_employee(provider, api_url)
    with browser.new_context(service_workers="block") as context:
        context.route(re.compile(r"^https?://(?!127\.0\.0\.1(?=[:/]))"), lambda route: route.abort())
        _, widget = open_website(context, servers, "widget")
        _, pwa = open_website(context, servers, "pwa", "en")
        send_text(widget, "Ваше сообщение", "Отправить", f"Несвиж, нас 4 {provider.day}")
        widget.get_by_role("button", name="Хочу поехать").first.click()
        ru = provider.wait_for("staff", 700, lambda m: m["text"].startswith("Просьба:") and "Участники: 4" in m["text"])[0]
        send_text(pwa, "Your message", "Send", f"Mir, 2 adults {provider.day}")
        pwa.get_by_role("button", name="I want to go").first.click()
        en = provider.wait_for("staff", 700, lambda m: m["text"].startswith("Request:"))[0]
        provider.push("public", 101, f"Несвиж, нас 3 {provider.day}")
        card = provider.wait_for("public", 101, lambda m: provider.day in m["text"] and "reply_markup" in m)[0]
        provider.push("public", 101, callback=card["reply_markup"]["inline_keyboard"][0][0]["callback_data"])
        tg = provider.wait_for("staff", 700, lambda m: m["text"].startswith("Просьба:") and "Участники: 3" in m["text"])[0]
        assert len({record["message_thread_id"] for record in (ru, en, tg)}) == 3

        replies = ("Сбор в гостинице", "Meet at the station", "Сбор у касс")
        for summary, reply in zip((ru, en, tg), replies, strict=True):
            provider.push("staff", 700, reply, topic=summary["message_thread_id"])
        expect(widget.locator("#history")).to_contain_text(replies[0])
        expect(pwa.locator("#history")).to_contain_text(replies[1])
        provider.wait_for("public", 101, lambda m: replies[2] in m["text"])
        for view, foreign in ((widget, replies[1:]), (pwa, (replies[0], replies[2]))):
            assert all(view.get_by_text(text, exact=False).count() == 0 for text in foreign)
        assert not any(text in fields.get("text", "") for text in replies[:2]
                       for role, _, fields in provider.sent if role == "public")

        context.set_offline(True)
        replay = ("Ответ после обрыва один", "Ответ после обрыва два")
        for summary in (ru, en):
            for suffix in replay:
                provider.push("staff", 700, suffix, topic=summary["message_thread_id"])
        context.set_offline(False)
        for view in (widget, pwa):
            expect(view.locator("#history article.staff").last).to_contain_text(replay[1])
            entries = view.locator("#history article.staff").all_text_contents()
            assert sum(replay[0] in entry for entry in entries) == 1
            assert sum(replay[1] in entry for entry in entries) == 1
            assert entries[-2].endswith(replay[0]) and entries[-1].endswith(replay[1])
        assert not any("/shown" in str(args.get("reply_markup", "")) for _, _, args in provider.sent)


@pytest.mark.parametrize("language,telegram_id", [("ru", 101), ("en", 102)])
def test_real_processes_show_one_catalog_status_in_each_channel(browser, dialogue_services, language, telegram_id):
    from playwright.sync_api import expect

    provider, _, servers = dialogue_services
    en = language == "en"
    text = ("Nesvizh, 2 adults on " if en else "Несвиж, нас 2 ") + provider.day
    final = "Here are matching departures." if en else "Вот подходящие выезды."
    label = "Checking dates and availability." if en else "Проверяю даты и свободные места."
    provider.schedule_released.clear()
    provider.schedule_photo = "https://viapol.by/test-photo.png"
    with browser.new_context(service_workers="block") as context:
        context.route(re.compile(r"^https?://(?!127\.0\.0\.1(?=[:/]))"), lambda route: route.abort())
        context.route(provider.schedule_photo, lambda route: route.fulfill(
            content_type="image/svg+xml", body='<svg xmlns="http://www.w3.org/2000/svg" width="3" height="3"/>'))
        chats = [open_website(context, servers, role, language)[1] for role in ("widget", "pwa")]
        provider.push("public", telegram_id, text)
        try:
            for view in chats:
                send_text(view, "Your message" if en else "Ваше сообщение", "Send" if en else "Отправить", text)
            assert len(provider.wait_for("public", telegram_id, lambda msg: msg["text"] == label)) == 1
            for view in chats:
                expect(view.locator("#status")).to_have_text(label, timeout=12000)
                assert view.locator("#history article.ai").count() == 0
                assert view.locator("#options article").count() == 0
            assert not any(method in {"sendMessageDraft", "sendPhoto"} for _, method, _ in provider.sent)
        finally:
            provider.schedule_released.set()
        assert len(provider.wait_for("public", telegram_id, lambda msg: msg["text"].startswith(final))) == 1
        for view in chats:
            expect(view.locator("#history article.ai").filter(has_text=final)).to_have_count(1)
            expect(view.locator("#status")).to_have_text("")
            expect(view.locator("#options img").first).to_have_attribute("src", provider.schedule_photo)
        with provider.changed:
            assert provider.changed.wait_for(lambda: any(method == "sendPhoto" for _, method, _ in provider.sent), timeout=12)
            methods = [method for role, method, args in provider.sent if role == "public" and args.get("chat_id") == telegram_id]
        assert methods.count("deleteMessage") == 1 and "sendMessageDraft" not in methods
        assert methods.index("deleteMessage") < methods.index("sendPhoto")
