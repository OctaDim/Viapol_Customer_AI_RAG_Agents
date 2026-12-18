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


def stage(db, case, item, turn, bump, pending, fragment, delayed):
    key = HandoffKey(case=case["id"], bot=item["bot"], sequence=item["seq"], ticket=uuid4().hex)
    prepared = HandoffStage(
        ticket=key.ticket, attempt=str(item["attempt_id"]), version=case["assignment_version"], selection=case["selection_version"],
        mode=case["mode"], profile=case["state"], bump_selection=bump, query=pending[0] if pending else None,
        fragment=fragment, delayed=delayed, probe_ok=bool(pending and not delayed and pending[1].result()),
        turn={field: turn[field] for field in ("profile", "reply", "actions", "primary_answer", "intent",
                                               "handoff", "handoff_request", "cards", "card_evidence", "fact_candidates", "company_reply") if field in turn},
    )
    db.execute("UPDATE inbox SET event=event || %s WHERE bot=%s AND seq=%s AND attempt_id=%s",
               (Jsonb({"staff_handoff": prepared.model_dump()}), key.bot, key.sequence, item["attempt_id"]))
    return key


def authorize(db, case, item):
    if item["bot"] == "public":
        return case["origin_channel"] == "telegram" and case["origin_identity"] == item["stream_key"]
    identity = item["event"].get("identity")
    return case["origin_identity"] == identity and bool(db.execute("""
        SELECT 1 FROM web_sessions WHERE identity=%s AND channel=%s FOR SHARE
    """, (identity, case["origin_channel"])).fetchone())


def verify_reservation(case, item, prepared):
    text = item["work_text"]
    if not text.startswith(("pick:", "/fare accept ")):
        return
    chosen = prepared.turn["profile"].get("chosen")
    if text.startswith("pick:"):
        raw = text.removeprefix("pick:")
        previous = next((card for name in ("options", "previous_options")
                         for card in case["state"].get(name, []) if card["key"] == raw), None)
    else:
        fare = case["state"].get("fare_change") or {}
        previous = fare.get("current") if text == "/fare accept " + str(fare.get("token")) else None
    if not chosen or not previous or any(chosen.get(field) != previous.get(field) for field in ("url", "date", "price")):
        raise ToolError("Selected departure could not be verified for handoff")
    if ((previous.get("start_time") and chosen.get("start_time") != previous["start_time"])
            or chosen.get("price_basis", "unknown") != previous.get("price_basis", "unknown")):
        raise ToolError("Selected departure conditions have changed")


def execute(key):
    from . import ingress, knowledge, routing

    with store.connect() as db:
        store.require_installation(db)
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
        if item["done"] and receipt.get("ticket") == key.ticket:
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
        verify_reservation(case, item, prepared)
        if prepared.bump_selection:
            ingress.increase_selection_version(db, case)
        turn_id = item["event"].get("public_input_id")
        answer = routing.publish_turn(db, case, item["work_text"], cfg, prepared.turn, message_id=turn_id)
        transfer = db.execute("SELECT id FROM transfers WHERE case_id=%s ORDER BY opened DESC,id DESC LIMIT 1",
                              (case["id"],)).fetchone()
        if not transfer:
            raise ToolError("Handoff could not be recorded")
        query_id = None
        if prepared.query and turn_id:
            query_id = knowledge.persist_observation(db, case, cfg, prepared.query, prepared.fragment,
                prepared.delayed, prepared.probe_ok, answer, turn_id)
        receipt = {"ticket": key.ticket, "transfer": str(transfer["id"]), "knowledge_query": str(query_id) if query_id else None}
        db.execute("UPDATE inbox SET event=(event-'staff_handoff') || %s WHERE bot=%s AND seq=%s",
                   (Jsonb({"staff_handoff_receipt": receipt}), key.bot, key.sequence))
        ingress.complete(db, item)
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
