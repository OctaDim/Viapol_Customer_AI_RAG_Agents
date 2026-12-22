"""Private MCP interface for the catalog operations owned by the Viapol API."""

import asyncio
from collections.abc import Collection

import uvicorn
from mcp.server.fastmcp import Context
from mcp.server.fastmcp.exceptions import ToolError
from pydantic import Field, field_validator, model_validator
from viapol_mcp.knowledge import Fields, Lookup, SearchResult, SourceLookup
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
from viapol_mcp.timing import measure

from . import (
    case_context,
    catalog,
    company_facts,
    competitors,
    diagnostics,
    handoff_mcp,
    programs,
    source_mcp,
    store,
    turn_limits,
    verification,
)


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


class ComparisonQuery(MCPModel):
    url: str = Field(min_length=1, max_length=2048)


def installation_settings():
    with store.connect() as db:
        store.require_operational(db)
        return store.config(db)


async def knowledge_observation(cfg, query, progress=None):
    settings = cfg["knowledge_base"]
    if not settings["enabled"] or not settings["api_url"]:
        raise ToolError("Knowledge is disabled")
    command = SourceLookup(url=settings["api_url"], fields=Fields.model_validate(settings["contract"]),
                           query=query, timeout_seconds=cfg["timeouts"]["knowledge_base_request_timeout_seconds"])
    try:
        return await source_mcp.lookup(command, progress)
    except source_mcp.SourceUnavailable:
        raise ToolError("Knowledge source unavailable") from None


class NoArguments(MCPModel):
    pass


class KnowledgeProbe(MCPModel):
    source: str | None
    checked_at: CheckedAt
    successful: bool
    matching_fragments: int = Field(ge=0)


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
    binding: verification.Binding | None = None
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
    verification_id: str | None = None
    reservation: bool = False
    match: PublishedDeparture | None
    ambiguous: bool


class ProgramObservation(ProgramResult):
    cached: bool
    snapshot: bool = False


class ToolResultUnavailable(ValueError):
    """The domain tool could not return a validated observation."""


def catalog_for_period(query: CatalogQuery) -> CatalogResult:
    with store.connect() as db:
        db.autocommit = True
        store.require_operational(db)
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
        store.require_operational(db)
        result = programs.observation(db, query.url, store.config(db))
    if result is None:
        raise ToolError("Published program is unavailable")
    return ProgramObservation.model_validate(result | {"snapshot": True})


def rechecked_departure(reference: DepartureReference) -> RecheckResult:
    verification.check_request(reference)
    result = catalog_for_period(CatalogQuery())
    matches = catalog.matching_departures(result.model_dump()["rows"], reference.model_dump())
    observation = RecheckResult.model_validate(result.model_dump() | {
        "match": matches[0] if len(matches) == 1 else None, "ambiguous": len(matches) > 1,
    })
    if proof := verification.check_request(reference, observation):
        observation.verification_id = proof.id
        observation.reservation = proof.reservation
    return observation


def build_app():
    # Resolve the lazy context dependencies here, after module initialization.
    with measure("context_startup"):
        from . import ingress, questions, routing  # noqa: F401

    server = create_server("Viapol domain operations", "DOMAIN", 8110, progress=True)

    @server.tool()
    async def read_case_context(case_id: int, attempt: str, sections: list[case_context.Section],
                                expected_version: int | None = None) -> case_context.Snapshot:
        """Read authorized sections for the current conversation and return their versions."""
        query = case_context.Read(case_id=case_id, attempt=attempt, sections=sections, expected_version=expected_version)
        return await asyncio.to_thread(case_context.read, query)

    @server.tool()
    async def update_case_context(case_id: int, bot: str, sequence: str, operation_id: str, expected_version: int,
                                  operation: case_context.Operation, changes: case_context.Changes) -> case_context.Receipt:
        """Commit the API-prepared context change, answer and deliveries exactly once."""
        command = case_context.Update.model_validate({
            "case_id": case_id, "bot": bot, "sequence": sequence, "operation_id": operation_id,
            "expected_version": expected_version, "operation": operation, "changes": changes,
        })
        return await asyncio.to_thread(case_context.update, command)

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
                store.require_operational(db)
                return programs.refresh(db, store.config(db))
        return await asyncio.to_thread(refresh)

    @server.tool()
    async def read_comparison(url: str) -> competitors.Offer:
        """Observe published conditions on a public comparison page."""
        cfg = await asyncio.to_thread(installation_settings)
        try:
            return competitors.normalize(await source_mcp.comparison(url, cfg))
        except source_mcp.SourceUnavailable:
            raise ToolError("Comparison page unavailable") from None

    @server.tool()
    async def read_facts() -> company_facts.Facts:
        """Read editor facts currently authorized for public use."""
        return company_facts.approved(await asyncio.to_thread(installation_settings))

    @server.tool()
    async def search_knowledge(question: str, route: str, departure: DepartureDate, lang: str, ctx: Context) -> SearchResult:
        """Ask a short, anonymous question on any relevant topic for a verified departure."""
        async def notify(progress, total, message):
            await ctx.report_progress(progress, total, message)

        if not question.strip() or len(question) > 400 or any(c in question for c in "<>@") or "://" in question:
            raise ToolError("Invalid supplemental question")
        query = Lookup.model_validate({"question": question, "route": route, "departure": departure, "lang": lang})
        return await knowledge_observation(await asyncio.to_thread(installation_settings), query, notify)

    @server.tool()
    async def probe_knowledge() -> KnowledgeProbe:
        """Check the configured control document with the same knowledge reader."""
        from .knowledge import recovery_policy

        cfg = await asyncio.to_thread(installation_settings)
        kb = cfg["knowledge_base"]
        result = await knowledge_observation(cfg, Lookup(question=kb["recovery_probe_query"]))
        if not result.available:
            raise ToolError("Knowledge control search unavailable")
        matches = sum(fragment.document_id == kb["recovery_probe_document_id"] and bool(fragment.text and fragment.title)
                      for fragment in result.fragments)
        ok = (result.elapsed_seconds <= cfg["timeouts"]["knowledge_base_initial_seconds"]
              and any(fragment.document_id == kb["recovery_probe_document_id"] for fragment in result.fragments))
        return KnowledgeProbe(source=recovery_policy(cfg), checked_at=result.started_at,
                              successful=ok, matching_fragments=matches)

    @server.tool()
    async def recheck_departure(url: str, date: DepartureDate, start_time: str = "",
                                binding: verification.Binding | None = None) -> RecheckResult:
        """Refresh the official timetable and resolve exactly the selected program, day and start time."""
        return await asyncio.to_thread(rechecked_departure, DepartureReference(url=url, date=date, start_time=start_time, binding=binding))

    @server.tool()
    async def handoff_case(case: int, bot: str, sequence: str, ticket: str,
                           verification_id: str | None = None) -> handoff_mcp.HandoffReceipt:
        """Commit a handoff already authorized by the API for the current tourist operation."""
        command = handoff_mcp.HandoffKey.model_validate({"case": case, "bot": bot, "sequence": sequence, "ticket": ticket, "verification_id": verification_id})
        return await asyncio.to_thread(handoff_mcp.execute, command)

    return protected_app(server, "DOMAIN"), server.settings


TOOLS: dict[str, tuple[type[MCPModel], type[MCPModel]]] = {
    "read_case_context": (case_context.Read, case_context.Snapshot),
    "update_case_context": (case_context.Update, case_context.Receipt),
    "read_comparison": (ComparisonQuery, competitors.Offer),
    "read_facts": (NoArguments, company_facts.Facts),
    "search_knowledge": (Lookup, SearchResult),
    "read_catalog": (CatalogQuery, CatalogResult),
    "read_program": (ProgramQuery, ProgramObservation),
    "refresh_programs": (NoArguments, programs.ProgramRefresh),
    "probe_knowledge": (NoArguments, KnowledgeProbe),
    "recheck_departure": (DepartureReference, RecheckResult),
    "handoff_case": (handoff_mcp.HandoffKey, handoff_mcp.HandoffReceipt),
}


async def list_tools(allowed: Collection[str], timeout: float):
    """Return only the discovered definitions eligible for this request."""
    budget = turn_limits.active.get()
    seconds = min(timeout, budget.main_seconds()) if budget else timeout
    with measure("list_tools"):
        async with turn_limits.bounded(seconds), session(peer("DOMAIN", 8110), timeout) as client:
            return [tool for tool in await discover(client) if tool.name in allowed and tool.name in TOOLS]


async def call_tool(name: str, arguments: dict, allowed: Collection[str], timeout: float, *, progress=None):
    """Validate the proposed operation before sending any protocol call."""
    if name not in allowed or name not in TOOLS:
        raise ValueError("MCP operation is not allowed for this request")
    input_model, output_model = TOOLS[name]
    command = input_model.model_validate(arguments)
    with measure(name):
        async with turn_limits.operation(name):
            call = await asyncio.to_thread(diagnostics.Operation, name)
            try:
                result = await _request(name, command, output_model, timeout, progress)
            except asyncio.CancelledError:
                await asyncio.to_thread(call.finish, "cancelled")
                raise
            except TimeoutError:
                await asyncio.to_thread(call.finish, "timeout")
                raise
            except ToolResultUnavailable:
                await asyncio.to_thread(call.finish, "invalid_output")
                raise
            except ValueError:
                await asyncio.to_thread(call.finish, "tool_rejected")
                raise
            except Exception:
                await asyncio.to_thread(call.finish, "provider_unavailable")
                raise
            await asyncio.to_thread(call.finish, "success")
            return result


async def _request(name, command, output_model, timeout, progress):
    await asyncio.to_thread(case_context.check_active)
    async with session(peer("DOMAIN", 8110), timeout) as client:
        if name not in {tool.name for tool in await discover(client)}:
            raise ValueError("MCP tool is unavailable")
        await asyncio.to_thread(case_context.check_active)
        # Omit absent optional tool arguments only. Nested nulls are part of
        # the prepared context (e.g. a required open-ended travel period).
        arguments = {key: value for key, value in command.model_dump().items()
                     if value is not None or type(command).model_fields[key].is_required()}
        response = await client.call_tool(name, arguments, progress_callback=progress)
    try:
        return decode(response, output_model).structured_content
    except ValueError as error:
        raise ToolResultUnavailable("Domain observation unavailable") from error


if __name__ == "__main__":
    app, settings = build_app()
    uvicorn.run(app, host=settings.host, port=settings.port)
