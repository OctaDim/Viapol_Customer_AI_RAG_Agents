"""Browser acceptance for independent widget and PWA packages, with a local API fixture."""
import json
import os
import re
import shutil
import subprocess
import sys
import time
from contextlib import ExitStack
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4
from zoneinfo import ZoneInfo

import httpx
import psycopg
import pytest
from psycopg import sql

from tests.test_telegram_isolation import client as client  # noqa: PLC0414
from tests.test_telegram_processes import TOKENS, Providers, free_port, start_process
from tests.test_telegram_processes import test_providers as provider_server

ROOT = Path(__file__).resolve().parents[1]
API_ORIGIN = "http://viapol-api.test"


def wait_ready(url, status=200):
    deadline = time.monotonic() + 45
    while time.monotonic() < deadline:
        try:
            if httpx.get(url, timeout=1, trust_env=False).status_code == status:
                return
        except httpx.TransportError:
            pass
        time.sleep(0.08)
    pytest.fail(f"HTTP service did not become ready: {url}")


def start_web_servers(stack, api_url, roles=("widget", "pwa")):
    servers = {}
    for role in roles:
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
        self.actions = {}
        self.options = {}
        self.operations = {}
        self.calls = []
        self.attempts = []
        self.receipts = []
        self.replies = {}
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

        if path == "/v1/language":
            reply(body)
        elif path == "/v1/history":
            reply({"case": case, "messages": messages, "options": self.options.get(case, []),
                   "actions": self.actions.get(case, []), "settings": self.settings})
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
                elif body["text"] in self.replies:
                    self.message(case, "ai", self.replies[body["text"]])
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


@pytest.mark.parametrize("width", [390, 768, 1440])
@pytest.mark.parametrize("channel", ["pwa", "widget"])
def test_keyboard_comparison_fits_at_each_width(browser, web_servers, width, channel):
    from playwright.sync_api import expect

    fixture = ApiFixture()
    with browser.new_context(viewport={"width": width, "height": 800}, service_workers="block") as context:
        fixture.install(context)
        errors = []
        context.on("page", lambda page: page.on("pageerror", lambda error: errors.append(str(error))))
        page, view = open_website(context, web_servers, channel)
        intro = view.get_by_role("heading", name="Куда поедем?")
        expect(intro).to_be_visible()
        composer = view.get_by_role("textbox", name="Ваше сообщение")
        composer.focus()
        expect(composer).to_be_focused()
        assert composer.evaluate("node => getComputedStyle(node).outlineWidth") == "3px"
        page.keyboard.insert_text("Хочу в Несвиж")
        page.keyboard.press("Tab")
        expect(view.get_by_role("button", name="Отправить", exact=True)).to_be_focused()
        page.keyboard.press("Enter")
        expect(view.locator("#options article")).to_have_count(2)

        context.set_offline(True)
        composer.fill("Нас четверо, на 2 апреля")
        composer.press("Tab")
        page.keyboard.press("Enter")
        expect(view.locator("#pending")).to_contain_text("Ожидает отправки")
        context.set_offline(False)
        expect(view.get_by_role("log")).to_contain_text("Нас четверо, на 2 апреля")

        toggle = view.get_by_role("button", name="Сравнить")
        toggle.focus()
        page.keyboard.press("Enter")
        expect(toggle).to_be_focused()
        expect(toggle).to_have_attribute("aria-pressed", "true")
        expect(view.get_by_role("table").get_by_text("125 BYN")).to_be_visible()
        assert page.evaluate("document.documentElement.scrollWidth === innerWidth")
        assert view.locator("#comparison").evaluate("""node => {
          const bounds = node.getBoundingClientRect();
          return bounds.left >= 0 && bounds.right <= innerWidth &&
            (node.scrollWidth <= node.clientWidth || getComputedStyle(node).overflowX === 'auto');
        }""")
        pick = view.get_by_role("button", name="Хочу поехать").first
        pick.focus()
        page.keyboard.press("Enter")
        expect(view.get_by_role("log")).to_contain_text("Запрос передан.")
        assert [call["text"] for call in fixture.calls] == ["Хочу в Несвиж", "Нас четверо, на 2 апреля", "pick:a"]
        assert not errors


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
def dialogue_services(tmp_path, request):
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
        office_date = datetime.now(ZoneInfo("Europe/Minsk")).date()
        widget_url, pwa_url = servers["widget"], servers["pwa"]
        show_website_link = "true" if getattr(request, "param", False) else "false"
        (local / "web-test.toml").write_text(f'''
[channels]
pwa_url = "{pwa_url}/"
widget_url = "{widget_url}/"
[web]
origins = ["{widget_url}", "{pwa_url}"]
[catalog]
show_website_link = {show_website_link}
[staff]
telegram_ids = [700]
[team]
administrator_telegram_ids = [800]
[source]
excursions = "{provider_url}/schedule"
tours = "{provider_url}/schedule"
seasonal = "{provider_url}/schedule"
[timeouts]
viapol_website_seconds = 10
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
''' + "".join(f'\n[work_calendar.exceptions."{office_date + timedelta(days=offset)}"]\n'
              'hours = ["00:00-23:59"]\n' for offset in (-1, 0, 1)))
        clean = {k: v for k, v in os.environ.items() if not k.startswith(
            ("VIAPOL_", "OPENAI_", "LANGSMITH_", "LANGCHAIN_", "PYTHONPATH"))}
        api_python = ROOT / "services/api/.venv/bin/python"
        python = str(api_python) if api_python.is_file() else sys.executable
        domain_port, source_port = free_port(), free_port()
        domain = f"http://127.0.0.1:{domain_port}/mcp"
        source = f"http://127.0.0.1:{source_port}/mcp"
        env = dict(clean, VIAPOL_DATABASE_URL=dsn, PGOPTIONS=f"-c search_path={schema}",
                   VIAPOL_AIRFLOW_SERVICE_TOKEN="airflow-fixture", VIAPOL_STAFF_SERVICE_TOKEN="staff-fixture",
                   VIAPOL_PUBLIC_SERVICE_TOKEN="public-fixture", VIAPOL_LLM_PRIMARY_KEY="test-provider",
                   VIAPOL_MCP_REQUIRED="1", VIAPOL_MCP_DOMAIN_PORT=str(domain_port),
                   VIAPOL_MCP_DOMAIN_URL=domain, VIAPOL_MCP_SOURCE_URL=source,
                   VIAPOL_MCP_DOMAIN_TOKEN="domain-fixture", VIAPOL_MCP_SOURCE_TOKEN="source-fixture")
        start_process(stack, [python, "-m", "uvicorn", "viapol.app:app", "--port", str(api_port), "--no-access-log"],
                      api_folder, env)
        wait_ready(api_url + "/health")
        source_env = dict(clean, VIAPOL_MCP_SOURCE_TOKEN="source-fixture", VIAPOL_MCP_SOURCE_PORT=str(source_port),
                          VIAPOL_MCP_CATALOG_LOOPBACK_ORIGIN=provider_url)
        # Keep canonical program addresses in cards while serving their HTML from the test provider.
        source_command = '''
import os
from urllib.parse import urlsplit

import server
import uvicorn

read = server.read_program_page

def fixture_program(url, timeout):
    path = urlsplit(url).path
    result = read(os.environ["VIAPOL_MCP_CATALOG_LOOPBACK_ORIGIN"] + path, timeout)
    return result.model_copy(update={"source": url})

server.read_program_page = fixture_program
app, settings = server.build_app()
uvicorn.run(app, host=settings.host, port=settings.port)
'''
        start_process(stack, [sys.executable, "-c", source_command], ROOT / "services/mcp_sources", source_env)
        start_process(stack, [python, "-m", "viapol.domain_mcp"], api_folder, env)
        wait_ready(source, status=401)
        wait_ready(domain, status=401)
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


@pytest.mark.parametrize("role", ["widget", "pwa"])
@pytest.mark.parametrize("lang", ["ru", "en"])
def test_web_package_opens_and_receives_an_answer_without_its_neighbour(browser, tmp_path, role, lang):
    from playwright.sync_api import expect

    folder = shutil.copytree(ROOT / "services" / role, tmp_path / role,
                             ignore=shutil.ignore_patterns(".venv", "__pycache__", "*.local.toml", ".env"))
    run_directory = tmp_path / "outside-package"
    run_directory.mkdir()
    port = free_port()
    address = f"http://127.0.0.1:{port}"
    env = {"PATH": os.defpath, "PORT": str(port), "VIAPOL_API_URL": API_ORIGIN, "VIAPOL_BIND": "127.0.0.1"}
    fixture = ApiFixture()
    with ExitStack() as stack, browser.new_context(service_workers="block") as context:
        start_process(stack, [sys.executable, "-I", str(folder / "main.py")], run_directory, env)
        wait_ready(address + "/runtime.json")
        fixture.install(context)
        _, view = open_website(context, {role: address}, role, lang)
        if lang == "en":
            send_text(view, "Your message", "Send", "Find a trip to Mir")
            expect(view.get_by_role("log")).to_contain_text("Here are matching trips.")
        else:
            send_text(view, "Ваше сообщение", "Отправить", "Подберите поездку в Мир")
            expect(view.get_by_role("log")).to_contain_text("Вот варианты.")
        assert len(fixture.sessions) == 1 and len(fixture.calls) == 1
        assert fixture.calls[0]["lang"] == lang
        for asset in ("/app.js", "/style.css"):
            assert httpx.get(address + asset, timeout=10, trust_env=False).raise_for_status().text


def test_widget_budget_comparison_and_staff_recipient(browser, dialogue_services):
    from playwright.sync_api import expect

    provider, api_url, servers = dialogue_services
    check_in_employee(provider, api_url)
    with browser.new_context(viewport={"width": 390, "height": 780}, service_workers="block") as context:
        _, chat = open_website(context, servers, "widget")
        send_text(chat, "Ваше сообщение", "Отправить", f"Несвиж, нас 4 {provider.day}")
        replies = chat.get_by_role("log").get_by_text("Вот подходящие выезды.", exact=False)
        expect(replies).to_have_count(1, timeout=20_000)
        send_text(chat, "Ваше сообщение", "Отправить", "До 1000 BYN за всех")
        expect(replies).to_have_count(2, timeout=20_000)
        chat.get_by_role("button", name="Сравнить").click()
        expect(chat.get_by_role("table").get_by_role("columnheader")).to_have_count(4)
        expect(chat.get_by_role("table").get_by_text("180 BYN", exact=False).first).to_be_visible()
        chat.get_by_role("button", name="Хочу поехать").first.click()
        summary, = provider.wait_for("staff", 700, lambda item: "Участники: 4" in item["text"]
                                     and "Бюджет туриста: 1000 BYN" in item["text"])
        provider.push("staff", 700, "Посадка у вокзала", topic=summary["message_thread_id"])
        expect(chat.get_by_role("log").get_by_text("Посадка у вокзала", exact=False)).to_have_count(1, timeout=15_000)


@pytest.mark.parametrize("widget_lang,telegram_id", [("ru", 101), ("en", 102)])
def test_replies_return_to_three_independent_original_channels(browser, dialogue_services, widget_lang, telegram_id):
    from playwright.sync_api import expect

    provider, api_url, servers = dialogue_services
    check_in_employee(provider, api_url)
    pwa_lang = "en" if widget_lang == "ru" else "ru"
    expected_translation = {"ru": "Translated request for the employee.",
                            "en": "Перевод запроса для сотрудника."}
    retired = re.compile("объедин|стыковк|составная цена|конвертац|детск.{0,10}тариф|"
                         "размещение для детей|combine|currency conversion|child fare|child accommodation", re.IGNORECASE)

    def staff_summary(lang, size):
        label = f"Участники: {size}" if lang == "ru" else f"Group: {size}"
        return provider.wait_for("staff", 700, lambda msg: msg["text"].startswith(("Просьба:", "Request:"))
                                 and label in msg["text"])[0]

    with browser.new_context(service_workers="block") as context:
        context.route(re.compile(r"^https?://(?!127\.0\.0\.1(?=[:/]))"), lambda route: route.abort())
        channels = [("widget", widget_lang, 4), ("pwa", pwa_lang, 2)]
        chats, summaries, replies = [], [], []
        for channel, lang, size in channels:
            page, view = open_website(context, servers, channel, lang)
            en = lang == "en"
            textbox, send = ("Your message", "Send") if en else ("Ваше сообщение", "Отправить")
            arrival = "Here are matching departures." if en else "Вот подходящие выезды."
            initial = "Mir, 1 adults" if en else "Несвиж, нас 1"
            correction = f"{size} adults" if en else f"нас {size}"
            start_reads = provider.schedule_reads
            send_text(view, textbox, send, f"{initial} {provider.day}")
            # A cold worker loads the local privacy model and then reads through both MCP processes.
            expect(view.get_by_role("log").get_by_text(arrival, exact=False)).to_have_count(1, timeout=20_000)
            send_text(view, textbox, send, correction)
            expect(view.get_by_role("log").get_by_text(arrival, exact=False)).to_have_count(2, timeout=20_000)
            expect(view.get_by_role("button", name=retired)).to_have_count(0)
            assert provider.schedule_reads > start_reads
            pick = view.get_by_role("button", name="I want to go" if en else "Хочу поехать").first
            before_pick = provider.schedule_reads
            pick.click()
            summaries.append(staff_summary(lang, size))
            assert provider.schedule_reads > before_pick
            chats.append((page, view))
            replies.append(("Meet at the station" if en else "Сбор в гостинице") + f" {size}")

        initial = "Mir, 1 adults" if widget_lang == "en" else "Несвиж, нас 1"
        pick_label = "I want to go" if widget_lang == "en" else "Хочу поехать"
        provider.push("public", telegram_id, f"{initial} {provider.day}")

        def has_pick(message):
            return any(button.get("text") == pick_label
                       for row in message.get("reply_markup", {}).get("inline_keyboard", []) for button in row)

        provider.wait_for("public", telegram_id, has_pick, count=3)
        provider.push("public", telegram_id, "3 adults" if widget_lang == "en" else "нас 3")
        card = provider.wait_for("public", telegram_id, has_pick, count=4)[3]
        before_pick = provider.schedule_reads
        provider.push("public", telegram_id, callback=card["reply_markup"]["inline_keyboard"][0][0]["callback_data"])
        summaries.append(staff_summary(widget_lang, 3))
        assert provider.schedule_reads > before_pick
        assert len({record["message_thread_id"] for record in summaries}) == 3
        replies.append("Meet by the ticket office" if widget_lang == "en" else "Сбор у касс")

        for summary in summaries:
            topic = summary["message_thread_id"]
            assert "/translate" not in str(summary.get("reply_markup", {}))
            provider.push("staff", 700, "/translate-summary", topic=topic)
            provider.wait_for("staff", 700, lambda msg, current=topic: msg.get("message_thread_id") == current
                              and msg["text"].startswith("Перевод отключён"))

        for summary, reply in zip(summaries, replies, strict=True):
            provider.push("staff", 700, reply, topic=summary["message_thread_id"])
        (_, widget), (_, pwa) = chats
        expect(widget.locator("#history")).to_contain_text(replies[0])
        expect(pwa.locator("#history")).to_contain_text(replies[1])
        provider.wait_for("public", telegram_id, lambda m: replies[2] in m["text"])
        for view, foreign in ((widget, replies[1:]), (pwa, (replies[0], replies[2]))):
            assert all(view.get_by_text(text, exact=False).count() == 0 for text in foreign)
            assert all(view.get_by_text(text, exact=False).count() == 0 for text in expected_translation.values())
        assert not any(text in fields.get("text", "") for text in (*replies[:2], *expected_translation.values())
                       for role, _, fields in provider.sent if role == "public")

        context.set_offline(True)
        replay = ("Ответ после обрыва один", "Ответ после обрыва два")
        for summary in summaries[:2]:
            for suffix in replay:
                provider.push("staff", 700, suffix, topic=summary["message_thread_id"])
        context.set_offline(False)
        for view in (widget, pwa):
            expect(view.locator("#history article.staff").last).to_contain_text(replay[1])
            entries = view.locator("#history article.staff").all_text_contents()
            assert sum(replay[0] in entry for entry in entries) == 1
            assert sum(replay[1] in entry for entry in entries) == 1
            assert entries[-2].endswith(replay[0]) and entries[-1].endswith(replay[1])
        for (page, _), (channel, lang, _), reply in zip(chats, channels, replies[:2], strict=True):
            page.close()
            _, reopened = open_website(context, servers, channel, lang)
            expect(reopened.get_by_role("log")).to_contain_text(reply)
        assert not any("/shown" in str(args.get("reply_markup", "")) for _, _, args in provider.sent)
        for role in ("public", "staff"):
            controls = [args["reply_markup"] for sender, _, args in provider.sent if sender == role and args.get("reply_markup")]
            assert controls and not retired.search(json.dumps(controls, ensure_ascii=False))


@pytest.mark.parametrize("language,telegram_id", [("ru", 101), ("en", 102)])
def test_real_processes_show_one_catalog_status_in_each_channel(browser, dialogue_services, language, telegram_id):
    from playwright.sync_api import expect

    provider, _, servers = dialogue_services
    en = language == "en"
    text = ("Nesvizh, 2 adults on " if en else "Несвиж, нас 2 ") + provider.day
    final = "Here are matching departures." if en else "Вот подходящие выезды."
    label = "Checking your request…" if en else "Проверяю ваш запрос…"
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
            assert sum(args.get("text") == label for _, _, args in provider.sent) == 1
        assert methods.count("deleteMessage") == 1 and "sendMessageDraft" not in methods
        assert methods.index("deleteMessage") < methods.index("sendPhoto")


@pytest.mark.parametrize("dialogue_services", [False, True], indirect=True, ids=["demo", "website-link"])
def test_cards_preserve_content_and_order_when_photo_fails(browser, dialogue_services, request):
    from playwright.sync_api import expect

    provider, _, servers = dialogue_services
    show_link = request.node.callspec.params["dialogue_services"]
    photo = "https://viapol.by/fixture-good.png"
    broken = "https://viapol.by/fixture-broken.png"
    provider.schedule_photos = {0: photo, 2: broken}
    provider.rejected_photo = broken
    chat = 1171
    text = "Несвиж, нас 2 " + provider.day
    titles = [f"Несвиж {idx}" for idx in range(3)]

    with browser.new_context(service_workers="block") as context:
        context.route(re.compile(r"^https?://(?!127\.0\.0\.1(?=[:/]))"), lambda route: route.abort())
        context.route(photo, lambda route: route.fulfill(content_type="image/svg+xml", body=(
            '<svg xmlns="http://www.w3.org/2000/svg" width="3" height="3"/>')))
        context.route(broken, lambda route: route.fulfill(status=404))
        views = [open_website(context, servers, role)[1] for role in ("widget", "pwa")]
        provider.push("public", chat, text)
        for view in views:
            send_text(view, "Ваше сообщение", "Отправить", text)
        for view in views:
            cards = view.locator("#options article")
            expect(cards.locator("h3")).to_have_text(titles, timeout=25000)
            for idx in range(3):
                card = cards.nth(idx)
                card.scroll_into_view_if_needed()
                expect(card.get_by_text("180 BYN", exact=False)).to_be_visible()
                expect(card.get_by_role("button", name="Хочу поехать")).to_be_visible()
                expect(card.locator("img")).to_have_count(int(idx == 0))
                if idx == 0:
                    expect(card.locator("img")).to_have_js_property("naturalWidth", 3)
                if show_link:
                    expect(card.locator("a")).to_have_attribute("href", f"https://viapol.by/t{idx}")
                else:
                    expect(card.locator("a")).to_have_count(0)

        def cards_sent():
            return [(method, msg) for role, method, msg in provider.sent if role == "public"
                    and msg.get("chat_id") == chat and msg.get("reply_markup", {}).get("inline_keyboard")]

        with provider.changed:
            assert provider.changed.wait_for(lambda: len(cards_sent()) >= 4, timeout=20)
            delivered = cards_sent()
        assert [method for method, _ in delivered] == ["sendPhoto", "sendMessage", "sendPhoto", "sendMessage"]
        assert [msg.get("caption", msg.get("text")).splitlines()[0] for _, msg in delivered] == titles + [titles[-1]]
        assert delivered[-2][1]["caption"] == delivered[-1][1]["text"]
        for idx, (_, msg) in zip((0, 1, 2, 2), delivered, strict=True):
            controls = msg["reply_markup"]["inline_keyboard"]
            assert controls[0][0]["text"] == "Хочу поехать"
            assert [button["url"] for row in controls for button in row if "url" in button] == (
                [f"https://viapol.by/t{idx}"] if show_link else [])


@pytest.mark.parametrize(("lang", "width"), [("ru", 390), ("en", 768), ("ru", 1440),
                                              ("en", 390), ("ru", 768), ("en", 1440)])
def test_widget_keeps_its_history_on_another_program_page(browser, web_servers, lang, width):
    from playwright.sync_api import expect

    fixture = ApiFixture()
    start, minimize, label, send = (("Find a trip", "Minimize", "Your message", "Send") if lang == "en"
                                    else ("Подобрать поездку", "Свернуть", "Ваше сообщение", "Отправить"))
    first = "Nesvizh, please" if lang == "en" else "Хочу в Несвиж"
    second = "What about Mir?" if lang == "en" else "А что по Миру?"
    third = "Is lunch included in the second one?" if lang == "en" else "А во втором есть обед?"
    answer = "Which departure did you mean?" if lang == "en" else "Какой выезд вы имеете в виду?"
    fixture.replies[third] = answer
    with browser.new_context(viewport={"width": width, "height": 800}, service_workers="block") as context:
        fixture.install(context)
        def program_page(route):
            slug = urlsplit(route.request.url).path.removeprefix("/fixture-")
            route.fulfill(
                content_type="text/html; charset=utf-8", body=f'''<!doctype html><html lang="{lang}">
                <body><main style="height:1500px"><h1>{slug}</h1>
                <a style="position:absolute;top:450px" href="/fixture-mir">Mir</a></main>
                <script src="/embed.js" data-program="https://viapol.by/{slug}.htm"></script>
                <script src="/embed.js"></script></body></html>''')

        context.route(web_servers["widget"] + "/fixture-*", program_page)
        page = context.new_page()
        page.goto(web_servers["widget"] + "/fixture-nesvizh")
        page.evaluate("scrollTo(0, 380)")
        launch = page.get_by_role("button", name=start)
        expect(page.locator("[data-viapol-widget]")).to_have_count(1)
        launch.focus()
        page.keyboard.press("Enter")
        view = page.frame_locator("iframe")
        view.locator("body[data-ready]").wait_for()
        if lang == "en":
            view.locator("#lang").select_option("en")
        expect(view.get_by_role("textbox", name=label)).to_be_focused()
        send_text(view, label, send, first)
        expect(view.get_by_role("log")).to_contain_text(first)
        view.get_by_role("button", name=minimize).click()
        expect(launch).to_be_focused()
        assert page.evaluate("scrollY") == 380

        page.get_by_role("link", name="Mir").click()
        expect(page.locator("[data-viapol-widget]")).to_have_count(1)
        launch.focus()
        page.keyboard.press("Enter")
        expect(view.get_by_role("log")).to_contain_text(first)
        expect(view.locator("#options img")).to_have_count(0)
        send_text(view, label, send, second)
        expect(view.get_by_role("log")).to_contain_text(second)
        context.set_offline(True)
        composer = view.get_by_role("textbox", name=label)
        composer.fill(third)
        expect(composer).to_have_value(third)
        assert len(fixture.calls) == 2
        send_text(view, label, send, third)
        expect(view.locator("#pending")).to_contain_text(third)
        fixture.drop_receipt_once = True
        context.set_offline(False)
        expect(view.get_by_role("log").get_by_text(answer)).to_have_count(1)
        expect(view.locator("#pending article")).to_have_count(0)
        assert len(fixture.sessions) == 1
        assert [(call["text"], call["context"], call["lang"]) for call in fixture.calls] == [
            (first, "https://viapol.by/nesvizh.htm", lang), (second, "https://viapol.by/mir.htm", lang),
            (third, "https://viapol.by/mir.htm", lang),
        ]


@pytest.mark.parametrize("role", ["pwa", "widget"])
def test_browser_origin_is_revoked_and_survives_api_and_web_relocation(browser, client, tmp_path, role):
    from playwright.sync_api import expect

    from services.api.viapol import store
    from services.api.viapol.app import app
    from tests.test_mcp_domain import serve

    owner = ("fixture-web-owner", "fixture-web-owner-password")
    with store.connect() as db:
        db.execute("INSERT INTO accounts(login,password,role) VALUES (%s,%s,'super')",
                   (owner[0], store.password_hash(owner[1])))

    def save_origin(api, origin):
        with httpx.Client(base_url=api, auth=owner, timeout=15, trust_env=False) as panel:
            revision = panel.get("/admin/config").raise_for_status().json()["revision"]
            payload = {"revision": revision, "patch": {"web": {"origins": [origin]},
                                                       "channels": {role + "_url": origin + "/"}}}
            preview = panel.post("/admin/preview", json=payload).raise_for_status().json()
            assert panel.post("/admin/apply", json=payload | {
                "preview": preview["preview"], "password": owner[1],
            }).raise_for_status().json()["changed"]

    def browser_may_start_session(page, api):
        return page.evaluate("""async ({url, role}) => {
          try {
            const response = await fetch(url, {method: 'POST', headers: {'Content-Type': 'application/json'},
              body: JSON.stringify({channel: role, lang: 'ru'})});
            return response.ok && typeof (await response.json()).token === 'string';
          } catch (error) {
            if (error instanceof TypeError) return false;
            throw error;
          }
        }""", {"url": api + "/v1/sessions?test=" + uuid4().hex, "role": role})

    with ExitStack() as services, browser.new_context(service_workers="block") as context:
        old = start_web_servers(services, API_ORIGIN, roles=(role,))[role]
        folder = shutil.copytree(ROOT / "services" / role, tmp_path / "moved-client",
                                 ignore=shutil.ignore_patterns(".venv", "*.local.toml", ".env"))
        port = free_port()
        moved = f"http://127.0.0.1:{port}"
        chat = moved + ("/chat" if role == "widget" else "/")
        env = dict(os.environ, PORT=str(port), VIAPOL_API_URL=API_ORIGIN, VIAPOL_BIND="127.0.0.1")
        stop = start_process(services, [sys.executable, "main.py"], folder, env)
        wait_ready(moved + "/runtime.json")
        old_page, moved_page = context.new_page(), context.new_page()
        old_page.goto(old + "/runtime.json")
        moved_page.goto(moved + "/runtime.json")
        with serve(app) as api:
            save_origin(api, old)
            assert browser_may_start_session(old_page, api)
            assert not browser_may_start_session(moved_page, api)
            save_origin(api, moved)
            assert browser_may_start_session(moved_page, api)
            assert not browser_may_start_session(old_page, api)
            stop()
            stop = start_process(services, [sys.executable, "main.py"], folder, env | {"VIAPOL_API_URL": api})
            wait_ready(moved + "/runtime.json")
            moved_page.goto(chat)
            send_text(moved_page, "Ваше сообщение", "Отправить", "Сообщение до переноса")
            expect(moved_page.locator("#history .ai")).to_have_count(1, timeout=25000)
        with serve(app) as restarted_api:
            assert browser_may_start_session(moved_page, restarted_api)
            assert not browser_may_start_session(old_page, restarted_api)
            stop()
            later_folder = shutil.copytree(folder, tmp_path / "relocated-client")
            start_process(services, [sys.executable, "main.py"], later_folder,
                          env | {"VIAPOL_API_URL": restarted_api})
            wait_ready(moved + "/runtime.json")
            moved_page.goto(chat)
            expect(moved_page.get_by_role("log")).to_contain_text("Сообщение до переноса")
            send_text(moved_page, "Ваше сообщение", "Отправить", "Сообщение после переноса")
            expect(moved_page.locator("#history .ai")).to_have_count(2, timeout=25000)
            assert browser_may_start_session(moved_page, restarted_api)
            assert not browser_may_start_session(old_page, restarted_api)
    with store.connect() as db:
        sent = db.execute("""SELECT c.origin_channel,m.case_id,m.body FROM messages m JOIN cases c ON m.case_id=c.id
            WHERE m.author='tourist' ORDER BY m.id""").fetchall()
    assert [row["body"] for row in sent] == ["Сообщение до переноса", "Сообщение после переноса"]
    assert {row["origin_channel"] for row in sent} == {role}
    assert len({row["case_id"] for row in sent}) == 1


@pytest.mark.parametrize("channel", ["pwa", "widget"])
def test_second_tour_button_switches_history_without_submitting_a_command(browser, web_servers, channel):
    from playwright.sync_api import expect

    fixture = ApiFixture()
    fixture.actions[100] = [{"text": "Мир · №101", "action": "/switch 101"}]
    fixture.message(101, "tourist", "В Мир втроём")
    with browser.new_context(viewport={"width": 390, "height": 820}, service_workers="block") as context:
        fixture.install(context)
        _, view = open_website(context, web_servers, channel)
        send_text(view, "Ваше сообщение", "Отправить", "Здесь Несвиж, ещё хочу заказать Мир")
        button = view.get_by_role("button", name="Мир · №101")
        expect(button).to_be_visible()
        fixture.sessions["session-100"].add(101)
        button.click()
        expect(view.locator("#history")).to_contain_text("В Мир втроём")
        expect(view.locator("#history")).not_to_contain_text("Несвиж")
        assert fixture.active["session-100"] == 101 and len(fixture.calls) == 1


@pytest.mark.parametrize("channel", ["pwa", "widget"])
def test_progress_reconciles_lost_receipt_before_background_retry(browser, web_servers, channel):
    from playwright.sync_api import expect

    fixture = ApiFixture()
    fixture.drop_receipt_once = True
    with browser.new_context(service_workers="block") as context:
        # Browsers can suspend periodic work in a background tab.
        context.add_init_script("window.setInterval = () => 0;")
        fixture.install(context)
        # Hold SSE open so reconnect cannot mask a lost acknowledgement.
        context.route("**/v1/events?*", lambda route: None)
        _, view = open_website(context, web_servers, channel, "ru")
        send_text(view, "Ваше сообщение", "Отправить", "Нас трое, интересует Гродно")
        expect(view.locator("#history article.ai")).to_have_count(1)
        expect(view.locator("#pending article")).to_have_count(0)
        assert len(fixture.calls) == len(fixture.attempts) == 1


@pytest.mark.parametrize("channel,width", [("widget", 390), ("pwa", 1440)])
def test_switch_changes_controls_only(browser, web_servers, channel, width):
    from playwright.sync_api import expect

    fixture = ApiFixture()
    switches = []
    with browser.new_context(service_workers="block", viewport={"width": width, "height": 850}) as context:
        fixture.install(context)
        def language(route):
            if route.request.method == "OPTIONS":
                return fixture.handle(route, route.request)
            switches.append(route.request.post_data_json)
            route.fulfill(json=switches[-1], headers={"Access-Control-Allow-Origin": "*"})
        context.route("**/v1/language", language)
        _, view = open_website(context, web_servers, channel, "ru")
        send_text(view, "Ваше сообщение", "Отправить", "Какие есть поездки?")
        expect(view.locator("#options")).to_contain_text("Места по данным сайта")
        view.locator("#lang").select_option("en")
        expect(view.locator("#options button").first).to_have_text("I want to go")
        expect(view.locator("#options")).to_contain_text("Места по данным сайта")
        expect(view.locator("#history article.ai")).to_have_count(1)
        assert switches == [{"lang": "en", "case": 100}] and len(fixture.calls) == 1
        assert view.locator("body").evaluate("el => el.scrollWidth <= el.clientWidth")


@pytest.mark.parametrize("channel,width", [("widget", 390), ("pwa", 1440)])
@pytest.mark.parametrize("scenario", ["expired", "rejected", "wrong_case", "superseded"])
def test_queued_send_waits_for_current_language_receipt(browser, web_servers, channel, width, scenario):
    from playwright.sync_api import expect

    fixture = ApiFixture()
    switches = []
    with browser.new_context(service_workers="block", viewport={"width": width, "height": 850}) as context:
        fixture.install(context)

        def hold_switch(route):
            if route.request.method == "OPTIONS":
                return fixture.handle(route, route.request)
            switches.append(route)

        context.route("**/v1/language", hold_switch)
        context.route("**/v1/events?*", lambda route: None)
        page, view = open_website(context, web_servers, channel)
        send_text(view, "Ваше сообщение", "Отправить", "Какие есть поездки?")
        expect(view.locator("#history article.ai")).to_have_count(1)
        with page.expect_request("**/v1/language"):
            view.locator("#lang").select_option("en")
        with page.expect_response("**/v1/messages/*") as receipt:
            send_text(view, "Your message", "Send", "What about weekends?")
        receipt.value.finished()
        expect(view.locator("#pending")).to_contain_text("What about weekends?")
        assert len(fixture.attempts) == 1
        first = switches[0]
        first_choice = {"lang": "en", "case": 100}
        assert first.request.post_data_json == first_choice
        headers = {"Access-Control-Allow-Origin": "*"}
        if scenario == "expired":
            page.clock.set_fixed_time(datetime.now(ZoneInfo("UTC")) + timedelta(days=2))
            first.fulfill(json=first_choice, headers=headers)
            expect(view.locator("#status")).to_contain_text("Please enter it again")
            expect(view.locator("#pending article")).to_have_count(0)
            assert len(fixture.attempts) == 1
            return

        with page.expect_request("**/v1/language", timeout=8000):
            if scenario == "superseded":
                view.locator("#lang").select_option("ru")
                first.fulfill(json=first_choice, headers=headers)
            elif scenario == "wrong_case":
                first.fulfill(json=first_choice | {"case": 101}, headers=headers)
            else:
                first.fulfill(json={}, status=503, headers=headers)
        expect(view.locator("#pending")).to_contain_text("What about weekends?")
        assert len(fixture.attempts) == 1
        latest = switches[1]
        selected = "ru" if scenario == "superseded" else "en"
        assert latest.request.post_data_json == {"lang": selected, "case": 100}
        latest.fulfill(json=latest.request.post_data_json, headers=headers)
        expect(view.locator("#history")).to_contain_text("What about weekends?")
        expect(view.locator("#pending article")).to_have_count(0)
        assert len(fixture.attempts) == 2 and fixture.calls[1]["separate_language"] is True
