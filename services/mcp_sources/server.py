"""Read published catalog data through a private MCP endpoint."""

import asyncio
import os
from urllib.parse import urlsplit

import httpx
import uvicorn
from mcp.server.fastmcp import Context
from mcp.server.fastmcp.exceptions import ToolError
from viapol_mcp.comparison import ComparisonPage, read_page
from viapol_mcp.knowledge import Fields, Lookup, SearchResult, SourceLookup, search
from viapol_mcp.models import ProgramResult, ReadTimeout, ScheduleResult
from viapol_mcp.protocol import LOOPBACK, create_server, protected_app
from viapol_mcp.site import program_url
from viapol_mcp.site import read_program as read_program_page
from viapol_mcp.site import read_schedule as read_schedule_page

OFFICIAL_HOSTS = {"viapol.by", "www.viapol.by"}


def allowed_page(url: str, local_origin: str, *, program: bool) -> str:
    parts = urlsplit(url)
    if parts.username or parts.password or parts.fragment or not parts.path.startswith("/"):
        raise ValueError("Invalid source address")
    if parts.scheme == "https" and parts.hostname in OFFICIAL_HOSTS and parts.port in (None, 443):
        if program and program_url(url) != url:
            raise ValueError("Expected canonical program address")
        return url
    if local_origin and parts.hostname in LOOPBACK and f"{parts.scheme}://{parts.netloc}" == local_origin:
        return url
    raise ValueError("Source address outside the official catalog")


def build_app():
    server = create_server("Viapol sources", "SOURCE", 8111, progress=True)
    local_origin = os.environ.get("VIAPOL_MCP_CATALOG_LOOPBACK_ORIGIN", "")
    if local_origin:
        parts = urlsplit(local_origin)
        if (parts.scheme != "http" or parts.hostname not in LOOPBACK or parts.username or parts.password
                or parts.path or parts.query or parts.fragment or parts.port is None):
            raise ValueError("Invalid isolated catalog origin")

    @server.tool()
    async def read_schedule(url: str, timeout_seconds: ReadTimeout) -> ScheduleResult:
        """Read departures from one published Viapol schedule."""
        try:
            target = allowed_page(url, local_origin, program=False)
            return await asyncio.to_thread(read_schedule_page, target, timeout_seconds)
        except (httpx.HTTPError, ValueError):
            raise ToolError("Official schedule is unavailable") from None

    @server.tool()
    async def read_program(url: str, timeout_seconds: ReadTimeout) -> ProgramResult:
        """Read the published description and included services of a program."""
        try:
            target = allowed_page(url, local_origin, program=True)
            return await asyncio.to_thread(read_program_page, target, timeout_seconds)
        except (httpx.HTTPError, ValueError):
            raise ToolError("Official program is unavailable") from None

    @server.tool()
    async def read_comparison(url: str, timeout_seconds: ReadTimeout, redirects: int, limit: int) -> ComparisonPage:
        """Read a bounded public tour page."""
        page = await asyncio.to_thread(read_page, url, timeout_seconds, redirects, limit)
        if page is None:
            raise ToolError("Public comparison page unavailable")
        return page

    @server.tool()
    async def search_knowledge(url: str, fields: Fields, query: Lookup, timeout_seconds: ReadTimeout,
                               ctx: Context) -> SearchResult:
        """Read supplemental fragments from the configured knowledge endpoint."""
        async def notify(start):
            await ctx.report_progress(1, 2, start.model_dump_json())

        try:
            command = SourceLookup(url=url, fields=fields, query=query, timeout_seconds=timeout_seconds)
            return await search(command, notify=notify)
        except ValueError:
            raise ToolError("Knowledge source configuration unavailable") from None

    return protected_app(server, "SOURCE"), server.settings

if __name__ == "__main__":
    app, settings = build_app()
    uvicorn.run(app, host=settings.host, port=settings.port)
