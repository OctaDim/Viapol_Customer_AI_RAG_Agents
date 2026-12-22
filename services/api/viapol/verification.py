"""Issue a single-use departure check for the selection in a claimed input."""

from uuid import uuid4

from mcp.server.fastmcp.exceptions import ToolError
from psycopg.types.json import Jsonb
from pydantic import PositiveInt
from viapol_mcp.models import CheckedAt, MCPModel

from . import case_context, handoff_mcp, store


class Binding(MCPModel):
    case_id: PositiveInt
    attempt: str
    card: str
    people: PositiveInt
    version: int


class Proof(MCPModel):
    id: str
    binding: Binding
    source: str
    complete: bool
    checked: CheckedAt
    observation: dict
    reservation: bool


def binding_for(card):
    active = case_context.active_turn()
    if active is None:
        return None
    case, item = active
    return Binding(case_id=case["id"], attempt=str(item["attempt_id"]), card=card["key"],
                   people=case["state"]["people"], version=case_context.version(case))


def selected(case, item):
    from .dialogue import fare_preferences

    text, profile = item["work_text"], case["state"]
    if text.startswith("pick:"):
        return next((row for key in ("options", "previous_options") for row in profile.get(key, [])
                     if row["key"] == text.removeprefix("pick:")), None)
    fare = profile.get("fare_change")
    if (fare and text == "/fare accept " + fare["token"]
            and fare_preferences(profile) == fare["preferences"]):
        return fare["current"]
    return None


def check_binding(binding, case, item):
    if (binding is None or binding.case_id != case["id"] or binding.attempt != str(item["attempt_id"])
            or binding.version != case_context.version(case) or binding.people != case["state"].get("people")):
        raise ToolError("Expired selection")
    card = selected(case, item)
    if card is None or card["key"] != binding.card:
        raise ToolError("Different selection")
    return card


def check_request(query, result=None):
    from .dialogue import _exact_seats

    binding = query.binding
    if binding is None:  # Unbound reads cannot authorize a transfer.
        return None
    with store.connect() as db:
        store.require_operational(db)
        case = case_context.current_case(db, store.config(db), binding.case_id)
        item = db.execute("""SELECT * FROM inbox WHERE case_id=%s AND attempt_id=%s AND NOT done
                             AND NOT failed AND attempt_until>clock_timestamp() FOR UPDATE""",
                          (binding.case_id, binding.attempt)).fetchone()
        if not item or not handoff_mcp.authorize(db, case, item):
            raise ToolError("Selection unavailable")
        card = check_binding(binding, case, item)
        if (query.url, query.date, query.start_time) != (card["url"], card["date"], card.get("start_time", "")):
            raise ToolError("Different departure")
        if result is None or result.match is None:
            return None
        match = result.match
        complete = match.source in result.complete_sources
        proof = Proof(id=uuid4().hex, binding=binding, observation=match.model_dump(), source=match.source,
                      complete=complete, checked=match.checked,
                      reservation=not match.cached and complete and (_exact_seats(match.seats) or 0) >= binding.people)
        db.execute("UPDATE inbox SET event=event || %s WHERE bot=%s AND seq=%s",
                   (Jsonb({"departure_proof": proof.model_dump()}), item["bot"], item["seq"]))
        return proof


def require(case, item, prepared, key):
    from .dialogue import _option, fare_preferences

    profile = prepared.turn["profile"]
    chosen = profile.get("chosen")
    if not item["work_text"].startswith(("pick:", "/fare accept ")):
        if key.verification_id or (chosen and chosen != case["state"].get("chosen")):
            raise ToolError("A reservation requires a verified selection")
        return
    stored = item["event"].get("departure_proof")
    if not stored or not key.verification_id or key.verification_id != prepared.turn.get("verification_id"):
        raise ToolError("Missing departure check")
    proof = Proof.model_validate(stored)
    previous = check_binding(proof.binding, case, item)
    if proof.id != key.verification_id or fare_preferences(profile) != fare_preferences(case["state"]):
        raise ToolError("Different departure check or group")
    if not proof.reservation:
        if chosen or profile.get("unconfirmed_departure") != proof.observation:
            raise ToolError("Only an open availability question is permitted")
        return
    expected = _option(proof.observation, case["state"])
    if chosen != expected or any(previous.get(k, "unknown") != chosen.get(k, "unknown")
                                 for k in ("price", "price_basis")):
        raise ToolError("Departure or fare changed")
