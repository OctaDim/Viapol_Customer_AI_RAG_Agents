import os
import runpy
import sys
import time
import urllib.request
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from http.client import RemoteDisconnected
from io import BytesIO
from pathlib import Path
from threading import Event
from types import ModuleType
from urllib.error import HTTPError
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from psycopg import sql
from psycopg.types.json import Jsonb

from services.api.viapol import availability, jobs, store
from services.api.viapol.app import app

JOB = "/internal/jobs/health-check"
HEADERS = {"Authorization": "Bearer test-airflow", "Idempotency-Key": "scheduled__test"}


@pytest.fixture
def database(monkeypatch):
    dsn = os.environ.get("VIAPOL_TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("An isolated PostgreSQL test database is required")
    monkeypatch.setenv("VIAPOL_DATABASE_URL", dsn)
    monkeypatch.setenv("VIAPOL_AIRFLOW_SERVICE_TOKEN", "test-airflow")
    monkeypatch.setenv("VIAPOL_PUBLIC_SERVICE_TOKEN", "test-public")
    monkeypatch.setenv("VIAPOL_STAFF_SERVICE_TOKEN", "test-staff")
    schema = sql.Identifier("job_receipt_test_" + uuid4().hex)
    with store.connect() as db:
        db.execute(sql.SQL("CREATE SCHEMA {}").format(schema))
    try:
        with monkeypatch.context() as local:
            local.setenv("PGOPTIONS", "-c search_path=" + schema.as_string())
            store.setup()
            yield
    finally:
        with store.connect() as db:
            db.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(schema))


def test_original_result_survives_lost_reply_and_api_restart(database, monkeypatch):
    class Workday(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 12, 7, 10, tzinfo=tz)

    monkeypatch.setattr(availability, "datetime", Workday)
    with store.connect() as db:
        cfg = store.config(db)
        cfg["staff"]["telegram_ids"] = [700]
        cfg["work_calendar"]["exceptions"]["2026-12-07"] = {"hours": ["09:00-17:00"]}
        db.execute("UPDATE settings SET value=%s", (Jsonb(cfg),))
        store.sync_staff(db, cfg)

    async def disconnect_after_completion(scope, receive, send):
        if scope["type"] != "http":
            await app(scope, receive, send)
            return

        async def drop_response(message):
            if message["type"] == "http.response.body":
                raise ConnectionError("response dropped after the job committed")

        await app(scope, receive, drop_response)

    with TestClient(disconnect_after_completion) as client, pytest.raises(ConnectionError, match="job committed"):
        client.post(JOB, headers=HEADERS)

    with TestClient(app) as restarted:
        repeated = restarted.post(JOB, headers=HEADERS, params={"scheduled": "false"})
        assert repeated.status_code == 200
        assert repeated.json() == {"result": 1}
        receipt = restarted.get(JOB, headers=HEADERS)
        assert receipt.status_code == 200
        assert receipt.json() == repeated.json()
        conflict = restarted.post(JOB, headers=HEADERS, params={"scheduled": "true"})
        assert conflict.status_code == 409

    with store.connect() as db:
        assert db.execute("SELECT count(*) AS count FROM outbox WHERE target=700").fetchone()["count"] == 1
        assert db.execute("SELECT count(*) AS count FROM job_ticks").fetchone()["count"] == 0


def test_concurrent_duplicates_replay_one_run_and_report_pending(database, monkeypatch):
    running, second_arrived, complete = Event(), Event(), Event()
    result = {"result": {"updated": 1, "warnings": []}}

    def run(db, name, scheduled, *, operation):
        db.execute("UPDATE settings SET revision=revision+1")
        running.set()
        assert complete.wait(5)
        return result["result"]

    async def record_arrival(scope, receive, send):
        if (b"x-test-duplicate", b"1") in scope.get("headers", []):
            second_arrived.set()
        await app(scope, receive, send)

    monkeypatch.setattr(jobs, "run", run)
    with TestClient(record_arrival) as client, ThreadPoolExecutor(max_workers=2) as calls:
        first = calls.submit(client.post, JOB, headers=HEADERS)
        try:
            assert running.wait(5)
            duplicate = calls.submit(client.post, JOB, headers=HEADERS | {"X-Test-Duplicate": "1"})
            assert second_arrived.wait(5)
            pending = client.get(JOB, headers=HEADERS)
        finally:
            complete.set()
        replies = [first.result(timeout=5), duplicate.result(timeout=5)]

    assert pending.status_code == 202
    assert pending.json() == {"status": "running"}
    assert [(reply.status_code, reply.json()) for reply in replies] == [(200, result), (200, result)]
    with store.connect() as db:
        assert db.execute("SELECT revision FROM settings").fetchone()["revision"] == 2


def test_missing_and_rolled_back_jobs_can_be_retried(database, monkeypatch):
    failing = True

    def run(db, name, scheduled, *, operation):
        db.execute("UPDATE settings SET revision=revision+1")
        if failing:
            raise RuntimeError("failure before commit")

    monkeypatch.setattr(jobs, "run", run)
    with TestClient(app, raise_server_exceptions=False) as client:
        assert client.get(JOB, headers=HEADERS).status_code == 404
        denied = client.get(JOB, headers=HEADERS | {"Authorization": "Bearer test-staff"})
        assert denied.status_code == 403
        assert client.post(JOB, headers=HEADERS).status_code == 500
        assert client.get(JOB, headers=HEADERS).status_code == 404
        failing = False
        assert client.post(JOB, headers=HEADERS).json() == {"result": None}
        assert client.get(JOB, headers=HEADERS).json() == {"result": None}
    with store.connect() as db:
        assert db.execute("SELECT revision FROM settings").fetchone()["revision"] == 2


def test_legacy_completed_marker_prevents_reexecution(database, monkeypatch):
    with store.connect() as db:
        db.execute("INSERT INTO inbox(bot,seq,event,done) VALUES ('job:health-check',%s,'{}',true)",
                   (HEADERS["Idempotency-Key"],))

    def rerun(*args, **kwargs):
        pytest.fail("a completed legacy job was invoked again")

    monkeypatch.setattr(jobs, "run", rerun)
    with TestClient(app) as client:
        assert client.post(JOB, headers=HEADERS).json() == {"result": "already completed"}
        assert client.get(JOB, headers=HEADERS).json() == {"result": "already completed"}
        canonical = HEADERS | {"Idempotency-Key": "airflow:health-check/" + HEADERS["Idempotency-Key"]}
        assert client.post(JOB, headers=canonical).json() == {"result": "already completed"}


def test_schedule_run_id_is_scoped_to_its_job(database, monkeypatch):
    monkeypatch.setattr(jobs, "run", lambda db, name, scheduled, operation: name)
    with TestClient(app) as client:
        for name in ("health-check", "retention"):
            route = f"/internal/jobs/{name}"
            key = HEADERS | {"Idempotency-Key": f"airflow:{name}/" + HEADERS["Idempotency-Key"]}
            assert client.post(route, headers=key, params={"scheduled": True}).json() == {"result": name}
            assert client.get(route, headers=key).json() == {"result": name}

        reused = HEADERS | {"Idempotency-Key": "one-operation"}
        assert client.post(JOB, headers=reused).status_code == 200
        for method in (client.post, client.get):
            assert method("/internal/jobs/retention", headers=reused).status_code == 409


@pytest.mark.parametrize(("dag_file", "dag_id", "job"), [
    ("viapol.py", "viapol_health_check", "health-check"),
    ("backups.py", "viapol_backup_application", "backup-application"),
])
@pytest.mark.parametrize(("outcomes", "methods"), [
    (("disconnected", "running", "done"), ["POST", "GET", "GET"]),
    (("disconnected", "missing", "done"), ["POST", "GET", "POST"]),
])
def test_airflow_task_recovers_lost_reply_with_same_run_id(monkeypatch, dag_file, dag_id, job, outcomes, methods):
    airflow, sdk, pendulum = (ModuleType(name) for name in ("airflow", "airflow.sdk", "pendulum"))
    registered_tasks = []

    def dag(**options):
        def decorate(build):
            def register():
                build()
                return registered_tasks[-1]
            return register
        return decorate

    sdk.dag = dag
    sdk.task = lambda fn: lambda: registered_tasks.append(fn)
    sdk.get_current_context = lambda: {"run_id": HEADERS["Idempotency-Key"]}
    pendulum.datetime = lambda *args, **kwargs: datetime(*args)
    for module in (airflow, sdk, pendulum):
        monkeypatch.setitem(sys.modules, module.__name__, module)

    remaining, sent = deque(outcomes), []

    def urlopen(request, *, timeout):
        sent.append(request)
        outcome = remaining.popleft()
        if outcome == "disconnected":
            raise RemoteDisconnected("connection closed without a response")
        if outcome == "missing":
            raise HTTPError(request.full_url, 404, "Job receipt not found", {}, None)
        status, body = ((202, b'{"status":"running"}') if outcome == "running"
                        else (200, b'{"result":7}'))
        response = BytesIO(body)
        response.status = status
        return response

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(time, "sleep", lambda seconds: None)
    monkeypatch.setenv("VIAPOL_API_URL", "http://mock-api")
    monkeypatch.setenv("VIAPOL_AIRFLOW_SERVICE_TOKEN", "test-airflow")
    monkeypatch.setenv("VIAPOL_BACKUP_API_TIMEOUT", "30")
    dag_dir = Path(__file__).resolve().parents[1] / "services" / "airflow" / "dags"
    monkeypatch.syspath_prepend(str(dag_dir))
    task = runpy.run_path(str(dag_dir / dag_file))[dag_id]

    assert task() == {"result": 7}
    assert not remaining
    assert [request.get_method() for request in sent] == methods
    for request in sent:
        expected = f"http://mock-api/internal/jobs/{job}"
        if request.get_method() == "POST":
            expected += "?scheduled=true"
        assert request.full_url == expected
        assert request.get_header("Idempotency-key") == f"airflow:{job}/" + HEADERS["Idempotency-Key"]
        assert request.get_header("Authorization") == HEADERS["Authorization"]
