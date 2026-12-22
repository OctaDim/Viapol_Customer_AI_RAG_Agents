"""Verify the working calendar and catch-up through the authenticated Airflow API."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4
from zoneinfo import ZoneInfo

from mcp.server.fastmcp import FastMCP
from mcp.types import CallToolResult
from psycopg.types.json import Jsonb
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route

from services.airflow.dags.viapol_job_api import run_job
from services.api.viapol import (
    availability,
    delivery,
    domain_mcp,
    ingress,
    jobs,
    routing,
    store,
)
from services.api.viapol.app import app
from services.api.viapol.calendar import deadline
from tests.test_mcp_domain import serve
from tests.test_telegram_isolation import client as client  # noqa: PLC0414
from tests.test_telegram_isolation import update
from tests.test_web_journey import new_session


def test_deadline_uses_special_opening_and_preserves_independent_limits():
    cfg = store.local_defaults(include_local=False)
    calendar = cfg["work_calendar"]
    cfg["handoff"].update(quoted_wait_minutes=45, after_hours_extra_wait_minutes=75)
    calendar["exceptions"] = {
        "2027-01-08": {"hours": []},
        "2027-01-09": {"hours": ["11:00-14:00"]},
    }
    minsk = ZoneInfo(calendar["timezone"])
    closing = datetime(2027, 1, 7, 17, 50, tzinfo=minsk)
    special = datetime(2027, 1, 9, 11, tzinfo=minsk)
    result = deadline(cfg, closing.astimezone(UTC))
    assert (result.basis, result.basis_at, result.due_at, result.remaining_minutes) == (
        "opening", special, special + timedelta(minutes=75), 10,
    )
    same_day = deadline(cfg, special)
    assert same_day.due_at == special + timedelta(minutes=45)
    calendar["weekly"] = {day: [] for day in calendar["weekly"]}
    assert deadline(cfg, special + timedelta(hours=4)).basis == "unscheduled"


def test_handoff_records_calendar_revision_and_fixed_response_deadline(client, monkeypatch):
    clock = datetime(2027, 1, 7, 17, 50, tzinfo=ZoneInfo("Europe/Minsk"))

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock.astimezone(tz)

    monkeypatch.setattr(routing, "datetime", Clock)
    with store.connect() as db:
        cfg = store.config(db)
        cfg["staff"]["telegram_ids"] = [700]
        cfg["work_calendar"]["exceptions"] = {"2027-01-08": {"hours": ["11:00-14:00"]}}
        db.execute("UPDATE settings SET value=%s", (Jsonb(cfg),))
        first = store.channel_case(db, "telegram", "110", "ru")
        before = routing.handoff(db, first, {}, "Связаться")
        cfg["work_calendar"]["exceptions"]["2027-01-08"]["hours"] = ["12:00-14:00"]
        cfg["handoff"]["after_hours_extra_wait_minutes"] = 75
        current = db.execute("""
            UPDATE settings SET value=%s,revision=revision+1 RETURNING revision
        """, (Jsonb(cfg),)).fetchone()["revision"]
        second = store.channel_case(db, "telegram", "111", "en")
        after = routing.handoff(db, second, {}, "Callback")
        rows = db.execute("""
            SELECT due_at,basis_at,wait_minutes,revision FROM transfers ORDER BY case_id
        """).fetchall()
        assert rows == [{"due_at": datetime.fromisoformat("2027-01-08T12:00:00+03:00"),
                         "basis_at": datetime.fromisoformat("2027-01-08T11:00:00+03:00"),
                         "wait_minutes": 60, "revision": current - 1},
                        {"due_at": datetime.fromisoformat("2027-01-08T13:15:00+03:00"),
                         "basis_at": datetime.fromisoformat("2027-01-08T12:00:00+03:00"),
                         "wait_minutes": 75, "revision": current}]
        assert before != after
        first_notice = db.execute("SELECT body FROM messages WHERE case_id=%s", (first["id"],)).fetchone()["body"]
        assert "До закрытия 10 мин" in first_notice and "08.01.2027 11:00" in first_notice


def test_morning_grace_excludes_closed_expired_and_admin_owned_cases(client):
    with store.connect() as db:
        cfg = store.config(db)
        local = ZoneInfo(cfg["work_calendar"]["timezone"])
        opens = datetime.now(local).replace(hour=11, minute=0, second=0, microsecond=0)
        cfg["work_calendar"]["exceptions"] = {opens.date().isoformat(): {"hours": ["11:00-16:00"]}}
        cfg["work_calendar"]["previous_owner_check_grace_minutes"] = 20
        cfg["staff"]["telegram_ids"] = [700, 701, 800]
        cfg["team"]["administrator_telegram_ids"] = [800]
        db.execute("UPDATE settings SET value=%s", (Jsonb(cfg),))
        store.sync_staff(db, cfg)
        db.execute("UPDATE staff SET checked=%s,available=true WHERE chat=701", (opens.date(),))
        cases = []
        for chat, owner, outcome, age in ((101, 700, None, 1), (102, 700, "phone", 1),
                                          (103, 700, "booked", 1), (104, 700, None, 190),
                                          (105, 800, None, 1)):
            case = store.channel_case(db, "telegram", str(chat), "ru")
            cases.append(case["id"])
            db.execute("""
                UPDATE cases SET mode='human',owner=%s,last_tourist=now()-%s*interval '1 day' WHERE id=%s
            """, (owner, age, case["id"]))
            db.execute("UPDATE cases SET assigned_at=%s WHERE id=%s", (opens - timedelta(days=1), case["id"]))
            db.execute("""
                INSERT INTO transfers(id,case_id,requested,due_at,revision,outcome,answered,basis_at,deadline_basis,wait_minutes)
                VALUES (%s,%s,'Уточнить посадку',%s,1,%s,%s,%s,'handoff',60)
            """, (uuid4(), case["id"], opens, outcome, opens if outcome else None, opens - timedelta(hours=1)))
        assert availability.health_check(db, cfg, now=opens - timedelta(minutes=6)) == 0
        assert availability.health_check(db, cfg, now=opens - timedelta(minutes=5)) == 3
        availability.health_check(db, cfg, now=opens + timedelta(minutes=19))
        before = db.execute("SELECT owner FROM cases ORDER BY id").fetchall()
        assert [row["owner"] for row in before] == [700, 700, 700, 700, 800]
        availability.health_check(db, cfg, now=opens + timedelta(minutes=20))
        availability.health_check(db, cfg, now=opens + timedelta(minutes=21))
        after = db.execute("SELECT owner FROM cases ORDER BY id").fetchall()
        assert [row["owner"] for row in after] == [None, 700, 700, 700, 800]
        deadlines = db.execute("SELECT due_at,basis_at,revision FROM transfers WHERE case_id=%s", (cases[0],)).fetchall()
        assert deadlines == [{"due_at": opens, "basis_at": opens - timedelta(hours=1), "revision": 1}] * 2


def test_recover_scheduled_runs_once_after_airflow_gap_and_keep_saved_observations(client, monkeypatch):
    local = ZoneInfo("Europe/Minsk")
    now = datetime.now(local).replace(hour=5, minute=0, second=0, microsecond=0)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz)

    monkeypatch.setattr(jobs, "datetime", Clock)
    monkeypatch.setenv("VIAPOL_AIRFLOW_SERVICE_TOKEN", "test-airflow")
    monkeypatch.setenv("VIAPOL_MCP_REQUIRED", "1")
    monkeypatch.setenv("VIAPOL_MCP_DOMAIN_TOKEN", "test-domain")
    monkeypatch.setenv("VIAPOL_MCP_SOURCE_TOKEN", "test-source")
    schedule_url = "https://viapol.by/fixture.htm"
    program_url = "https://viapol.by/tour.htm"
    source = FastMCP("maintenance fixture", stateless_http=True, json_response=True)
    calls = []
    fail_source = False
    checked = now.isoformat()

    @source.tool()
    def read_schedule(url: str, timeout_seconds: float) -> CallToolResult:
        calls.append(("schedule", url))
        if fail_source:
            return CallToolResult(content=[], isError=True)
        return CallToolResult(content=[], structuredContent={
            "source": url, "checked_at": checked, "complete": True,
            "rows": [{"url": program_url, "date": (now + timedelta(days=20)).date().isoformat(),
                      "key": "4", "title": "Несвиж", "start_time": "09:00", "duration_days": 1,
                      "seats": "4", "price": "180 BYN", "price_basis": "person", "route": "Несвиж", "photo": ""}],
        })

    @source.tool()
    def read_program(url: str, timeout_seconds: float) -> CallToolResult:
        calls.append(("program", url))
        if fail_source:
            return CallToolResult(content=[], isError=True)
        return CallToolResult(content=[], structuredContent={
            "source": url, "checked_at": checked,
            "data": {"title": "Несвиж", "included": ["Посещение замка"], "description": []},
        })

    expired, _ = new_session(client, "widget")
    survivor, _ = new_session(client, "widget")
    with store.connect() as db:
        cfg = store.config(db)
        cfg["source"] = {"tours": schedule_url}
        db.execute("UPDATE settings SET value=%s", (Jsonb(cfg),))
        for name in ("catalog", "programs", "retention", "inactivity"):
            previous = now - (timedelta(days=1) if name in {"programs", "retention"} else timedelta(hours=3))
            db.execute("INSERT INTO job_ticks VALUES (%s,%s)", (name, previous))
        eligible = store.channel_case(db, "telegram", "111", "ru")["id"]
        answered = store.channel_case(db, "telegram", "112", "ru")["id"]
        db.execute("""
            UPDATE cases SET state='{"phone":"+375 00 000 00 00","pending_clarification":{"question":"Какие даты удобны?"}}',last_tourist=now()-interval '2 hours',
                inactivity_due_at=now()-interval '10 minutes' WHERE id=ANY(%s)
        """, ([eligible, answered],))
        for case in (eligible, answered):
            message = store.message(db, case, "ai", "Какие даты удобны?", primary_answer=True)
            db.execute("UPDATE messages SET created_at=now()-interval '70 minutes' WHERE id=%s", (message,))
        db.execute("UPDATE cases SET last_tourist=now()-interval '45 minutes' WHERE id=%s", (answered,))
        db.execute("UPDATE cases SET last_tourist=now()-interval '181 days' WHERE id=%s", (expired,))

    def run(name, key):
        response = client.post(f"/internal/jobs/{name}", params={"scheduled": True}, headers={
            "Authorization": "Bearer test-airflow", "Idempotency-Key": f"airflow:{name}/{key}",
        })
        return response.raise_for_status().json()["result"]

    with serve(domain_mcp.build_app()[0]) as domain, serve(source.streamable_http_app()) as network:
        monkeypatch.setenv("VIAPOL_MCP_DOMAIN_URL", domain + "/mcp")
        monkeypatch.setenv("VIAPOL_MCP_SOURCE_URL", network + "/mcp")
        assert run("programs", "before-catalog") == "not due"
        fresh = run("catalog", "recovered")
        assert fresh == {"status": "verified", "expected_sources": 1, "fresh_sources": 1,
                         "departures": 1, "saved_departures": 0}
        assert run("catalog", "recovered") == fresh
        assert run("catalog", "duplicate-tick") == "not due"
        assert run("programs", "recovered") == {"fresh": 1, "cached": 0, "unavailable": 0}
        assert run("programs", "duplicate-tick") == "not due"
        assert run("inactivity", "recovered") == run("inactivity", "recovered") == 1
        assert run("retention", "recovered") == 1
        assert run("retention", "duplicate-tick") == "not due"
        with store.connect() as db:
            assert db.execute("SELECT case_id FROM transfers").fetchall() == [{"case_id": eligible}]
            assert db.execute("SELECT id FROM cases WHERE id=ANY(%s)", ([survivor, expired],)).fetchall() == [{"id": survivor}]

        fail_source = True
        # The next day's daily slot also runs once with previous observations.
        now += timedelta(days=1)
        assert run("catalog", "next-day") == fresh | {"status": "limited", "fresh_sources": 0, "saved_departures": 1}
        assert run("programs", "next-day") == {"fresh": 0, "cached": 1, "unavailable": 0}
        assert calls == [("schedule", schedule_url), ("program", program_url)] * 2
        with store.connect() as db:
            assert db.execute("SELECT checked FROM snapshots").fetchone()["checked"] == datetime.fromisoformat(checked)
            assert db.execute("SELECT checked FROM program_snapshots").fetchone()["checked"] == datetime.fromisoformat(checked)


def test_airflow_receipts_keep_separate_catalog_times_at_minsk_schedule_boundaries(client, monkeypatch):
    zone = ZoneInfo("Europe/Minsk")
    midnight = datetime.now(zone).replace(hour=0, minute=0, second=0, microsecond=0)
    first = midnight - timedelta(hours=11)
    now = first
    day = (midnight + timedelta(days=20)).date().isoformat()
    tours = ["https://viapol.by/first.htm", "https://viapol.by/second.htm"]
    schedules = {name: f"https://viapol.by/{name}.htm" for name in ("excursions", "tours")}
    unavailable = set()
    price, route = "180 BYN", "Исходный маршрут"
    calls = []

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz)

    endpoint = FastMCP("schedule acceptance", stateless_http=True, json_response=True)

    @endpoint.tool()
    def read_schedule(url: str, timeout_seconds: float) -> CallToolResult:
        index = list(schedules.values()).index(url)
        calls.append(("schedule", url, now))
        if url in unavailable:
            return CallToolResult(content=[], isError=True)
        return CallToolResult(content=[], structuredContent={
            "source": url, "checked_at": now.isoformat(), "complete": True,
            "rows": [{"url": tours[index], "date": day, "key": str(index), "title": f"Выезд {index}",
                      "start_time": "09:00", "duration_days": 1, "seats": "5", "price": price,
                      "price_basis": "person", "route": route, "photo": ""}],
        })

    @endpoint.tool()
    def read_program(url: str, timeout_seconds: float) -> CallToolResult:
        calls.append(("program", url, now))
        if url in unavailable:
            return CallToolResult(content=[], isError=True)
        return CallToolResult(content=[], structuredContent={
            "source": url, "checked_at": now.isoformat(),
            "data": {"title": "Выезд", "included": [route], "description": []},
        })

    monkeypatch.setattr(jobs, "datetime", Clock)
    for role in ("AIRFLOW_SERVICE", "MCP_DOMAIN", "MCP_SOURCE"):
        monkeypatch.setenv(f"VIAPOL_{role}_TOKEN", "schedule-fixture-" + role)
    monkeypatch.setenv("VIAPOL_MCP_REQUIRED", "1")
    with store.connect() as db:
        cfg = store.config(db)
        cfg["source"] = schedules
        assert cfg["catalog"]["programs_refresh_local_time"] == "03:00"
        assert cfg["catalog"]["departures_refresh_minutes"] == 60
        db.execute("UPDATE settings SET value=%s", (Jsonb(cfg),))

    def tick(job, ident):
        return run_job(job, f"scheduled__{ident}", timeout=20)["result"]

    with serve(app) as api, serve(domain_mcp.build_app()[0]) as domain, serve(endpoint.streamable_http_app()) as source:
        monkeypatch.setenv("VIAPOL_API_URL", api)
        monkeypatch.setenv("VIAPOL_MCP_DOMAIN_URL", domain + "/mcp")
        monkeypatch.setenv("VIAPOL_MCP_SOURCE_URL", source + "/mcp")
        assert tick("catalog", "first")["fresh_sources"] == 2
        assert tick("programs", "initial") == {"fresh": 2, "cached": 0, "unavailable": 0}
        unavailable.add(schedules["tours"])
        price = "195 BYN"
        now = first + timedelta(hours=1) - timedelta(seconds=1)
        assert tick("catalog", "13_59_59") == "not due"
        now += timedelta(seconds=1)
        partial = tick("catalog", "14_00")
        assert (partial["fresh_sources"], partial["saved_departures"], partial["status"]) == (1, 1, "limited")
        assert tick("catalog", "14_00") == partial
        with store.connect() as db:
            snapshot = {r["source"]: (r["checked"], r["rows"][0]["price"])
                        for r in db.execute("SELECT source,checked,rows FROM snapshots")}
            assert snapshot == {schedules["excursions"]: (now, "195 BYN"), schedules["tours"]: (first, "180 BYN")}
        unavailable.add(tours[1])
        now = midnight + timedelta(hours=3) - timedelta(seconds=1)
        before = len(calls)
        assert tick("programs", "02_59_59") == "not due" and len(calls) == before
        route = "Опубликованный новый маршрут"
        now += timedelta(seconds=1)
        assert tick("programs", "03_00_waiting") == "not due"
        assert tick("catalog", "03_00")["saved_departures"] == 1
        result = tick("programs", "03_00")
        assert result == {"fresh": 1, "cached": 1, "unavailable": 0}
        assert tick("programs", "03_00") == result and tick("programs", "03_01") == "not due"
        with store.connect() as db:
            programs = {r["url"]: (r["checked"], r["data"]["included"])
                        for r in db.execute("SELECT url,checked,data FROM program_snapshots")}
            assert programs == {tours[0]: (now, [route]), tours[1]: (first, ["Исходный маршрут"])}
        assert [seen for kind, _, seen in calls if kind == "program"] == [first, first, now, now]


def test_delivery_attention_waits_for_failure_and_does_not_warn_about_late_replies(client):
    with store.connect() as db:
        cfg = store.config(db)
        cfg["team"]["administrator_telegram_ids"] = [800]
        db.execute("UPDATE settings SET value=%s", (Jsonb(cfg),))
        store.sync_staff(db, cfg)
        case = store.channel_case(db, "telegram", "111", "ru")
        transfer = routing.handoff(db, case, {}, "Подбор")
        db.execute("UPDATE transfers SET due_at=now()-interval '1 hour' WHERE id=%s", (transfer,))
        assert jobs.alert_cases(db, cfg) == 0
        db.execute("UPDATE outbox SET first_failure=now()-interval '55 minutes' WHERE transfer=%s", (transfer,))
        assert jobs.alert_cases(db, cfg) == 1
        assert jobs.alert_cases(db, cfg) == 0
        notices = db.execute("""
            SELECT args FROM outbox WHERE args->>'text' LIKE 'Требует внимания · доставка%'
        """).fetchall()
        assert len(notices) == 1


def test_scheduled_control_probe_uses_mcp_and_resets_on_missing_document(client, monkeypatch):
    from services.mcp_sources.server import build_app

    monkeypatch.setenv("VIAPOL_AIRFLOW_SERVICE_TOKEN", "test-airflow")
    monkeypatch.setenv("VIAPOL_MCP_REQUIRED", "1")
    monkeypatch.setenv("VIAPOL_MCP_DOMAIN_TOKEN", "test-domain")
    monkeypatch.setenv("VIAPOL_MCP_SOURCE_TOKEN", "test-source")
    document = "control"
    requests = []

    async def search(request):
        requests.append(await request.json())
        return JSONResponse({"results": [{"document_id": document}]})

    def run(key):
        return client.post("/internal/jobs/knowledge-recovery", headers={
            "Authorization": "Bearer test-airflow", "Idempotency-Key": key,
        }).raise_for_status().json()["result"]

    with serve(Starlette(routes=[Route("/search", search, methods=["POST"])])) as source:
        with store.connect() as db:
            cfg = store.config(db)
            cfg["knowledge_base"].update(enabled=True, api_url=source + "/search", recovery_probe_query="Control query",
                                         recovery_probe_document_id="control", recovery_success_count=2)
            cfg["knowledge_base"]["contract"].update(results="results", document_id="document_id")
            db.execute("UPDATE settings SET value=%s", (Jsonb(cfg),))
            db.execute("INSERT INTO kb_incidents DEFAULT VALUES")
        with serve(domain_mcp.build_app()[0]) as domain, serve(build_app()[0]) as reader:
            monkeypatch.setenv("VIAPOL_MCP_DOMAIN_URL", domain + "/mcp")
            monkeypatch.setenv("VIAPOL_MCP_SOURCE_URL", reader + "/mcp")
            assert run("probe-first") == run("probe-first") == "checking"
            document = "different"
            assert run("probe-missing") == "checking"
            document = "control"
            assert run("probe-third") == "checking"
            assert run("probe-fourth") == "recovered"
        assert requests == [{"question": "Control query"}] * 4


def test_cleanup_deletes_staff_input_and_draft_preview_with_the_conversation(client):
    from services.api.viapol import staff_navigation

    with store.connect() as db:
        cfg = store.config(db)
        cfg["staff"]["telegram_ids"] = [700]
        db.execute("UPDATE settings SET value=%s", (Jsonb(cfg),))
        store.sync_staff(db, cfg)
        case = store.channel_case(db, "telegram", "101", "ru")["id"]
        db.execute("UPDATE cases SET mode='human',owner=700 WHERE id=%s", (case,))
        db.execute("INSERT INTO topics(staff_id,case_id,thread) VALUES(700,%s,21)", (case,))
        incoming = update(501, 700, "Служебный текст в очереди")
        incoming["message"]["message_thread_id"] = 21
        assert ingress.accept(db, "staff", incoming)
        assert db.execute("SELECT case_id FROM inbox WHERE seq='501'").fetchone()["case_id"] == case
        staff_navigation.save_draft(db, 700, "Редактируемый текст ответа", cfg)
        draft = db.execute("SELECT id FROM staff_drafts").fetchone()["id"]
        staff_navigation.draft_action(db, 700, "/draft", f"{draft} {case}", cfg)
        assert db.execute("""
            SELECT case_id FROM outbox WHERE args->>'text' LIKE '%%Редактируемый текст ответа'
        """).fetchone()["case_id"] == case
        db.execute("UPDATE cases SET last_tourist=now()-interval '180 days' WHERE id=%s", (case,))
        assert delivery.expire_cases(db, cfg) == 1
        assert not db.execute("SELECT 1 FROM inbox WHERE seq='501'").fetchone()
        assert not db.execute("SELECT 1 FROM staff_drafts").fetchone()
        assert not db.execute("SELECT 1 FROM outbox WHERE args::text LIKE '%%Редактируемый текст ответа%%'").fetchone()
