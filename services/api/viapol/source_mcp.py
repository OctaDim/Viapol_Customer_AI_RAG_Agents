"""Read official observations through the MCP source service."""

import asyncio
import os
from typing import Literal

import httpx
from mcp.shared.exceptions import McpError
from viapol_mcp.models import MCPModel, ProgramResult, ReadTimeout, ScheduleResult
from viapol_mcp.protocol import decode, discover, peer, session


class SourceUnavailable(ValueError):
    """The source or its MCP transport could not provide a valid observation."""


class ReadArguments(MCPModel):
    url: str
    timeout_seconds: ReadTimeout


def enabled() -> bool:
    return bool(
        os.environ.get("VIAPOL_MCP_REQUIRED") == "1"
        or os.environ.get("VIAPOL_MCP_SOURCE_URL")
        or os.environ.get("VIAPOL_MCP_SOURCE_TOKEN")
    )


async def _read[T: MCPModel](
    tool: Literal["read_schedule", "read_program"], arguments: ReadArguments, model: type[T],
) -> T:
    async with session(peer("SOURCE", 8111), arguments.timeout_seconds) as client:
        if tool not in {entry.name for entry in await discover(client)}:
            raise SourceUnavailable("Expected tool is unavailable")
        response = await client.call_tool(tool, arguments.model_dump())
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
    except (httpx.HTTPError, McpError, ValueError, ExceptionGroup):
        raise SourceUnavailable("Official observation unavailable") from None


def schedule(url: str, timeout: float) -> ScheduleResult:
    return _observe("read_schedule", url, timeout, ScheduleResult)


def program(url: str, timeout: float) -> ProgramResult:
    return _observe("read_program", url, timeout, ProgramResult)
