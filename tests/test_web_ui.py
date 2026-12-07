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
import pytest
import psycopg
from psycopg import sql

from tests.test_telegram_processes import Providers, TOKENS, free_port, start_process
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
    settings = {
        "allow_mode_switch": True,
        "show_website_link": False,
        "draft_ttl_hours": 24,
        "pending_message_ttl_hours": 24,
    }

    def __init__(self, widget_url):
        self.widget_url = widget_url
        self.sessions = {}
        self.active = {}
        self.messages = {}
        self.options = {}
        self.operations = {}
        self.links = {}
        self.calls = []
        self.receipts = []
        self.next_message_id = 1
        self.drop_receipt_once = False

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
            "Access-Control-Allow-Headers": "*",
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
        elif path == "/v1/links":
            assert body["target"] == "widget"
            link = f"fixture-{len(self.links)}"
            self.links[link] = {"source": token, "case": case, "confirmed": False}
            reply({"url": self.widget_url + "/#continue=" + link})
        elif path == "/v1/links/claim":
            self.links[body["token"]]["claimant"] = token
            reply({"code": "2018b007"})
        elif path == "/v1/links/status":
            link = self.links[body["token"]]
            assert link["claimant"] == token
            reply({"confirmed": True, "case": link["case"]} if link["confirmed"] else {"confirmed": False})
        elif path == "/v1/links/confirm":
            assert body["code"] == "2018b007"
            link = next(link for link in self.links.values()
                        if link["source"] == token and not link["confirmed"])
            link["confirmed"] = True
            self.sessions[link["claimant"]].add(link["case"])
            self.active[link["claimant"]] = link["case"]
            reply({"case": link["case"]})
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


def test_pwa_english_comparison_idempotent_resume_and_link(browser, web_servers):
    fixture = ApiFixture(web_servers["widget"])
    fixture.drop_receipt_once = True
    with browser.new_context(viewport={"width": 1440, "height": 900}, service_workers="block") as context:
        fixture.install(context)
        page = context.new_page()
        page.add_init_script("""
            if (!sessionStorage.getItem('testRuntimeReleased')) {
                const fetchOriginal = window.fetch.bind(window);
                const startup = new Promise(resolve => {
                    window.resumeTestStartup = () => {
                        sessionStorage.setItem('testRuntimeReleased', 'true');
                        resolve();
                    };
                });
                window.fetch = (resource, ...options) => resource === '/runtime.json'
                    ? startup.then(() => fetchOriginal(resource, ...options))
                    : fetchOriginal(resource, ...options);
            }
        """)
        page.goto(web_servers["pwa"], wait_until="commit")
        language = page.locator("#lang")
        language.wait_for(state="attached")
        assert language.is_disabled()
        page.evaluate("window.resumeTestStartup()")
        page.get_by_label("Язык").select_option("en")
        page.get_by_role("button", name="Search by preferences").click()
        page.get_by_label("Travel date").fill("2027-04-01")
        page.get_by_label("Travelers").fill("4")
        page.get_by_label("Route or preferences").fill("Nesvizh")
        page.get_by_role("button", name="Find trips").click()
        page.get_by_role("heading", name="Trip options").wait_for()
        page.reload()
        page.get_by_role("button", name="Compare").click()
        assert page.get_by_role("table").get_by_text("125 BYN").is_visible()
        assert fixture.calls[0]["lang"] == "en"
        assert fixture.calls[0]["mode"] == "manual"
        assert len(fixture.calls) == 1  # Server accepted, but the HTTP response was lost.
        assert page.get_by_text("Visit the Viapol website").count() == 0

        page.get_by_role("button", name="Continue in…").click()
        page.locator("#target").select_option("widget")
        page.get_by_role("button", name="Create link").click()
        with page.expect_popup() as popup:
            page.get_by_role("link", name="Open link").click()
        other = popup.value.frame_locator("iframe")
        other.get_by_text("2018b007").wait_for()
        assert other.get_by_text("Here are matching trips.").count() == 0
        page.get_by_label("Code from the other interface").fill("2018b007")
        page.get_by_role("button", name="Confirm", exact=True).click()
        other.get_by_text("Here are matching trips.").wait_for(timeout=8000)
        other.get_by_role("button", name="Хочу поехать").first.click()
        other.get_by_text("Запрос передан.").wait_for()
        assert fixture.calls[-1]["case"] == fixture.calls[0]["case"]

        # Confirming the same case again should succeed even though its number does not change.
        page.get_by_role("button", name="Create link").click()
        with page.expect_popup() as repeated:
            page.get_by_role("link", name="Open link").click()
        same_case = repeated.value.frame_locator("iframe")
        same_case.get_by_text("2018b007").wait_for()
        page.get_by_label("Code from the other interface").fill("2018b007")
        page.get_by_role("button", name="Confirm", exact=True).click()
        same_case.locator("#claim-details").wait_for(state="hidden", timeout=6000)
        same_case.get_by_text("Запрос передан.").wait_for()


def test_widget_mobile_offline_draft_context_and_first_show(browser, web_servers):
    fixture = ApiFixture(web_servers["widget"])
    with browser.new_context(viewport={"width": 390, "height": 700}, service_workers="block") as context:
        fixture.install(context)
        page = context.new_page()
        page.goto(web_servers["widget"])
        opener = page.get_by_role("button", name="Подобрать поездку")
        opener.focus()
        page.keyboard.press("Enter")
        iframe = page.locator("iframe")
        bounds = iframe.bounding_box()
        assert bounds and bounds["width"] == 390 and bounds["height"] == 700
        chat = page.frame_locator("iframe")
        composer = chat.get_by_role("textbox", name="Ваше сообщение")
        chat.locator('body[data-ready]').wait_for()
        context.set_offline(True)
        composer.fill("Несвиж, нас четверо")
        chat.get_by_role("button", name="Отправить").click()
        chat.get_by_text("Нет связи. Сообщение сохранено как черновик.").wait_for()
        assert not fixture.calls
        context.set_offline(False)
        chat.get_by_role("button", name="Отправить").click()
        chat.get_by_text("Вот варианты.").wait_for()
        assert fixture.calls[0]["context"] == "https://viapol.by/assembly/1.1.1.htm"
        first_case = fixture.calls[0]["case"]
        chat.get_by_role("button", name="Свернуть").click()
        opener.wait_for()
        assert opener.evaluate("(button) => button.getRootNode().activeElement === button")
        fixture.message(first_case, "staff", "Встречаемся у вокзала.")
        page.wait_for_timeout(1800)
        assert fixture.receipts == []
        opener.click()
        chat.get_by_text("Встречаемся у вокзала.").scroll_into_view_if_needed()
        for _ in range(20):
            if fixture.receipts:
                break
            page.wait_for_timeout(100)
        assert len(fixture.receipts) == 1
        assert fixture.receipts[0][1]["channel"] == "widget"
        assert fixture.receipts[0][1]["case"] == first_case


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


def test_linked_real_api_and_staff_bot_in_ru_and_en(browser, dialogue_services):
    provider, api_url, servers = dialogue_services
    widget_url, pwa_url = servers["widget"], servers["pwa"]
    check_in_employee(provider, api_url)
    with browser.new_context(viewport={"width": 768, "height": 800}, service_workers="block") as context:
        context.route(re.compile(r"^https?://(?!127\.0\.0\.1(?=[:/]))"), lambda route: route.abort())
        widget = context.new_page()
        widget.goto(widget_url)
        widget.get_by_role("button", name="Подобрать поездку").click()
        chat = widget.frame_locator("iframe")
        chat.locator('body[data-ready]').wait_for()
        send_text(chat, "Ваше сообщение", "Отправить", f"Несвиж, нас 4 {provider.day}")
        chat.get_by_role("button", name="Хочу поехать").first.wait_for()

        en = context.new_page()
        en.goto(pwa_url)
        en.get_by_label("Язык").select_option("en")
        send_text(en, "Your message", "Send", f"Mir, 2 adults {provider.day}")
        en.get_by_role("button", name="I want to go").first.wait_for()
        en.get_by_role("textbox", name="Your message").fill("My draft for Mir")

        chat.get_by_role("button", name="Продолжить в…").click()
        chat.locator("#target").select_option("pwa")
        chat.get_by_role("button", name="Создать ссылку").click()
        with widget.expect_popup() as popup:
            chat.get_by_role("link", name="Открыть ссылку").click()
        linked = popup.value
        linked.locator("#claim-details").wait_for()
        assert linked.get_by_text(f"Несвиж, нас 4 {provider.day}", exact=False).count() == 0
        code = linked.locator("#claim-code").text_content()
        chat.get_by_label("Код из нового интерфейса").fill(code)
        chat.get_by_role("button", name="Подтвердить", exact=True).click()
        linked.get_by_text(f"Несвиж, нас 4 {provider.day}", exact=False).wait_for(timeout=8000)
        assert linked.get_by_role("textbox", name="Your message").input_value() == ""

        en.bring_to_front()
        en.get_by_role("button", name="I want to go").first.click()
        en.get_by_text("I’m passing", exact=False).wait_for()
        assert en.get_by_role("textbox", name="Your message").input_value() == "My draft for Mir"
        en.close()
        widget.bring_to_front()
        chat.get_by_role("button", name="Продолжить в…").click()
        chat.get_by_role("button", name="Хочу поехать").first.click()
        chat.get_by_text("Передаю выбранный выезд", exact=False).wait_for()
        ru_summary = provider.wait_for("staff", 700, lambda m: m["text"].startswith("Просьба:"))[0]
        en_summary = provider.wait_for("staff", 700, lambda m: m["text"].startswith("Request:"))[0]
        assert ru_summary["message_thread_id"] != en_summary["message_thread_id"]
        chat.get_by_role("button", name="Свернуть").click()
        linked.bring_to_front()
        provider.push("staff", 700, "Место сбора у гостиницы.", topic=ru_summary["message_thread_id"])
        provider.push("staff", 700, "Meet at the station.", topic=en_summary["message_thread_id"])
        linked.get_by_role("button", name="New reply from staff in conversation #", exact=False).wait_for()
        linked.get_by_text("Место сбора у гостиницы.", exact=False).scroll_into_view_if_needed()
        initial_receipt = provider.wait_for("staff", 700, lambda message:
            message.get("message_thread_id") == ru_summary["message_thread_id"]
            and message["text"] == "Показано в PWA")
        assert len(initial_receipt) == 1
        widget.bring_to_front()
        widget.get_by_role("button", name="Подобрать поездку").click()
        chat.get_by_text("Место сбора у гостиницы.", exact=False).scroll_into_view_if_needed()
        with provider.changed:
            assert provider.changed.wait_for(lambda: any(
                bot == "staff" and method == "editMessageText"
                and message.get("message_thread_id") == ru_summary["message_thread_id"]
                and message.get("text") == "Показано в виджете и PWA"
                for bot, method, message in provider.sent
            ), timeout=12)
        assert linked.get_by_text("Meet at the station.", exact=False).count() == 0
        linked.bring_to_front()
        linked.get_by_role("button", name="New reply from staff in conversation #", exact=False).click()
        linked.get_by_text("Meet at the station.", exact=False).wait_for()
        assert linked.get_by_text("Место сбора у гостиницы.", exact=False).count() == 0
        assert linked.get_by_role("textbox", name="Your message").input_value() == "My draft for Mir"


def test_telegram_departure_handoff_reaches_staff_and_both_linked_web_chats(browser, dialogue_services):
    provider, api_url, servers = dialogue_services
    provider.day = (datetime.now(ZoneInfo("Europe/Minsk")).date() + timedelta(days=1)).isoformat()
    request = "Хочу на завтра на экскурсию 2 человека"
    provider.push("public", 101, request)
    navigation = provider.wait_for("public", 101, lambda m: any(
        button.get("callback_data", "").startswith("/continue ")
        for row in m.get("reply_markup", {}).get("inline_keyboard", []) for button in row
    ))[0]
    buttons = {button["text"]: button["callback_data"]
               for row in navigation["reply_markup"]["inline_keyboard"] for button in row}
    card = provider.wait_for("public", 101, lambda m: provider.day in m["text"] and "reply_markup" in m)[0]
    provider.push("public", 101, callback=card["reply_markup"]["inline_keyboard"][0][0]["callback_data"])

    admin_summary = provider.wait_for("staff", 800, lambda m: m["text"].startswith("Просьба:"))[0]
    assert provider.day in admin_summary["text"] and "Участники: 2" in admin_summary["text"]
    assert "Ориентир ответа" in admin_summary["text"]
    assert not any(role == "staff" and args.get("chat_id") == 700 for role, _, args in provider.sent)
    acknowledgement = "Сотрудник Виаполя получил ваше обращение."
    provider.wait_for("public", 101, lambda m: m["text"] == acknowledgement)

    with browser.new_context(viewport={"width": 768, "height": 800}, service_workers="block") as context:
        context.route(re.compile(r"^https?://(?!127\.0\.0\.1(?=[:/]))"), lambda route: route.abort())
        chats = []
        for role, label in (("pwa", "Продолжить в приложении"), ("widget", "Продолжить на сайте")):
            provider.push("public", 101, callback=buttons[label])
            link = provider.wait_for("public", 101, lambda m: m["text"].startswith(servers[role]))[0]["text"]
            page = context.new_page()
            assert page.goto(link).ok
            chat = page.frame_locator("iframe") if role == "widget" else page
            chat.locator("#claim-details").wait_for()
            history_entry = chat.locator("#history article.tourist").filter(has_text=request)
            assert history_entry.count() == 0
            code = chat.locator("#claim-code").text_content()
            provider.push("public", 101, f"/confirm {code}")
            history_entry.wait_for()
            chat.locator("#history article.system").filter(has_text=acknowledgement).wait_for()
            chats.append(chat)

        check_in_employee(provider, api_url)
        summary = provider.wait_for("staff", 700, lambda m: m["text"].startswith("Просьба:"))[0]
        assert provider.day in summary["text"] and "Участники: 2" in summary["text"]
        assert summary["text"].splitlines()[-1] == admin_summary["text"].splitlines()[-1]
        answer = "Место сбора у касс."
        provider.push("staff", 700, answer, topic=summary["message_thread_id"])
        provider.wait_for("public", 101, lambda m: answer in m["text"])
        for chat in chats:
            chat.get_by_text(answer, exact=False).wait_for()

        followup = "Подойдём за десять минут."
        send_text(chats[-1], "Ваше сообщение", "Отправить", followup)
        forwarded = provider.wait_for("staff", 700, lambda m: m["text"] == followup)
        assert [m["message_thread_id"] for m in forwarded] == [summary["message_thread_id"]]
        assert len(provider.wait_for("public", 101, lambda m: m["text"] == acknowledgement)) == 1


@pytest.mark.parametrize("language,telegram_id", [("ru", 101), ("en", 102)])
def test_real_processes_stream_into_telegram_widget_and_pwa(browser, dialogue_services, language, telegram_id):
    provider, _, servers = dialogue_services
    en = language == "en"
    text = ("Nesvizh, 2 adults on " if en else "Несвиж, нас 2 ") + provider.day
    final = "Here are matching departures." if en else "Вот подходящие выезды."
    provider.push("public", telegram_id, "/continue")
    menu = provider.wait_for("public", telegram_id, lambda msg: "reply_markup" in msg)[0]
    actions = {button["callback_data"] for row in menu["reply_markup"]["inline_keyboard"] for button in row}

    with browser.new_context(service_workers="block") as context:
        context.route(re.compile(r"^https?://(?!127\.0\.0\.1(?=[:/]))"), lambda route: route.abort())
        chats = []
        for role in ("pwa", "widget"):
            action = f"/continue {role}"
            assert action in actions
            provider.push("public", telegram_id, callback=action)
            link = provider.wait_for("public", telegram_id, lambda msg: msg["text"].startswith(servers[role]))[0]["text"]
            page = context.new_page()
            assert page.goto(link).ok
            chat = page.frame_locator("iframe") if role == "widget" else page
            chat.locator("#claim-details").wait_for()
            provider.push("public", telegram_id, f"/confirm {chat.locator('#claim-code').text_content()}")
            chat.locator("#claim-details").wait_for(state="hidden")
            chats.append((role, page, chat))

        def rendered(method):
            return [args for role, sent, args in provider.sent if role == "public" and sent == method
                    and args["chat_id"] == telegram_id and args.get("text", "").startswith(final[:8])]

        provider.release_model_chunk.clear()
        provider.release_model_end.clear()
        provider.push("public", telegram_id, text)
        try:
            with provider.changed:
                assert provider.changed.wait_for(lambda: bool(rendered("sendMessageDraft")), timeout=22), (
                    provider.model_calls, [(method, args.get("text")) for role, method, args in provider.sent
                                           if role == "public" and args.get("chat_id") == telegram_id]
                )
                first, = rendered("sendMessageDraft")
                assert len(first["text"]) == 8 and not rendered("sendMessage")
                assert "reply_markup" not in first
            for _, _, chat in chats:
                draft = chat.locator("#history article[data-draft]")
                draft.wait_for()
                assert len(draft.all()) == 1 and final[:8] in draft.text_content()
                assert chat.locator("#history article.ai[data-id]").count() == 0
            assert not any(provider.day in fields.get("text", "") and "reply_markup" in fields
                           for role, method, fields in provider.sent if role == "public" and method == "sendMessage")
            provider.release_model_chunk.set()
            with provider.changed:
                assert provider.changed.wait_for(lambda: len(rendered("sendMessageDraft")) >= 2, timeout=8)
                assert {entry["draft_id"] for entry in rendered("sendMessageDraft")} == {first["draft_id"]}
            for _, _, chat in chats:
                chat.locator("#history article[data-draft]").filter(has_text=final[:16]).wait_for()
        finally:
            provider.release_model_chunk.set()
            provider.release_model_end.set()

        assert len(provider.wait_for("public", telegram_id, lambda msg: msg["text"].startswith(final))) == 1
        for role, page, chat in chats:
            history = chat.locator("#history article.ai[data-id]").filter(has_text=final)
            history.wait_for()
            assert history.count() == 1 and chat.locator("#history article[data-draft]").count() == 0
            page.reload()
            if role == "widget":
                page.get_by_role("button", name=re.compile(r"Подобрать поездку|Find a trip")).click()
            history.wait_for()
            assert history.count() == 1 and chat.locator("#history article[data-draft]").count() == 0
