"""Read official observations through the MCP source service."""

import asyncio
import os
from typing import Literal

import httpx
from mcp.shared.exceptions import McpError
from pydantic import Field
from viapol_mcp.comparison import ComparisonPage
from viapol_mcp.knowledge import SearchResult, SourceLookup
from viapol_mcp.models import MCPModel, ProgramResult, ReadTimeout, ScheduleResult
from viapol_mcp.protocol import decode, discover, peer, session


class SourceUnavailable(ValueError):
    """The source or its MCP transport could not provide a valid observation."""


class ReadArguments(MCPModel):
    url: str
    timeout_seconds: ReadTimeout


class ComparisonArguments(ReadArguments):
    redirects: int = Field(ge=0)
    limit: int = Field(gt=0)


async def comparison(url, cfg) -> ComparisonPage:
    command = ComparisonArguments(url=url, timeout_seconds=cfg["timeouts"]["viapol_website_seconds"],
                                  redirects=cfg["comparison"]["redirect_limit"], limit=cfg["comparison"]["page_limit_bytes"])
    return await _read("read_comparison", command, ComparisonPage)


async def lookup(command: SourceLookup, progress=None) -> SearchResult:
    return await _read("search_knowledge", command, SearchResult, progress)


def enabled() -> bool:
    return bool(
        os.environ.get("VIAPOL_MCP_REQUIRED") == "1"
        or os.environ.get("VIAPOL_MCP_SOURCE_URL")
        or os.environ.get("VIAPOL_MCP_SOURCE_TOKEN")
    )


async def _read[T: MCPModel](
    tool: str, arguments, model: type[T], progress=None,
) -> T:
    async with (asyncio.timeout(arguments.timeout_seconds),
                session(peer("SOURCE", 8111), arguments.timeout_seconds) as client):
        if tool not in {entry.name for entry in await discover(client)}:
            raise SourceUnavailable("Expected tool is unavailable")
        response = await client.call_tool(tool, arguments.model_dump(exclude_none=True), progress_callback=progress)
        return decode(response, model).structured_content


def _observe[T: (ScheduleResult, ProgramResult)](
    tool: Literal["read_schedule", "read_program"], url: str, timeout: float, model: type[T],
) -> T:
    try:
        arguments = ReadArguments(url=url, timeout_seconds=timeout)
        result = asyncio.run(_read(tool, arguments, model))
        if result.source != url:
            raise SourceUnavailable("Unexpected observation source")
        return result
    except (TimeoutError, httpx.HTTPError, McpError, ValueError, ExceptionGroup):
        raise SourceUnavailable("Official observation unavailable") from None


def schedule(url: str, timeout: float) -> ScheduleResult:
    return _observe("read_schedule", url, timeout, ScheduleResult)


def program(url: str, timeout: float) -> ProgramResult:
    return _observe("read_program", url, timeout, ProgramResult)
