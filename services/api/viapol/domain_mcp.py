"""Private MCP interface for the catalog operations owned by the Viapol API."""

import asyncio
from collections.abc import Collection

import uvicorn
from mcp.server.fastmcp.exceptions import ToolError
from pydantic import field_validator, model_validator
from viapol_mcp.models import (
    CheckedAt,
    Departure,
    DepartureDate,
    MCPModel,
    ProgramResult,
)
from viapol_mcp.protocol import (
    create_server,
    decode,
    discover,
    peer,
    protected_app,
    session,
)

from . import catalog, handoff_mcp, programs, store


class CatalogQuery(MCPModel):
    start: DepartureDate | None = None
    end: DepartureDate | None = None

    @model_validator(mode="after")
    def ordered_period(self):
        if self.start and self.end and self.start > self.end:
            raise ValueError("Invalid departure period")
        return self


class ProgramQuery(MCPModel):
    url: str

    @field_validator("url")
    @classmethod
    def official_address(cls, url: str) -> str:
        if (canonical := programs.program_url(url)) is None:
            raise ValueError("Invalid official program address")
        return canonical


class NoArguments(MCPModel):
    pass


class KnowledgeProbe(MCPModel):
    source: str | None
    checked_at: CheckedAt
    successful: bool


class PublishedDeparture(Departure):
    start_time: str = ""
    duration_days: int | None = None
    price_basis: str = "unknown"
    route: str = ""
    photo: str = ""
    source: str
    checked: CheckedAt
    cached: bool


class CatalogResult(MCPModel):
    rows: list[PublishedDeparture]
    complete_sources: list[str]


class DepartureReference(MCPModel):
    url: str
    date: DepartureDate
    start_time: str = ""

    @field_validator("url")
    @classmethod
    def official_address(cls, url: str) -> str:
        if programs.program_url(url) is None:
            raise ValueError("Invalid official program address")
        return url


class RecheckResult(CatalogResult):
    match: PublishedDeparture | None
    ambiguous: bool


class ProgramObservation(ProgramResult):
    cached: bool


class ToolResultUnavailable(ValueError):
    """The domain tool could not return a validated observation."""


def catalog_for_period(query: CatalogQuery) -> CatalogResult:
    with store.connect() as db:
        db.autocommit = True
        store.require_installation(db)
        departures = catalog.refresh(db, store.config(db))
    return CatalogResult.model_validate({
        "complete_sources": sorted(departures.complete_sources),
        "rows": [
            row for row in departures
            if (query.start is None or row["date"] >= query.start)
            and (query.end is None or row["date"] <= query.end)
        ],
    })


def published_program(query: ProgramQuery) -> ProgramObservation:
    with store.connect() as db:
        db.autocommit = True
        store.require_installation(db)
        result = programs.observation(db, query.url, store.config(db))
    if result is None:
        raise ToolError("Published program is unavailable")
    return ProgramObservation.model_validate(result)


def rechecked_departure(reference: DepartureReference) -> RecheckResult:
    result = catalog_for_period(CatalogQuery())
    matches = catalog.matching_departures(result.model_dump()["rows"], reference.model_dump())
    return RecheckResult.model_validate(result.model_dump() | {
        "match": matches[0] if len(matches) == 1 else None, "ambiguous": len(matches) > 1,
    })


def build_app():
    server = create_server("Viapol catalog operations", "DOMAIN", 8110)

    @server.tool()
    async def read_catalog(start: DepartureDate | None = None, end: DepartureDate | None = None) -> CatalogResult:
        """Read published departures for an optional inclusive date range."""
        return await asyncio.to_thread(catalog_for_period, CatalogQuery(start=start, end=end))

    @server.tool()
    async def read_program(url: str) -> ProgramObservation:
        """Read the official program or its last verified observation."""
        return await asyncio.to_thread(published_program, ProgramQuery(url=url))

    @server.tool()
    async def refresh_programs() -> programs.ProgramRefresh:
        """Refresh the published content for programs with upcoming departures."""
        def refresh():
            with store.connect() as db:
                db.autocommit = True
                store.require_installation(db)
                return programs.refresh(db, store.config(db))
        return await asyncio.to_thread(refresh)

    @server.tool()
    async def probe_knowledge() -> KnowledgeProbe:
        """Check the configured control document without publishing any content."""
        from .knowledge import probe_recovery_source

        def probe():
            with store.connect() as db:
                store.require_installation(db)
                cfg = store.config(db)
            return KnowledgeProbe.model_validate(probe_recovery_source(cfg))
        return await asyncio.to_thread(probe)

    @server.tool()
    async def recheck_departure(url: str, date: DepartureDate, start_time: str = "") -> RecheckResult:
        """Refresh the official timetable and resolve exactly the selected program, day and start time."""
        return await asyncio.to_thread(rechecked_departure, DepartureReference(url=url, date=date, start_time=start_time))

    @server.tool()
    async def handoff_case(case: int, bot: str, sequence: str, ticket: str) -> handoff_mcp.HandoffReceipt:
        """Commit a handoff already authorized by the API for the current tourist operation."""
        command = handoff_mcp.HandoffKey.model_validate({"case": case, "bot": bot, "sequence": sequence, "ticket": ticket})
        return await asyncio.to_thread(handoff_mcp.execute, command)

    return protected_app(server, "DOMAIN"), server.settings


TOOLS: dict[str, tuple[type[MCPModel], type[MCPModel]]] = {
    "read_catalog": (CatalogQuery, CatalogResult),
    "read_program": (ProgramQuery, ProgramObservation),
    "refresh_programs": (NoArguments, programs.ProgramRefresh),
    "probe_knowledge": (NoArguments, KnowledgeProbe),
    "recheck_departure": (DepartureReference, RecheckResult),
    "handoff_case": (handoff_mcp.HandoffKey, handoff_mcp.HandoffReceipt),
}


async def list_tools(allowed: Collection[str], timeout: float):
    """Return only the discovered definitions eligible for this request."""
    async with session(peer("DOMAIN", 8110), timeout) as client:
        return [tool for tool in await discover(client) if tool.name in allowed and tool.name in TOOLS]


async def call_tool(name: str, arguments: dict, allowed: Collection[str], timeout: float):
    """Validate the proposed operation before sending any protocol call."""
    if name not in allowed or name not in TOOLS:
        raise ValueError("MCP operation is not allowed for this request")
    input_model, output_model = TOOLS[name]
    command = input_model.model_validate(arguments)
    async with session(peer("DOMAIN", 8110), timeout) as client:
        if name not in {tool.name for tool in await discover(client)}:
            raise ValueError("MCP tool is unavailable")
        response = await client.call_tool(name, command.model_dump(exclude_none=True))
    try:
        return decode(response, output_model).structured_content
    except ValueError as error:
        raise ToolResultUnavailable("Domain observation unavailable") from error


if __name__ == "__main__":
    app, settings = build_app()
    uvicorn.run(app, host=settings.host, port=settings.port)
