"""Exercise long polling and delivery from copied bot packages against loopback-only services."""
import json
import os
import shutil
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

SERVICES = Path(__file__).resolve().parents[1] / "services"
ROLES = {"public": "1001:local-fixture", "staff": "1002:local-fixture"}


def test_delivery_continues_during_long_poll(tmp_path):
    polling = {role: threading.Event() for role in ROLES}
    delivered = {role: threading.Event() for role in ROLES}
    poll_completed = {role: threading.Event() for role in ROLES}
    stop = threading.Event()
    reserved = set()
    lock = threading.Lock()
    receipts = {}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def respond(self, data, status=200):
            payload = json.dumps(data).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def do_GET(self):
            role = self.path.rsplit("/", 1)[-1]
            if role not in ROLES or self.headers.get("Authorization") != f"Bearer api-{role}":
                return self.respond({}, 401)
            self.respond({"mode": "long_polling", "telegram_url": endpoint, "poll_seconds": 5,
                          "retry_seconds": 0.05, "request_timeout_seconds": 8, "assignment_wait_seconds": 4,
                          "delivery_concurrency": 2, "idle_poll_seconds": 0.05})

        def do_POST(self):
            raw = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            if self.path.startswith("/internal/telegram/"):
                _, _, _, role, *rest = self.path.split("/")
                if role not in ROLES or self.headers.get("Authorization") != f"Bearer api-{role}":
                    return self.respond({}, 401)
                if rest == ["next?wait=true"]:
                    with lock:
                        if role in reserved or not polling[role].is_set():
                            return self.respond({})
                        reserved.add(role)
                    method = "sendMessage" if role == "public" else "createForumTopic"
                    args = {"text": "hello"} if role == "public" else {"name": "case"}
                    return self.respond({"id": 7, "lease": "test", "method": method,
                                         "args": {"chat_id": 41, **args}})
                if rest == ["7", "begin"]:
                    return self.respond({"send": True})
                if rest == ["7", "ack"]:
                    receipts[role] = json.loads(raw)
                    delivered[role].set()
                    return self.respond({"sent": True})
                return self.respond({}, 404)
            _, key, method = self.path.split("/")
            role = next((r for r, t in ROLES.items() if key == "bot" + t), None)
            if role is None:
                return self.respond({}, 401)
            if method == "getUpdates":
                polling[role].set()
                stop.wait(8)
                poll_completed[role].set()
                result = []
            elif role == "public" and method == "sendMessage":
                result = {"date": 1, "message_id": 9, "chat": {"id": 41, "type": "private"}}
            elif role == "staff" and method == "createForumTopic":
                result = {"name": "case", "message_thread_id": 42, "icon_color": 1}
            else:
                return self.respond({}, 404)
            self.respond({"ok": True, "result": result})

    pythons = {}
    for role in ROLES:
        interpreter = os.getenv("VIAPOL_BOT_TEST_PYTHON") or SERVICES / f"{role}_bot/.venv/bin/python"
        if not Path(interpreter).is_file():
            pytest.skip("Install both independent bot packages or set VIAPOL_BOT_TEST_PYTHON")
        pythons[role] = interpreter
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    endpoint = f"http://127.0.0.1:{server.server_port}"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    processes = []
    try:
        for role, token in ROLES.items():
            directory = tmp_path / role
            shutil.copytree(SERVICES / f"{role}_bot", directory,
                            ignore=shutil.ignore_patterns(".venv", "__pycache__", "*.local.toml"))
            env = {"PATH": os.defpath, "VIAPOL_API_URL": endpoint,
                   f"VIAPOL_{role.upper()}_SERVICE_TOKEN": f"api-{role}", f"VIAPOL_{role.upper()}_BOT_TOKEN": token}
            processes.append(subprocess.Popen([pythons[role], directory / "main.py"],
                                              cwd=tmp_path, env=env))
        assert all(event.wait(15) for event in delivered.values())
        assert not any(event.is_set() for event in poll_completed.values())
        assert receipts == {"public": {"lease": "test", "message_id": 9}, "staff": {"lease": "test", "thread": 42}}
    finally:
        stop.set()
        for process in processes:
            process.terminate()
        for process in processes:
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        server.shutdown()
        server.server_close()
        thread.join()
    assert all(process.returncode == 0 for process in processes)
