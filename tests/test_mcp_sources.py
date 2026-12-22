import asyncio

import httpx
from starlette.applications import Starlette
from starlette.responses import HTMLResponse
from starlette.routing import Route
from viapol_mcp.models import ProgramResult, ScheduleResult
from viapol_mcp.protocol import Peer, decode, discover, session

from services.mcp_sources.server import build_app
from tests.test_mcp_domain import serve


def departures(day, seats):
    return (
        '<tr class=tourTrbelassmb><td><a id="VApublish_ahref_t45" '
        'href="https://viapol.by/tour.htm">Несвиж</a>'
        f'<div id="VApublish_pldc_{day}">{seats}</div><td class=tourTdbelassmb5>Несвиж'
        '<td class=tourTdbelassmb6>180'
    )


def test_source_mcp_discovers_reads_and_validates_catalog_pages(monkeypatch):
    schedule = "<html>" + departures("2032-01-03", 2) + "</html>"
    program = (
        '<div class="psubtitle">Несвиж</div>'
        '<div class="ptourtextbr">Посещение замка</div>'
        '<div class="ptextcostinclude">Автобус</div>'
    )
    origin = Starlette(routes=[
        Route("/schedule", lambda _: HTMLResponse(schedule)),
        Route("/program", lambda _: HTMLResponse(program)),
    ])
    monkeypatch.setenv("VIAPOL_MCP_SOURCE_TOKEN", "fixture-source")
    monkeypatch.setenv("VIAPOL_MCP_DOMAIN_TOKEN", "fixture-domain")

    async def read(endpoint, address):
        async with session(Peer(endpoint, "fixture-source"), 2) as client:
            tools = {tool.name: tool for tool in await discover(client)}
            assert set(tools) == {"read_schedule", "read_program", "read_comparison", "search_knowledge"}
            assert all(tool.description and tool.outputSchema for tool in tools.values())
            assert all(tools[name].inputSchema["required"] == ["url", "timeout_seconds"]
                       for name in ("read_schedule", "read_program"))
            call = await client.call_tool("read_schedule", {"url": address + "/schedule", "timeout_seconds": 2})
            assert call.structuredContent is not None
            observed = decode(call, ScheduleResult).structured_content
            assert observed.source == address + "/schedule" and observed.complete and observed.checked_at
            assert [(row.date, row.seats, row.price) for row in observed.rows] == [("2032-01-03", "2", "180 BYN")]

            call = await client.call_tool("read_program", {"url": address + "/program", "timeout_seconds": 2})
            published = decode(call, ProgramResult).structured_content
            assert published.source == address + "/program" and published.checked_at
            assert published.data.description == ["Посещение замка"]
            assert published.data.included == ["Автобус"]

            invalid = await client.call_tool("read_schedule", {"url": "https://example.org/", "timeout_seconds": 2})
            assert invalid.isError
            invalid = await client.call_tool("read_schedule", {"url": address + "/schedule", "timeout_seconds": -1})
            assert invalid.isError

    with serve(origin) as address:
        monkeypatch.setenv("VIAPOL_MCP_CATALOG_LOOPBACK_ORIGIN", address)
        with serve(build_app()[0]) as endpoint:
            url = endpoint + "/mcp"
            assert httpx.get(url, headers={"Authorization": "Bearer fixture-domain"}).status_code == 401
            assert httpx.get(url, headers={
                "Authorization": "Bearer fixture-source", "Origin": "https://example.org",
            }).status_code == 403
            asyncio.run(read(url, address))
