"""The provisional reply is published before the single durable answer."""
import json
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from types import SimpleNamespace
from uuid import uuid4

import pytest
from psycopg.types.json import Jsonb

from services.api.viapol import dialogue, store
from tests.test_telegram_isolation import client as client  # noqa: PLC0414
from tests.test_telegram_isolation import update
from tests.test_web_journey import new_session


@pytest.fixture
def model(client, monkeypatch):
    first, second, finish = Event(), Event(), Event()
    state = {"calls": [], "fail": False}
    with store.connect() as db:
        settings = store.config(db)
        for role in ("primary", "fallback"):
            settings["models"][role].update(name=role, url="http://127.0.0.1:1/v1")
            monkeypatch.setenv(f"VIAPOL_LLM_{role.upper()}_KEY", "fake")
        settings["models"]["controller"]["name"] = "controller"
        db.execute("UPDATE settings SET value=%s", (Jsonb(settings),))
    monkeypatch.setattr(dialogue.privacy, "entity_spans", lambda *args: [])

    class Provider:
        def __init__(self, model, **_):
            self.model = model

        async def ainvoke(self, messages):
            state["calls"].append(self.model)
            if self.model == "controller":
                return SimpleNamespace(content="SAFE")
            language = json.loads(messages[-1][1])["language"]
            wording = "How many people are joining you?" if language == "en" else "Сколько человек поедет?"
            return SimpleNamespace(content=json.dumps({"intent": "clarify", "clarification": {
                "missing": ["group size"], "question": wording}}))

        async def astream(self, messages):
            state["calls"].append("public_stream")
            text = messages[-1][1]
            yield SimpleNamespace(content=text[:8])
            assert first.wait(10)
            if state["fail"]:
                raise RuntimeError("internal provider-only data")
            yield SimpleNamespace(content=text[8:16])
            assert second.wait(10)
            yield SimpleNamespace(content=text[16:])
            assert finish.wait(10)

    monkeypatch.setattr(dialogue, "ChatOpenAI", Provider)
    yield state, first, second, finish
    first.set()
    second.set()
    finish.set()


def wait_until(read, ready):
    pause = Event()
    for _ in range(140):
        value = read()
        if ready(value):
            return value
        pause.wait(0.05)
    raise AssertionError("The draft never reached the requested state")


@pytest.mark.parametrize("lang", ["ru", "en"])
@pytest.mark.parametrize("channel", ["pwa", "widget"])
@pytest.mark.parametrize("failure", [False, True])
def test_web_draft_and_final_response(client, model, lang, channel, failure):
    state, first, second, finish = model
    state["fail"] = failure
    case, headers = new_session(client, channel, lang)
    unrelated, unrelated_headers = new_session(client, channel, lang)
    path = f"/v1/history?case={case}"
    text = "Несвиж" if lang == "ru" else "Nesvizh"
    body = {"case": case, "operation": str(uuid4()), "text": text, "lang": lang}

    def history():
        return client.get(path, headers=headers).json()

    with ThreadPoolExecutor() as pool:
        request = pool.submit(client.post, "/v1/messages", headers=headers, json=body)
        try:
            initial = wait_until(history, lambda result: result.get("draft"))
            draft = initial["draft"]
            assert len(draft["text"]) == 8
            assert [item["body"] for item in initial["messages"]] == [text]
            assert not initial["options"] and not initial["actions"]
            assert client.get(f"/v1/history?case={unrelated}", headers=unrelated_headers).json()["draft"] is None
            first.set()
            if not failure:
                next_view = wait_until(history, lambda result: len((result.get("draft") or {}).get("text", "")) > 8)
                assert next_view["draft"]["id"] == draft["id"]
                assert next_view["draft"]["text"].startswith(draft["text"])
        finally:
            first.set()
            second.set()
            finish.set()
        assert request.result(timeout=10).is_success

    final = history()
    assert final["draft"] is None
    replies = [item["body"] for item in final["messages"] if item["author"] == "ai"]
    assert len(replies) == 1 and replies[0].startswith(draft["text"])
    assert "internal provider-only data" not in replies[0]
    assert client.post("/v1/messages", headers=headers, json=body).is_success
    assert history()["messages"] == final["messages"]


@pytest.mark.parametrize("lang", ["ru", "en"])
@pytest.mark.parametrize("failure", [False, True])
def test_telegram_draft_command_is_acknowledged_without_a_chat_message(client, model, lang, failure):
    state, first, second, finish = model
    state["fail"] = failure
    event = update(1, 900, "Несвиж" if lang == "ru" else "Nesvizh")
    event["message"]["from"]["language_code"] = lang
    endpoint = "/internal/telegram/public/"

    def ready_draft():
        with store.connect() as db:
            return db.execute("SELECT 1 FROM outbox WHERE method='sendMessageDraft' AND status='ready'").fetchone()

    with ThreadPoolExecutor() as pool:
        request = pool.submit(client.post, endpoint + "updates", json=event)
        try:
            # Let the draft replace the transient status before polling Telegram.
            wait_until(ready_draft, bool)
            draft = wait_until(lambda: client.post(endpoint + "next").json(), bool)
            assert draft["method"] == "sendMessageDraft"
            assert draft["args"]["chat_id"] == 900 and len(draft["args"]["text"]) == 8
            path = f"{endpoint}{draft['id']}"
            receipt = {"lease": draft["lease"]}
            assert client.post(path + "/begin", json=receipt).json() == {"send": True}
            assert client.post(path + "/ack", json=receipt).json() == {"sent": True}
            with store.connect() as db:
                assert db.execute("SELECT count(*) AS n FROM messages WHERE author='ai'").fetchone()["n"] == 0
        finally:
            first.set()
            second.set()
            finish.set()
        assert request.result(timeout=10).is_success
    final = client.post(endpoint + "next").json()
    assert final["method"] == "sendMessage" and final["args"]["text"].startswith(draft["args"]["text"])
    assert "internal provider-only data" not in final["args"]["text"]
    with store.connect() as db:
        assert not db.execute("SELECT 1 FROM inbox WHERE event ? 'response_draft'").fetchone()
