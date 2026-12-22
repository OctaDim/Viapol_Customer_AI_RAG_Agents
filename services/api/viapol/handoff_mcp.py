"""Execute a server-prepared tourist handoff under its durable inbox lease."""

import asyncio
from typing import Literal
from uuid import UUID, uuid4

from mcp.server.fastmcp.exceptions import ToolError
from psycopg.types.json import Jsonb
from pydantic import Field, JsonValue
from viapol_mcp.models import MCPModel

from . import store
from .delivery import CASE_NOT_EXPIRED, retention_parameters


class HandoffKey(MCPModel):
    verification_id: str | None = Field(default=None, pattern=r"^[0-9a-f]{32}$")
    case: int = Field(gt=0, lt=2**63)
    bot: Literal["web", "public"]
    sequence: str = Field(pattern=r"^[0-9]{1,20}$")
    ticket: str = Field(pattern=r"^[0-9a-f]{32}$")


class HandoffReceipt(MCPModel):
    recorded: Literal[True] = True
    transfer: str
    delivery_confirmed: bool
    knowledge_query: str | None = None


class HandoffStage(MCPModel):
    ticket: str
    attempt: str
    version: int
    selection: int
    mode: str
    profile: dict[str, JsonValue]
    turn: dict[str, JsonValue]
    bump_selection: bool
    query: dict[str, JsonValue] | None
    fragment: dict[str, JsonValue] | None
    delayed: bool
    probe_ok: bool


def prepare(case, item, turn, bump, pending, fragment, delayed):
    key = HandoffKey(case=case["id"], bot=item["bot"], sequence=item["seq"], ticket=uuid4().hex,
                     verification_id=turn.get("verification_id"))
    flow = turn.get("agenda")
    snapshots = flow.program_snapshots if flow else {}
    prepared = HandoffStage(
        ticket=key.ticket, attempt=str(item["attempt_id"]), version=case["assignment_version"], selection=case["selection_version"],
        mode=case["mode"], profile=case["state"], bump_selection=bump, query=pending[0] if pending else None,
        fragment=fragment, delayed=delayed, probe_ok=bool(pending and not delayed and pending[1].result()),
        turn={field: turn[field] for field in ("lang", "resume_url", "interrupted", "completed_parts", "unavailable", "reply_source", "profile", "reply", "actions", "additional_tour", "primary_answer", "asks_tourist", "substantive", "intent",
                                               "handoff", "handoff_request", "cards", "card_evidence", "fact_candidates", "company_reply", "same_search", "verification_id", "program_observation") if field in turn},
    )
    if snapshots:
        from .case_context import fingerprint

        prepared.turn["program_versions"] = {url: row.checked_at for url, row in snapshots.items()}
        prepared.turn["program_content"] = {url: fingerprint(row.data.model_dump()) for url, row in snapshots.items()}
    return key, prepared


def stage(db, case, item, turn, bump, pending, fragment, delayed):
    key, prepared = prepare(case, item, turn, bump, pending, fragment, delayed)
    db.execute("UPDATE inbox SET event=event || %s WHERE bot=%s AND seq=%s AND attempt_id=%s",
               (Jsonb({"staff_handoff": prepared.model_dump()}), key.bot, key.sequence, item["attempt_id"]))
    return key


def authorize(db, case, item):
    if item["bot"] == "public":
        return (case["origin_channel"] == "telegram" and case["origin_identity"] == item["stream_key"]
                and bool(db.execute("""SELECT 1 FROM channels WHERE kind='telegram' AND identity=%s
                    AND case_id=%s FOR SHARE""", (item["stream_key"],case["id"])).fetchone()))
    identity = item["event"].get("identity")
    return item["stream_key"] == str(case["id"]) and case["origin_identity"] == identity and bool(db.execute("""
        SELECT 1 FROM web_sessions WHERE identity=%s AND channel=%s FOR SHARE
    """, (identity, case["origin_channel"])).fetchone())


def publish(db, cfg, case, item, prepared):
    from . import ingress, knowledge, routing
    from .case_context import project

    # Preserve private API fields without exposing them to the planner.
    if item["work_text"] == "/staff":
        prepared.turn["profile"] = dict(case["state"])
    visible = project(case["state"]).profile()
    for key, value in case["state"].items():
        if key not in visible and key != "manual":
            prepared.turn["profile"].setdefault(key, value)
    if ingress.finish_previous(db, case, ingress.deferred_search(db, case), item, prepared.turn, cfg):
        return None
    if prepared.query and not knowledge.current_source(cfg, prepared.query):
        raise ToolError("Knowledge source changed")
    if prepared.bump_selection:
        ingress.increase_selection_version(db, case)
    # JSON staging breaks object identity. Keep publication metadata on the
    # stored selection as well as the card queued for delivery.
    cards = {card["key"]: card for card in prepared.turn.get("cards", [])}
    options = prepared.turn["profile"].get("options")
    if options and cards:
        prepared.turn["profile"]["options"] = [cards.get(row["key"], row) for row in options]
    turn_id = item["event"].get("public_input_id")
    answer = routing.publish_turn(db, case, item["work_text"], cfg, prepared.turn, message_id=turn_id)
    from . import catalog_progress, diagnostics
    diagnostics.publish(db, item, prepared.turn, answer)
    catalog_progress.replace_answer(db, item, answer)
    query_id = None
    if prepared.query and turn_id:
        query_id = knowledge.persist_observation(db, case, cfg, prepared.query, prepared.fragment,
            prepared.delayed, prepared.probe_ok, answer, turn_id)
    return query_id


def execute(key):
    from . import ingress, programs, turn_limits, verification

    with store.connect() as db:
        store.require_operational(db)
        cfg = store.config(db)
        case = db.execute(f"""
            SELECT c.* FROM cases c WHERE c.id=%s AND ({CASE_NOT_EXPIRED}) FOR UPDATE
        """, (key.case, *retention_parameters(cfg))).fetchone()
        item = db.execute("""
            SELECT *,attempt_until>now() AS held FROM inbox WHERE bot=%s AND seq=%s AND case_id=%s FOR UPDATE
        """, (key.bot, key.sequence, key.case)).fetchone()
        if not case or not item or not authorize(db, case, item):
            raise ToolError("Handoff is unavailable for this conversation")
        receipt = item["event"].get("staff_handoff_receipt", {})
        if item["done"] and receipt.get("ticket") == key.ticket and receipt.get("verification_id") == key.verification_id:
            return handoff_receipt(db, receipt)
        data = item["event"].get("staff_handoff", {})
        if item["done"] or item["failed"] or not item["held"] or data.get("ticket") != key.ticket or (
            data.get("attempt") != str(item["attempt_id"])
        ):
            raise ToolError("Handoff lease is no longer current")
        prepared = HandoffStage.model_validate(data)
        if (prepared.version, prepared.selection, prepared.mode, prepared.profile) != (
            case["assignment_version"], case["selection_version"], case["mode"], case["state"],
        ) or case["mode"] == "human":
            raise ToolError("The conversation changed before handoff")
        if not programs.current_versions(db, prepared.turn):
            raise ToolError("Program evidence changed")
        verification.require(case, item, prepared, key)
        query_id = publish(db, cfg, case, item, prepared)
        transfer = db.execute("SELECT id FROM transfers WHERE case_id=%s ORDER BY opened DESC,id DESC LIMIT 1",
                              (case["id"],)).fetchone()
        if not transfer:
            raise ToolError("Handoff could not be recorded")
        receipt = {"ticket": key.ticket, "verification_id": key.verification_id, "transfer": str(transfer["id"]), "knowledge_query": str(query_id) if query_id else None}
        db.execute("UPDATE inbox SET event=(event-'staff_handoff'-'departure_proof') || %s WHERE bot=%s AND seq=%s",
                   (Jsonb({"staff_handoff_receipt": receipt}), key.bot, key.sequence))
        ingress.complete(db, item)
        turn_limits.require_current_write(db, item)
        return handoff_receipt(db, receipt)


def handoff_receipt(db, receipt):
    ident = receipt["transfer"]
    delivered = db.execute("SELECT 1 FROM deliveries WHERE transfer=%s", (ident,)).fetchone() is not None
    return HandoffReceipt(transfer=ident, delivery_confirmed=delivered, knowledge_query=receipt["knowledge_query"])


def invoke(cfg, item, key, pending, delayed):
    from . import domain_mcp, ingress, knowledge

    with ingress.heartbeat(item):
        result = asyncio.run(domain_mcp.call_tool("handoff_case", key.model_dump(), {"handoff_case"},
                                                 cfg["transport"]["request_timeout_seconds"]))
    if pending and delayed and result.knowledge_query:
        knowledge.watch_request(cfg, UUID(result.knowledge_query), pending[1], pending[2])()
    return result.recorded
