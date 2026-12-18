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
    assert checked_urls == [url] * 6


def test_live_official_catalog_through_both_levels(client, monkeypatch):
    import asyncio
    import os

    import pytest

    from services.api.viapol import domain_mcp
    from services.mcp_sources.server import build_app

    if os.getenv("VIAPOL_MCP_LIVE_CATALOG") != "1":
        pytest.skip("Set VIAPOL_MCP_LIVE_CATALOG=1 for official catalog reads")
    monkeypatch.setenv("VIAPOL_MCP_SOURCE_TOKEN", "fixture-source")
    monkeypatch.setenv("VIAPOL_MCP_DOMAIN_TOKEN", "fixture-domain")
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
