import socket
from contextlib import contextmanager
from datetime import UTC, datetime
from threading import Thread
from time import monotonic, sleep

import uvicorn
from mcp.server.fastmcp import FastMCP
from mcp.types import CallToolResult
from psycopg.types.json import Jsonb
from starlette.applications import Starlette
from starlette.responses import HTMLResponse
from starlette.routing import Route

from services.api.viapol import catalog, store
from tests.test_telegram_isolation import client as client  # noqa: PLC0414


def test_handoff_mcp_recovers_saved_input_and_replays_only_the_receipt(client, monkeypatch):
    import asyncio
    from uuid import uuid4

    import pytest

    from services.api.viapol import domain_mcp
    from tests.test_web_journey import new_session

    monkeypatch.setenv("VIAPOL_MCP_REQUIRED", "1")
    monkeypatch.setenv("VIAPOL_MCP_DOMAIN_TOKEN", "fixture-domain")
    monkeypatch.setenv("VIAPOL_AIRFLOW_SERVICE_TOKEN", "fixture-recovery")
    case, auth = new_session(client, "pwa")
    with store.connect() as db:
        cfg = store.config(db)
        cfg["team"]["administrator_telegram_ids"] = [800]
        db.execute("UPDATE settings SET value=%s", (Jsonb(cfg),))
        store.sync_staff(db, cfg)
    operation = str(uuid4())
    offline = Starlette(routes=[Route("/mcp", lambda request: HTMLResponse("Unavailable", status_code=503),
                                      methods=["POST", "GET", "DELETE"])])
    with serve(offline) as endpoint:
        monkeypatch.setenv("VIAPOL_MCP_DOMAIN_URL", endpoint + "/mcp")
        response = client.post("/v1/messages", headers=auth, json={"case":case, "text":"/staff", "lang":"ru",
                                                                    "operation":operation})
        assert response.json() == {"accepted": True, "case": case}
    with store.connect() as db:
        assert not db.execute("SELECT 1 FROM transfers").fetchone()
        assert not db.execute("SELECT 1 FROM messages WHERE author='ai'").fetchone()
        event = db.execute("SELECT seq,event,done FROM inbox WHERE bot='web' AND case_id=%s", (case,)).fetchone()
        assert "staff_handoff" in event["event"] and not event["done"]
        db.execute("UPDATE inbox SET next_attempt=NULL")

    with serve(domain_mcp.build_app()[0]) as endpoint:
        monkeypatch.setenv("VIAPOL_MCP_DOMAIN_URL", endpoint + "/mcp")
        call_tool = domain_mcp.call_tool

        async def lose_reply(name, *args):
            result = await call_tool(name, *args)
            if name == "handoff_case":
                raise domain_mcp.ToolResultUnavailable("simulated transport failure after commit")
            return result

        headers = {"Authorization":"Bearer fixture-recovery", "Idempotency-Key":"restore-handoff"}
        with monkeypatch.context() as patch:
            patch.setattr(domain_mcp, "call_tool", lose_reply)
            assert client.post("/internal/jobs/recover-events", headers=headers).is_success
        with store.connect() as db:
            # The recovery job also stores its own receipt in the inbox.
            row = db.execute("SELECT event,done FROM inbox WHERE bot='web' AND seq=%s", (event["seq"],)).fetchone()
            assert row["done"]
            history = row["event"]["diagnostics"]
            assert len(history["attempts"]) == 2
            assert [s["result"] for a in history["attempts"] for s in a["steps"]
                    if s["stage"] == "handoff_case"] == ["provider_unavailable", "success"]
            assert history["publication"]["message"] > 0
            arguments = {"case":case, "bot":"web", "sequence":event["seq"],
                         "ticket":row["event"]["staff_handoff_receipt"]["ticket"]}

        def invoke(args):
            return asyncio.run(domain_mcp.call_tool("handoff_case", args, {"handoff_case"}, 3))

        first = invoke(arguments)
        assert first.recorded and not first.delivery_confirmed
        assert invoke(arguments) == first

        base = "/internal/telegram/staff"
        for method, telegram_result in (("createForumTopic", {"thread": 21}), ("sendMessage", {"message_id": 75})):
            outgoing = client.post(base + "/next").json()
            assert outgoing["args"]["chat_id"] == 800 and outgoing["method"] == method
            lease = {"lease": outgoing["lease"]}
            assert client.post(f"{base}/{outgoing['id']}/begin", json=lease).json() == {"send": True}
            assert client.post(f"{base}/{outgoing['id']}/ack", json=lease | telegram_result).json() == {"sent": True}
        delivered = invoke(arguments)
        assert delivered.transfer == first.transfer and delivered.delivery_confirmed
        with pytest.raises(domain_mcp.ToolResultUnavailable):
            invoke(arguments | {"case": case + 1})
        with pytest.raises(domain_mcp.ToolResultUnavailable):
            invoke(arguments | {"ticket": event["event"]["staff_handoff"]["ticket"]})
    with store.connect() as db:
        assert db.execute("SELECT count(*) AS n FROM transfers").fetchone()["n"] == 1


@contextmanager
def serve(app):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        address = f"http://127.0.0.1:{listener.getsockname()[1]}"
        server = uvicorn.Server(uvicorn.Config(app, log_level="error", lifespan="on"))
        thread = Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        try:
            deadline = monotonic() + 10
            while not server.started and thread.is_alive() and monotonic() < deadline:
                sleep(0.02)
            assert server.started
            yield address
        finally:
            server.should_exit = True
            thread.join(10)


def test_configured_catalog_refresh_calls_mcp_and_preserves_snapshot(client, monkeypatch):
    source = FastMCP("schedule fixture", stateless_http=True, json_response=True)
    calls = []
    invalid_schema = False
    checked = datetime(2027, 1, 8, 9, tzinfo=UTC).isoformat()

    @source.tool()
    def read_schedule(url: str, timeout_seconds: float) -> CallToolResult:
        calls.append(url)
        return CallToolResult(content=[], structuredContent={
            "source": url, "checked_at": checked, "complete": True, "rows": [{
            "key": "8", "title": "Несвиж", "url": "https://viapol.by/nesvizh.htm",
            "date": "2027-01-09", "seats": 2 if invalid_schema else "2", "price": "100 BYN", "price_basis": "person",
            "route": "", "photo": "", "start_time": "08:00", "duration_days": None,
        }]})

    def site_failure(request):
        return HTMLResponse("Unavailable", status_code=503)

    with serve(Starlette(routes=[Route("/schedule", site_failure)])) as origin:
        url = origin + "/schedule"
        with serve(source.streamable_http_app()) as endpoint:
            monkeypatch.setenv("VIAPOL_MCP_SOURCE_URL", endpoint + "/mcp")
            monkeypatch.setenv("VIAPOL_MCP_SOURCE_TOKEN", "fixture-source")
            with store.connect() as db:
                cfg = store.config(db)
                cfg["source"] = {"tours": url}
                fresh, = catalog.refresh(db, cfg)
            assert calls == [url]
            assert fresh["checked"] == checked and fresh["cached"] is False
            invalid_schema = True
            with store.connect() as db:
                invalid, = catalog.refresh(db, cfg)
            assert invalid == fresh | {"cached": True}
        with store.connect() as db:
            saved, = catalog.refresh(db, cfg)
        assert saved == fresh | {"cached": True}


def test_both_levels_keep_original_snapshot_after_site_and_transport_failures(client, monkeypatch):
    import asyncio

    import httpx
    import pytest

    from services.api.viapol import cli, domain_mcp
    from services.mcp_sources.server import build_app
    from tests.test_mcp_sources import departures
    from tests.test_telegram_isolation import update

    saturday = "2032-01-03"
    friday = "2032-01-02"
    checked_urls = []
    state = {"code": 200, "complete": True}

    def schedule(request):
        checked_urls.append(str(request.url))
        body = "<html>" + departures(saturday, 2)
        if state["complete"]:
            body += departures(friday, 4) + "</html>"
        return HTMLResponse(body, status_code=state["code"])

    monkeypatch.setenv("VIAPOL_MCP_SOURCE_TOKEN", "fixture-source")
    monkeypatch.setenv("VIAPOL_MCP_DOMAIN_TOKEN", "fixture-domain")

    async def collect(start=None, end=None):
        arguments = {key: value for key, value in {"start": start, "end": end}.items() if value}
        return await domain_mcp.call_tool("read_catalog", arguments, {"read_catalog"}, 4)

    async def recheck(day, address="https://viapol.by/tour.htm"):
        return await domain_mcp.call_tool("recheck_departure", {"url": address, "date": day},
                                         {"recheck_departure"}, 4)

    async def validate_proposals():
        permitted = await domain_mcp.list_tools({"read_catalog"}, 4)
        assert [tool.name for tool in permitted] == ["read_catalog"]
        with pytest.raises(ValueError, match="not allowed"):
            await domain_mcp.call_tool("read_program", {"url": "https://viapol.by/tour.htm"}, {"read_catalog"}, 4)
        with pytest.raises(ValueError):
            await domain_mcp.call_tool("read_catalog", {"start": 123}, {"read_catalog"}, 4)
        with pytest.raises(ValueError):
            await recheck(saturday, origin + "/program")

    with serve(Starlette(routes=[Route("/schedule", schedule)])) as origin:
        url = origin + "/schedule"
        monkeypatch.setenv("VIAPOL_MCP_CATALOG_LOOPBACK_ORIGIN", origin)
        with store.connect() as db:
            db.execute("UPDATE settings SET value=jsonb_set(value,'{source}',jsonb_build_object('tours', %s::text))",
                       (url,))
        with serve(domain_mcp.build_app()[0]) as domain:
            monkeypatch.setenv("VIAPOL_MCP_DOMAIN_URL", domain + "/mcp")
            assert httpx.get(domain + "/mcp", headers={"Authorization": "Bearer fixture-source"}).status_code == 401
            with serve(build_app()[0]) as source:
                monkeypatch.setenv("VIAPOL_MCP_SOURCE_URL", source + "/mcp")
                asyncio.run(validate_proposals())
                assert not checked_urls
                initial = asyncio.run(collect(saturday, saturday))
                assert initial.complete_sources == [url]
                observed, = initial.rows
                assert (observed.date, observed.seats, observed.cached) == (saturday, "2", False)
                selected = asyncio.run(recheck(saturday))
                assert selected.match.date == saturday and not selected.ambiguous
                assert selected.match.price == "180 BYN"
                missing = asyncio.run(recheck(saturday, "https://viapol.by/other.htm"))
                assert missing.match is None and not missing.ambiguous and missing.complete_sources == [url]

                with store.connect() as db:
                    case = store.channel_case(db, "telegram", "101", "ru")["id"]
                    db.execute("UPDATE cases SET state=%s WHERE id=%s",
                               (Jsonb({"people": 2, "options": [observed.model_dump()]}), case))
                event = update(501, 101, "")
                message = event.pop("message")
                event["callback_query"] = {"message": message, "from": message["from"],
                                           "data": "pick:" + observed.key, "id": "501"}
                with monkeypatch.context() as patch:
                    patch.setenv("VIAPOL_MCP_REQUIRED", "1")
                    assert client.post("/internal/telegram/public/updates", json=event).is_success
                with store.connect() as db:
                    accepted = db.execute("SELECT state->'chosen' AS chosen,mode FROM cases WHERE id=%s",
                                          (case,)).fetchone()
                    assert accepted["mode"] == "waiting" and accepted["chosen"]["date"] == saturday
                    assert (accepted["chosen"]["seats"], accepted["chosen"]["price"]) == ("2", "180 BYN")
                    assert db.execute("SELECT event ? 'staff_handoff_receipt' AS recorded FROM inbox WHERE seq='501'"
                                      ).fetchone()["recorded"]
                    assert not db.execute("SELECT 1 FROM bookings").fetchone()

                state.update(complete=False)
                partial = asyncio.run(collect())
                assert partial.complete_sources == []
                current, cached = partial.rows
                assert current.date == saturday and not current.cached
                assert cached.date == friday and cached.cached

                state.update(code=503)
                offline_recheck = asyncio.run(recheck(saturday))
                saved = offline_recheck.match
                assert saved == current.model_copy(update={"cached": True})
                assert not offline_recheck.complete_sources

            offline_source = asyncio.run(collect(saturday, saturday))
            assert offline_source.rows == [saved]
            assert not offline_source.complete_sources

            state.update(code=200, complete=True)
            with serve(build_app()[0]) as moved_source:
                monkeypatch.setenv("VIAPOL_MCP_SOURCE_URL", moved_source + "/mcp")
                cli.check_mcp("domain")
                cli.check_mcp("source")
                cli.refresh_catalog()
                cli.refresh_catalog()
    assert checked_urls == [url] * 7


def test_live_official_catalog_through_both_levels(client, monkeypatch):
    import asyncio
    import os
    from datetime import timedelta
    from zoneinfo import ZoneInfo

    import pytest
    from viapol_mcp.site import program_url

    from services.airflow.dags.viapol_job_api import run_job
    from services.api.viapol import domain_mcp, jobs
    from services.api.viapol.app import app
    from services.mcp_sources.server import build_app

    if os.getenv("VIAPOL_MCP_LIVE_CATALOG") != "1":
        pytest.skip("Set VIAPOL_MCP_LIVE_CATALOG=1 for official catalog reads")
    monkeypatch.setenv("VIAPOL_MCP_SOURCE_TOKEN", "fixture-source")
    monkeypatch.setenv("VIAPOL_MCP_DOMAIN_TOKEN", "fixture-domain")
    monkeypatch.setenv("VIAPOL_AIRFLOW_SERVICE_TOKEN", "fixture-airflow")
    sources = store.local_defaults(include_local=False)["source"]
    with store.connect() as db:
        db.execute("UPDATE settings SET value=jsonb_set(value,'{source}',%s)", (Jsonb(sources),))

    def read_catalog():
        return asyncio.run(domain_mcp.call_tool("read_catalog", {}, {"read_catalog"}, 45))

    def read_program(url):
        return asyncio.run(domain_mcp.call_tool("read_program", {"url": url}, {"read_program"}, 30))

    with serve(domain_mcp.build_app()[0]) as domain:
        monkeypatch.setenv("VIAPOL_MCP_DOMAIN_URL", domain + "/mcp")
        with serve(build_app()[0]) as source:
            monkeypatch.setenv("VIAPOL_MCP_SOURCE_URL", source + "/mcp")
            live = read_catalog()
            assert set(live.complete_sources) == set(sources.values())
            assert {row.source for row in live.rows if not row.cached} == set(sources.values())
            for name, address in sources.items():
                dates = [row.date for row in live.rows if row.source == address]
                print(f"{name}: {len(dates)} departures, {min(dates)} to {max(dates)}")
            first_tour = next(row for row in live.rows if row.source == sources["tours"])
            program = read_program(first_tour.url)
            assert program.data.title and (program.data.description or program.data.included)
            assert not program.cached
        fallback = read_catalog()
        assert fallback.rows == [row.model_copy(update={"cached": True}) for row in live.rows]
        assert not fallback.complete_sources
        assert read_program(program.source) == program.model_copy(update={"cached": True})

        # Read one real programme in the scheduled path, with independent snapshots in this fixture.
        zone = ZoneInfo("Europe/Minsk")
        daily = datetime.now(zone).replace(hour=3, minute=0, second=0, microsecond=0)
        now = daily - timedelta(seconds=1)
        sample = next(row for row in live.rows if row.date >= daily.date().isoformat() and row.source == sources["tours"])
        canonical = program_url(sample.url)
        assert canonical

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return now.astimezone(tz)

        monkeypatch.setattr(jobs, "datetime", Clock)
        with store.connect() as db:
            db.execute("UPDATE snapshots SET rows='[]'")
            db.execute("UPDATE snapshots SET rows=%s WHERE source=%s", (Jsonb([sample.model_dump()]), sample.source))
            db.execute("INSERT INTO job_ticks VALUES ('catalog',%s)", (daily - timedelta(minutes=5),))
        with serve(app) as api:
            monkeypatch.setenv("VIAPOL_API_URL", api)
            with serve(build_app()[0]) as moved:
                monkeypatch.setenv("VIAPOL_MCP_SOURCE_URL", moved + "/mcp")
                assert run_job("programs", "scheduled__before_minsk_03", timeout=45)["result"] == "not due"
                now = daily
                fresh = run_job("programs", "scheduled__minsk_03", timeout=45)
                assert fresh["result"] == {"fresh": 1, "cached": 0, "unavailable": 0}
                assert run_job("programs", "scheduled__minsk_03", timeout=45) == fresh
                with store.connect() as db:
                    saved = db.execute("SELECT checked,data FROM program_snapshots WHERE url=%s", (canonical,)).fetchone()
                assert saved and saved["checked"]
            now += timedelta(days=1)
            with store.connect() as db:
                db.execute("UPDATE job_ticks SET finished=%s WHERE name='catalog'", (now - timedelta(minutes=5),))
            assert run_job("programs", "scheduled__next_minsk_03", timeout=45)["result"] == {
                "fresh": 0, "cached": 1, "unavailable": 0,
            }
            with store.connect() as db:
                assert db.execute("SELECT checked,data FROM program_snapshots WHERE url=%s", (canonical,)).fetchone() == saved
