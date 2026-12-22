"""Tourist feedback in the independent web clients with controlled HTTP and SSE timing."""
import json
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import pytest

from tests.test_web_ui import ApiFixture, open_website
from tests.test_web_ui import browser as browser  # noqa: PLC0414
from tests.test_web_ui import web_servers as web_servers  # noqa: PLC0414

HEADERS = {"Access-Control-Allow-Origin": "*"}
IDLE = {"phase": "idle", "request": None, "operation": None}


class FeedbackApi(ApiFixture):
    def __init__(self, mode):
        super().__init__()
        self.mode = mode
        self.progress = IDLE
        self.sessions["session-100"] = {100}
        self.active["session-100"] = 100
        self.streams = []
        self.receipts = []

    def handle(self, route, request):
        url = urlsplit(request.url)
        if request.method == "GET" and url.path == "/v1/events":
            self.streams.append(route)
        elif request.method == "GET" and url.path == "/v1/history":
            after = int(parse_qs(url.query)["after"][0])
            route.fulfill(headers=HEADERS, json={
                "case": 100, "messages": [m for m in self.messages.get(100, []) if m["id"] > after],
                "settings": self.settings, "mode": self.mode, "progress": self.progress,
                "options": self.options.get(100, []),
            })
        elif request.method == "POST" and url.path == "/v1/messages":
            data = request.post_data_json
            self.calls.append(data)
            self.operations[100, data["operation"]] = True
            self.receipts.append(route)
        else:
            super().handle(route, request)

    def open(self, context, web_servers, channel, lang):
        self.install(context)
        context.add_init_script(f"localStorage.setItem('viapol:{channel}:token', '\"session-100\"')")
        page, view = open_website(context, web_servers, channel, lang)
        assert urlsplit(page.url).netloc == urlsplit(web_servers[channel]).netloc
        self.page = page
        return page, view

    def emit(self, *events):
        self.page.evaluate("0")  # Dispatch intercepted SSE after expect_request.
        stream = "".join(f"event: {event}\ndata: {json.dumps(data)}\n\n" for event, data in events)
        self.streams.pop(0).fulfill(headers=HEADERS, content_type="text/event-stream", body=stream)


def is_stream(request):
    return request.method == "GET" and "/v1/events?" in request.url


@pytest.mark.parametrize("channel", ["pwa", "widget"])
@pytest.mark.parametrize("lang,width", [("ru", 390), ("en", 1280)])
def test_staff_feedback_replaces_pending_and_survives_late_receipt(browser, web_servers, channel, lang, width):
    from playwright.sync_api import expect

    api = FeedbackApi("waiting")
    en = lang == "en"
    deadline = "Expected by 18:30" if en else "Ориентир ответа — до 18:30"
    api.message(100, "system", deadline)
    with browser.new_context(service_workers="block", viewport={"width": width, "height": 800}) as context:
        page, view = api.open(context, web_servers, channel, lang)
        assert page.evaluate("innerWidth") == width
        expect(view.get_by_text("Waiting for a staff member" if en else "Ожидаем назначения сотрудника")).to_be_visible()
        with page.expect_request(is_stream):
            api.emit(("mode", {"mode": "human"}))
            expect(view.get_by_text("Viapol staff will reply" if en else "Вам ответит сотрудник Виаполя")).to_be_visible()
            api.mode = "human"
        text = "Four of us" if en else "Нас четверо"
        view.locator("#text").fill(text)
        with page.expect_request(lambda req: req.method == "POST" and req.url.endswith("/v1/messages")):
            view.locator("#send").click()
        expect(view.get_by_text("Waiting to send" if en else "Ожидает отправки", exact=True)).to_have_count(1)
        api.message(100, "tourist", text)
        api.progress = {"request": 2, "operation": api.calls[0]["operation"], "phase": "forwarding"}
        status = view.get_by_role("log").get_by_role("status")
        with page.expect_request(is_stream):
            api.emit(("progress", api.progress), ("message", api.messages[100][-1]))
            expect(status).to_contain_text("Forwarding" if en else "Передаю его сотруднику")
            expect(view.locator("#pending article")).to_have_count(0)
            expect(status).to_be_in_viewport()
        api.progress = api.progress | {"phase": "forward_unknown" if en else "forward_delay"}
        with page.expect_request(is_stream):
            api.emit(("progress", api.progress))
            expect(status).to_contain_text("couldn’t confirm delivery" if en else "задерживается")
        earlier = api.progress
        api.progress = api.progress | {"phase": "forwarded"}
        with page.expect_request(is_stream):
            api.emit(("progress", api.progress), ("progress", earlier))
            expect(status).to_contain_text("Sent to" if en else "Сообщение отправлено сотруднику")
        reply = "Booked for four" if en else "Забронировали на четверых"
        api.message(100, "staff", reply)
        api.progress = IDLE
        api.emit(("progress", IDLE), ("message", api.messages[100][-1]), ("message", api.messages[100][-1]))
        expect(view.get_by_role("log").locator("article.staff")).to_contain_text(reply)
        if en:
            status = view.locator("#status")
            status.evaluate("""element => {
                window.staleStatus = false;
                new MutationObserver(() => { if (element.textContent) window.staleStatus = true; })
                    .observe(element, {childList: true});
            }""")
            with page.expect_event("requestfailed", predicate=lambda req: req.url.endswith("/v1/messages")):
                api.receipts.pop().abort()
            assert not status.evaluate("() => window.staleStatus")
        else:
            with page.expect_response(lambda res: res.url.endswith("/v1/messages")):
                api.receipts.pop().fulfill(headers=HEADERS, json={"accepted": True, "case": 100})
        expect(view.locator("#status")).to_be_empty()
        assert [entry.splitlines()[-1] for entry in view.locator("#history article").all_inner_texts()] == [
            deadline, text, reply,
        ]
        assert len(api.calls) == 1


@pytest.mark.parametrize("channel", ["pwa", "widget"])
@pytest.mark.parametrize("lang", ["ru", "en"])
def test_queue_recovery_and_older_operation_cannot_replace_current_search(browser, web_servers, channel, lang):
    from playwright.sync_api import expect

    api = FeedbackApi("ai")
    en = lang == "en"
    api.message(100, "tourist", "Mir")
    api.progress = {"phase": "queued", "request": 1, "operation": str(uuid4())}
    with browser.new_context(service_workers="block") as context:
        page, view = api.open(context, web_servers, channel, lang)
        expect(view.get_by_text("The assistant will reply" if en else "Вам ответит помощник")).to_be_visible()
        status = view.get_by_role("log").get_by_role("status")
        expect(status).to_contain_text("queued" if en else "ждёт обработки")
        old = api.progress
        api.message(100, "tourist", "Nesvizh")
        api.progress = {"phase": "searching", "request": 2, "operation": str(uuid4())}
        with page.expect_request(is_stream):
            api.emit(("progress", api.progress), ("message", api.messages[100][-1]), ("progress", old))
            expect(status).to_have_text("Checking your request…" if en else "Проверяю ваш запрос…")
        reply = "Found a departure" if en else "Нашёл выезд"
        api.message(100, "ai", reply)
        api.options[100] = api.fixture_options()
        api.progress = IDLE
        api.emit(("progress", IDLE), ("message", api.messages[100][-1]), ("progress", old))
        expect(view.locator("#history article.ai")).to_contain_text(reply)
        expect(view.locator("#options article")).to_have_count(2, timeout=12000)
        expect(view.locator("#status")).to_be_empty()
