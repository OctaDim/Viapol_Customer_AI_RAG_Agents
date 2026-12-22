"""Exercise the real API and both bot entry points against loopback test providers."""
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
from contextlib import ExitStack, closing, contextmanager
from datetime import date, datetime, timedelta
from email import policy
from email.parser import BytesParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Condition, Event, Thread
from urllib.parse import parse_qs
from uuid import uuid4
from zoneinfo import ZoneInfo

import httpx
import psycopg
import pytest
from psycopg import sql

ROOT = Path(__file__).resolve().parents[1]
TOKENS = {"public": "100000:A-test-token", "staff": "200000:B-test-token"}


class Providers:
    def __init__(self):
        self.changed = Condition()
        self.updates = {role: [] for role in TOKENS}
        self.sent = []
        self.offsets = {}
        self.update_ids = dict.fromkeys(TOKENS, 0)
        self.webhooks = {role: {} for role in TOKENS}
        self.day = (date.today() + timedelta(days=12)).isoformat()
        self.schedule_released = Event()
        self.schedule_released.set()
        self.schedule_photo = None
        self.schedule_photos: dict[int, str] = {}
        self.rejected_photo = None
        self.delivery_faults: dict[tuple[str, str], str] = {}
        self.schedule_reads = 0
        self.model_calls = []
        self.release_model_chunk = Event()
        self.release_model_chunk.set()
        self.release_model_end = Event()
        self.release_model_end.set()

    def push(self, role, chat, text=None, topic=None, callback=None, *, enqueue=True):
        with self.changed:
            self.update_ids[role] += 1
            seq = self.update_ids[role]
            author = {"id": chat, "first_name": "Tester", "is_bot": False,
                          "language_code": "en" if chat == 102 else "ru"}
            msg = {"message_id": seq, "from": author, "chat": {"id": chat, "type": "private"},
                   "date": int(time.time())}
            if topic:
                msg["message_thread_id"] = topic
            if callback:
                content = {"callback_query": {"id": str(seq), "from": author, "message": msg,
                                               "data": callback, "chat_instance": "integration"}}
            else:
                content = {"message": dict(msg, text=text)}
            event = dict(content, update_id=seq)
            if enqueue:
                self.updates[role].append(event)
            self.changed.notify_all()
            return event

    def telegram(self, role, method, args):
        with self.changed:
            if method == "getUpdates":
                assert not self.webhooks[role], "Polling while this bot has a webhook"
                offset = max(int(args.get("offset", 0)), self.offsets.get(role, 0))
                self.offsets[role] = offset
                self.changed.notify_all()
                queue = self.updates[role]
                self.changed.wait_for(lambda: queue and queue[-1]["update_id"] >= offset, timeout=0.25)
                return [item for item in queue if item["update_id"] >= offset]
            if method == "getMe":
                return {
                    "id": 1234 if role == "public" else 1235, "first_name": "Test bot",
                    "is_bot": True, "username": f"viapol_test_{role}", "has_topics_enabled": role == "staff",
                    "can_join_groups": False, "can_read_all_group_messages": False, "supports_guest_queries": False,
                    "supports_inline_queries": False, "needs_inline_query_location": False,
                    "can_connect_to_business": False, "has_main_web_app": False,
                    "allows_users_to_create_topics": False, "has_topic_sidebar": False,
                    "can_manage_bots": False, "supports_join_request_queries": False,
                }
            if method == "getWebhookInfo":
                return {"url": self.webhooks[role].get("url", ""), "has_custom_certificate": False, "pending_update_count": 0}
            if method in {"setWebhook", "deleteWebhook"}:
                assert args.get("drop_pending_updates") not in {True, "true", "True", "1"}
                self.webhooks[role] = {key: args[key] for key in ("url", "secret_token")} if method == "setWebhook" else {}
                self.changed.notify_all()
                return True
            entry = dict(args)
            for key in ("chat_id", "message_thread_id"):
                if key in entry:
                    entry[key] = int(entry[key])
            if isinstance(entry.get("reply_markup"), str):
                entry["reply_markup"] = json.loads(entry["reply_markup"])
            message_id = len(self.sent) + 1
            if method in {"editMessageText", "pinChatMessage"}:
                original_id = int(entry["message_id"])
                original_role, _, original = self.sent[original_id - 1]
                assert original_role == role and original["chat_id"] == entry["chat_id"]
                if "message_thread_id" in original:
                    entry["message_thread_id"] = original["message_thread_id"]
            self.sent.append((role, method, entry))
            self.changed.notify_all()
            if method == "createForumTopic":
                return {"message_thread_id": message_id, "name": args["name"], "icon_color": 7322096}
            if method in {"sendMessage", "editMessageText", "sendPhoto"}:
                message_id = int(entry.get("message_id", message_id))
                return {"message_id": message_id, "date": int(time.time()),
                            "chat": {"id": entry["chat_id"], "type": "private"}, "text": args.get("text", args.get("caption"))}
            return True

    def wait_for(self, role, chat, predicate, count=1):
        def matches():
            return [args for sender, method, args in self.sent
                    if sender == role and (method == "sendMessage" or
                                           (role == "public" and method == "editMessageText"))
                    and args["chat_id"] == chat and predicate(args)]
        with self.changed:
            assert self.changed.wait_for(lambda: len(matches()) >= count, timeout=40), (
                role, chat, [(sender, method, msg) for sender, method, msg in self.sent])
            return matches()

    def schedule(self):
        with self.changed:
            self.schedule_reads += 1
        assert self.schedule_released.wait(40), "Test did not release the schedule"
        rows = []
        for idx, route in enumerate(["Несвиж"] * 3 + ["Мир"] * 3):
            address = self.schedule_photos.get(idx, self.schedule_photo)
            photo = f'<img src="{address}">' if address else ""
            rows.append(f'<tr class="tourTrbelassmb"><td><a id="VApublish_ahref_t{idx}" '
                        f'href="https://viapol.by/t{idx}">{route} {idx}</a>{photo}'
                        f'<div id="VApublish_pldc_{self.day}">5</div>'
                        f'<td class=tourTdbelassmb5>{route}<td class=tourTdbelassmb6>180<tr>')
        return ("<html>" + "".join(rows) + "</html>").encode()


@contextmanager
def test_providers(state):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def reply(self, content, content_type, status=200):
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            try:
                self.wfile.write(content)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def model_stream(self, fields):
            reply = fields["messages"][-1]["content"]
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            try:
                for index, part in enumerate((reply[:8], reply[8:16], reply[16:])):
                    if index == 1:
                        state.release_model_chunk.wait(18)
                    if index == 2:
                        state.release_model_end.wait(18)
                    event = {"id": "test-stream", "object": "chat.completion.chunk", "created": 0,
                             "model": fields["model"], "choices": [{"index": 0, "finish_reason": None,
                             "delta": {"role": "assistant", "content": part}}]}
                    self.wfile.write(("data: " + json.dumps(event) + "\n\n").encode())
                    self.wfile.flush()
                self.wfile.write(b"data: [DONE]\n\n")
            except (BrokenPipeError, ConnectionResetError):
                pass

        def do_GET(self):
            if re.fullmatch(r"/t[0-5]", self.path):
                page = ('<div class="psubtitle">Программа</div>'
                        '<div class="ptourtextbr">Посещение замка</div>'
                        '<div class="ptextcostinclude">Автобус</div>')
                self.reply(page.encode(), "text/html; charset=utf-8")
            else:
                self.reply(state.schedule(), "text/html; charset=utf-8")

        def do_POST(self):
            body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            media = self.headers.get("Content-Type", "")
            if media.startswith("application/json"):
                fields = json.loads(body)
            elif media.startswith("multipart/"):
                mime = BytesParser(policy=policy.default).parsebytes(
                    f"Content-Type: {media}\r\n\r\n".encode() + body)
                fields = {part.get_param("name", header="content-disposition"): part.get_payload(decode=True).decode(part.get_content_charset() or "utf-8")
                          for part in mime.iter_parts()}
            else:
                fields = {k: v[-1] for k, v in parse_qs(body.decode()).items()}
            if self.path.endswith("/chat/completions"):
                state.model_calls.append(fields["model"])
                if fields.get("stream"):
                    self.model_stream(fields)
                    return
                if fields["model"] == "controller":
                    result = "SAFE"
                elif fields["messages"][0]["content"].startswith("Translate the supplied plain text into English"):
                    result = "Translated request for the employee."
                elif fields["messages"][0]["content"].startswith("Translate the supplied plain text into Russian"):
                    result = "Перевод запроса для сотрудника."
                else:
                    user_content = fields["messages"][-1]["content"]
                    try:
                        payload = json.loads(user_content)
                    except (TypeError, ValueError):
                        payload = None
                    if isinstance(payload, dict) and "fragments" in payload:
                        request = payload["fragments"][0]
                        details = {"intent": "plan"}
                        match = re.search(r"(Несвиж|Мир|Mir)", request, re.IGNORECASE)
                        if match:
                            details["route"] = "Несвиж" if match[0].lower() == "несвиж" else "Мир"
                        group = re.search(r"(?:нас[ ,]+(\d+)|(\d+) (?:adults|человека))", request)
                        if group:
                            details["people"] = int(group[1] or group[2])
                        budget = re.search(r"(?:до|budget)\s+(\d+)\s+BYN", request, re.IGNORECASE)
                        if budget:
                            details["budget"] = {"amount": budget[1], "currency": "BYN", "basis": "group"}
                        day = re.search(r"\d{4}-\d{2}-\d{2}", request)
                        selected = day[0] if day else state.day if "завтра" in request else None
                        if selected:
                            details["date_options"] = [{"start": selected, "end": selected}]
                        if request in ("Подберите поездку", "Help me choose a tour"):
                            wording = ("Сколько человек планируют поехать?" if payload["language"] == "ru"
                                       else "How many people will be travelling?")
                            details["clarification"] = {"missing": ["party size"], "question": wording}
                        result = json.dumps(details, ensure_ascii=False)
                    else:
                        result = "How many people / Сколько человек?"
                response = {"id": "test", "object": "chat.completion", "created": 0, "model": fields["model"],
                            "choices": [{"index": 0, "finish_reason": "stop",
                                         "message": {"role": "assistant", "content": result}}]}
            else:
                token, method = self.path.strip("/").split("/")
                role = next((name for name, value in TOKENS.items() if "bot" + value == token), None)
                if role is None:
                    self.reply(b'{"ok":false,"error_code":401,"description":"Unauthorized"}',
                               "application/json", status=401)
                    return
                with state.changed:
                    fault = state.delivery_faults.pop((method, fields.get("text", fields.get("caption", ""))), None)
                if fault == "retry":
                    error = {"ok": False, "error_code": 429, "description": "Too Many Requests: retry after 1",
                             "parameters": {"retry_after": 1}}
                    self.reply(json.dumps(error).encode(), "application/json", status=429)
                    return
                result = state.telegram(role, method, fields)
                if fault == "lost_response":
                    self.close_connection = True
                    return
                if method == "sendPhoto" and fields.get("photo") == state.rejected_photo:
                    error = {"ok": False, "error_code": 400, "description": "Bad Request: failed to get HTTP URL content"}
                    self.reply(json.dumps(error).encode(), "application/json", status=400)
                    return
                response = {"ok": True, "result": result}
            self.reply(json.dumps(response).encode(), "application/json")

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            thread.join()


vars(test_providers)["__test__"] = False


def free_port():
    with closing(socket.socket()) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def start_process(stack, cmd, cwd, env):
    process = subprocess.Popen(cmd, cwd=cwd, env=env)
    def stop():
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=8)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
    stack.callback(stop)
    return stop


def verify_mixed_receivers(pg, schema, api_base, state, topics):
    role_names = {"public": "tourist", "staff": "staff"}
    with httpx.Client(timeout=5, trust_env=False) as api:
        for webhook_bot in ("staff", "public"):
            with pg.cursor() as cur:
                cur.execute(sql.SQL("SET search_path TO {}").format(sql.Identifier(schema)))
                for role, label in role_names.items():
                    url = f"https://fixture.invalid/telegram/webhook/{role}"
                    cur.execute("""
                        UPDATE settings SET value=jsonb_set(value,ARRAY['telegram_ingress',%s],
                            jsonb_build_object('mode', %s::text, 'webhook_url', %s::text))
                    """, (label, "webhook" if role == webhook_bot else "long_polling", url if role == webhook_bot else ""))

            deadline = time.monotonic() + 15
            while True:
                modes = {role: api.get(api_base + f"/internal/transport/{role}",
                                      headers={"Authorization": f"Bearer test-{role}"}).raise_for_status().json()["webhook"]
                         for role in role_names}
                if all(bool(result["active"]) == (role == webhook_bot) for role, result in modes.items()):
                    break
                assert time.monotonic() < deadline, "API did not receive both mode confirmations"
                time.sleep(0.1)

            tourist = f"Уточнение из сценария {webhook_bot}"
            reply = f"Ответ из темы в сценарии {webhook_bot}"
            events = {
                "public": (101, {"text": tourist}),
                "staff": (700, {"text": reply, "topic": topics[101]}),
            }
            for role, (chat, args) in events.items():
                update = state.push(role, chat, **args, enqueue=role != webhook_bot)
                if role == webhook_bot:
                    url = api_base + f"/telegram/webhook/{role}"
                    secret = state.webhooks[role]["secret_token"]
                    for _ in range(2):
                        response = api.post(url, json=update, headers={"X-Telegram-Bot-Api-Secret-Token": secret})
                        assert response.status_code == 200
                if role == "public":
                    received = state.wait_for("staff", 700, lambda message, text=tourist: message["text"] == text)
                    assert [message["message_thread_id"] for message in received] == [topics[101]]
                else:
                    assert len(state.wait_for("public", 101, lambda message, text=reply: text in message["text"])) == 1


def test_two_isolated_bots_keep_the_original_chats_after_restart(tmp_path, monkeypatch):
    dsn = os.getenv("VIAPOL_TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("Requires an isolated VIAPOL_TEST_DATABASE_URL")
    schema = "process_" + uuid4().hex
    state = Providers()
    with psycopg.connect(dsn, autocommit=True) as pg, ExitStack() as stack:
        pg.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
        stack.callback(pg.execute, sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))
        endpoint = stack.enter_context(test_providers(state))
        folders = {}
        for name in ("api", "public_bot", "staff_bot"):
            folders[name] = shutil.copytree(ROOT / "services" / name, tmp_path / name,
                ignore=shutil.ignore_patterns(".venv", "__pycache__", "*.local.toml", "local", ".env"))
        local = folders["api"] / "config/local"
        local.mkdir(exist_ok=True)
        office_date = datetime.now(ZoneInfo("Europe/Minsk")).date().isoformat()
        (local / "test.toml").write_text(f'''
[staff]
telegram_ids = [700]
[source]
excursions = "{endpoint}/schedule"
tours = "{endpoint}/schedule"
seasonal = "{endpoint}/schedule"
[work_calendar.exceptions."{office_date}"]
hours = ["00:00-23:59"]
[transport]
assignment_wait_seconds = 1
lease_seconds = 8
request_timeout_seconds = 5
delivery_concurrency = 2
telegram_url = "{endpoint}"
poll_seconds = 1
retry_seconds = 0.1
idle_poll_seconds = 0.05
[models.primary]
url = "{endpoint}/v1"
name = "primary"
[models.controller]
name = "controller"
''')
        api_base = f"http://127.0.0.1:{free_port()}"
        clean = {k:v for k,v in os.environ.items() if not k.startswith(
            ("VIAPOL_", "OPENAI_", "LANGSMITH_", "LANGCHAIN_", "PYTHONPATH"))}
        api_env = dict(clean, VIAPOL_DATABASE_URL=dsn, PGOPTIONS=f"-c search_path={schema}",
                       VIAPOL_LLM_PRIMARY_KEY="test-provider", VIAPOL_AIRFLOW_SERVICE_TOKEN="test-airflow",
                       VIAPOL_PUBLIC_SERVICE_TOKEN="test-public", VIAPOL_STAFF_SERVICE_TOKEN="test-staff")
        api_python = os.getenv("VIAPOL_TEST_API_PYTHON") or str(ROOT / "services/api/.venv/bin/python")
        if not Path(api_python).is_file():
            api_python = sys.executable
        def launch_api():
            stop = start_process(stack, [api_python, "-m", "uvicorn", "viapol.app:app", "--port",
                    api_base.rsplit(":",1)[1], "--log-level", "warning"], folders["api"], api_env)
            with httpx.Client(timeout=1, trust_env=False) as client:
                for _ in range(200):
                    try:
                        if client.get(api_base+"/health").is_success:
                            return stop
                    except httpx.TransportError:
                        pass
                    time.sleep(0.1)
            pytest.fail("Isolated API did not become ready")
        api_stop = launch_api()
        def launch_bot(role):
            interpreter = os.getenv("VIAPOL_TEST_BOT_PYTHON") or str(ROOT / "services" / (role+"_bot") / ".venv/bin/python")
            env = dict(clean, VIAPOL_API_URL=api_base)
            env[f"VIAPOL_{role.upper()}_SERVICE_TOKEN"] = "test-"+role
            env[f"VIAPOL_{role.upper()}_BOT_TOKEN"] = TOKENS[role]
            return start_process(stack, [interpreter, "main.py"], folders[role+"_bot"], env)
        public_stop = launch_bot("public")
        staff_stop = launch_bot("staff")
        with httpx.Client(timeout=10, trust_env=False) as client:
            client.post(api_base + "/internal/jobs/health-check", headers={
                "Authorization": "Bearer test-airflow", "Idempotency-Key": "first-shift"
            }).raise_for_status()
        checkin = state.wait_for("staff", 700, lambda msg: "reply_markup" in msg)[0]
        checkin_button = checkin["reply_markup"]["inline_keyboard"][0][0]
        assert checkin_button["text"] == "🟢 Я на работе"
        callback = checkin_button["callback_data"]
        state.push("staff", 700, callback=callback)
        state.wait_for("staff", 700, lambda msg: msg["text"] == "Вы на работе и можете принимать обращения")
        for chat, question in [(101,"Подберите поездку"), (102,"Help me choose a tour")]:
            state.push("public", chat, question)
            # Wait for the actual clarification before providing the next preferences.
            state.wait_for("public", chat, lambda msg: "?" in msg["text"])
        for chat, request in [(101,"Несвиж, нас 4"), (102,"Mir, 2 adults")]:
            state.push("public", chat, request+" "+state.day)
        topics = {}
        summaries = {}
        for chat, route in [(101, "Несвиж"), (102, "Мир")]:
            cards = state.wait_for("public", chat, lambda msg, route=route: "reply_markup" in msg and route in msg["text"], 3)
            pick = cards[0]["reply_markup"]["inline_keyboard"][0][0]
            assert pick["text"] == ("Хочу поехать" if chat == 101 else "I want to go")
            state.push("public", chat, callback=pick["callback_data"])
            summary = state.wait_for("staff", 700, lambda msg, route=route: route in msg["text"] and
                    msg["text"].startswith(("Просьба", "Request")))[0]
            topics[chat] = summary["message_thread_id"]
            summaries[chat] = summary
            card = state.wait_for("staff", 700, lambda msg, chat=chat: msg.get("message_thread_id") == topics[chat]
                                  and "Последнее сообщение туриста:" in msg["text"])[0]
            assert "pick:" not in card["text"]
            assert f"Последнее сообщение туриста: {pick['text']}" in card["text"]
        assert topics[101] != topics[102]

        # Keep a real polling receipt committed while the background worker is held back.
        pg.execute(sql.SQL("SET search_path TO {}").format(sql.Identifier(schema)))
        pg.execute("""
            CREATE FUNCTION hold_recovery_fixture() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                NEW.next_attempt := now() + interval '1 day';
                RETURN NEW;
            END
            $$
        """)
        pg.execute("""
            CREATE TRIGGER hold_recovery_fixture BEFORE INSERT ON inbox FOR EACH ROW
            WHEN (NEW.bot='public' AND NEW.stream_key='103') EXECUTE FUNCTION hold_recovery_fixture()
        """)
        recovery_event = state.push("public", 103, "/start")["update_id"]
        with state.changed:
            assert state.changed.wait_for(lambda: state.offsets.get("public", 0) > recovery_event, timeout=15)
        recovery_row = (str(recovery_event),)
        assert pg.execute("SELECT done,attempts FROM inbox WHERE bot='public' AND seq=%s", recovery_row).fetchone() == (False, 0)
        # Telegram can show a card before its delivery and pin receipts reach the API.
        # The only job intentionally interrupted here is the durable polling input.
        deadline = time.monotonic() + 15
        while pg.execute("""
            SELECT 1 FROM outbox o JOIN topics t ON t.staff_id=o.target AND t.case_id=o.case_id
            WHERE o.bot='staff' AND o.status='ready' AND t.thread=ANY(%s) LIMIT 1
        """, (list(topics.values()),)).fetchone():
            assert time.monotonic() < deadline, "Staff topic still has an unacknowledged delivery before restart"
            time.sleep(0.05)
        staff_stop()
        api_stop()
        folders["staff_bot"] = folders["staff_bot"].rename(tmp_path / "relocated-staff")
        api_base = f"http://127.0.0.1:{free_port()}"
        launch_api()
        # The public process is also relocated so it reads the new endpoint.
        public_stop()
        folders["public_bot"] = folders["public_bot"].rename(tmp_path / "relocated-public")
        launch_bot("public")
        launch_bot("staff")
        pg.execute("DROP TRIGGER hold_recovery_fixture ON inbox")
        pg.execute("UPDATE inbox SET next_attempt=NULL WHERE bot='public' AND seq=%s", recovery_row)
        with httpx.Client(timeout=10, trust_env=False) as client:
            headers = {"Authorization": "Bearer test-airflow", "Idempotency-Key": "recover-confirmed-poll"}
            endpoint = api_base + "/internal/jobs/recover-events"
            recovered = client.post(endpoint, headers=headers).raise_for_status().json()
            assert client.post(endpoint, headers=headers).raise_for_status().json() == recovered
        assert len(state.wait_for("public", 103, lambda msg: bool(msg["text"]))) == 1
        assert pg.execute("SELECT done,attempts FROM inbox WHERE bot='public' AND seq=%s", recovery_row).fetchone() == (True, 1)
        for chat, request in [(101, "Несвиж, нас 4"), (102, "Mir, 2 adults")]:
            topic = topics[chat]
            buttons = {button["text"]: button["callback_data"]
                       for row in summaries[chat]["reply_markup"]["inline_keyboard"] for button in row}
            state.push("staff", 700, callback=buttons["👤 Взять диалог"], topic=topic)
            state.wait_for("staff", 700, lambda msg, topic=topic: msg.get("message_thread_id") == topic
                           and msg["text"].startswith("Вы ведёте этот диалог."))
            state.push("staff", 700, callback=buttons["💬 Переписка"], topic=topic)
            history = state.wait_for("staff", 700, lambda msg, topic=topic, request=request: msg.get("message_thread_id") == topic
                                     and f" · {request} {state.day}" in msg["text"])[0]["text"]
            other_request = "Mir, 2 adults" if chat == 101 else "Несвиж, нас 4"
            assert other_request not in history
            chosen = "Хочу поехать" if chat == 101 else "I want to go"
            assert "pick:" not in history
            assert f"Турист · {chosen}" in history
        delayed, release = Event(), Event()
        telegram = state.telegram

        def delay_nesvizh_reply(role, method, args):
            if role == "public" and method == "sendMessage" and "Сколько лет ребёнку?" in args.get("text", ""):
                delayed.set()
                assert release.wait(15)
            return telegram(role, method, args)

        with monkeypatch.context() as by_topic:
            by_topic.setattr(state, "telegram", delay_nesvizh_reply)
            try:
                state.push("staff", 700, "Сколько лет ребёнку?", topic=topics[101])
                assert delayed.wait(10)
                state.push("public", 102, "We can leave from the centre.")
                update, = state.wait_for("staff", 700, lambda msg: msg["text"] == "We can leave from the centre.")
                assert update["message_thread_id"] == topics[102]
                assert all("Сколько лет ребёнку?" not in item.get("text", "")
                           for role, _, item in state.sent if role == "public")
            finally:
                release.set()
        state.push("staff", 700, "Meeting point?", topic=topics[102])
        for chat, answer in [(102,"Meeting point?"), (101,"Сколько лет ребёнку?")]:
            received = state.wait_for("public", chat, lambda msg, expected=answer: expected in msg["text"])
            assert len(received) == 1
            assert all(answer not in item["text"] for role, method, item in state.sent
                       if role == "public" and method == "sendMessage" and item["chat_id"] != chat)
        for chat, answer in [(101,"Семь лет"), (102,"At the station?")]:
            state.push("public", chat, answer)
            try:
                received = state.wait_for("staff", 700, lambda msg, answer=answer: msg["text"] == answer)
            except AssertionError:
                with pg.cursor() as cur:
                    cur.execute(sql.SQL("SET search_path TO {}").format(sql.Identifier(schema)))
                    print("INPUT", cur.execute("SELECT bot,seq,case_id,done,failed,attempts FROM inbox ORDER BY created_at").fetchall())
                    print("CASES", cur.execute("SELECT id,mode,owner FROM cases").fetchall())
                    print("OUTPUT", cur.execute("SELECT id,bot,target,case_id,status,method,send_started,failure_outcome FROM outbox ORDER BY id").fetchall())
                    print("TG", [(b,m,a.get("message_thread_id"),a.get("text","")[:100]) for b,m,a in state.sent])
                raise
            assert [msg["message_thread_id"] for msg in received] == [topics[chat]]
        assert all(state.offsets.get(role,0) > 0 for role in TOKENS)
        verify_mixed_receivers(pg, schema, api_base, state, topics)
