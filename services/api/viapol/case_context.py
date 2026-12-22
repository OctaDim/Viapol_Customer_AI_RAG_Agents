"""Conversation capabilities are bound to a claimed tourist input in the API inbox."""

import asyncio
import json
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Literal
from uuid import UUID

from mcp.server.fastmcp.exceptions import ToolError
from psycopg.types.json import Jsonb
from pydantic import Field, JsonValue, PositiveInt
from typing_extensions import TypedDict
from viapol_mcp.models import DepartureDate, MCPModel

from . import handoff_mcp, store, unfinished
from .delivery import CASE_NOT_EXPIRED, retention_parameters
from .preferences import Condition

Section = Literal[
    "preferences",
    "current_selection",
    "previous_selection",
    "chosen_departure",
    "pending_questions",
    "conversation",
    "case_mode",
]
Operation = Literal["preferences", "selection", "chosen_departure", "clarification"]

Record = dict[str, JsonValue]


class Period(TypedDict):
    start: DepartureDate
    end: DepartureDate | None


class Preferences(TypedDict, total=False):
    route: str
    start: DepartureDate
    end: DepartureDate | None
    date_options: list[Period]
    people: PositiveInt
    party_sizes: list[PositiveInt]
    party_decision_date: DepartureDate
    adults: PositiveInt
    children: int
    budget: Record
    duration_days: PositiveInt
    interests: list[str]
    priority: Literal["program", "budget"]
    accommodation: str
    departure_city: str
    special_conditions: str
    conditions: list[Condition]
    earliest_departure: str
    reference_price: Record


class Questions(TypedDict, total=False):
    unresolved_condition: PositiveInt
    communication_lang: Literal["ru", "en"]
    selection_lang: Literal["ru", "en"]
    tour_choice: Record
    pending_clarification: Record
    discussed_programs: list[Record]
    program_question: Record
    comparison_question: Record
    fallback_question: int
    awaiting_people: bool
    fare_change: Record
    confirmed_conditions: Record
    contact_offered: bool
    agreed_fare_change: Record
    unconfirmed_departure: Record


class Changes(MCPModel):
    preferences: Preferences
    current_selection: list[Record] | None = None
    previous_selection: list[Record] | None = None
    chosen_departure: Record | None = None
    pending_questions: Questions = Field(default_factory=Questions)

    def profile(self):
        profile = self.model_dump(mode="json")["preferences"] | dict(self.pending_questions)
        for key, value in (
            ("options", self.current_selection),
            ("previous_options", self.previous_selection),
            ("chosen", self.chosen_departure),
        ):
            if value is not None:
                profile[key] = value
        return profile


class Read(MCPModel):
    case_id: int = Field(gt=0, lt=2**63)
    attempt: str = Field(pattern=r"^[a-f0-9-]{36}$")
    sections: list[Section] = Field(min_length=1, max_length=7)
    expected_version: int | None = None


class Message(MCPModel):
    id: int
    author: str
    body: str


class Snapshot(MCPModel):
    context_version: int
    selection_version: int
    assignment_version: int
    preferences: Preferences | None = None
    current_selection: list[Record] | None = None
    previous_selection: list[Record] | None = None
    chosen_departure: Record | None = None
    pending_questions: Questions | None = None
    conversation: list[Message] | None = None
    unfinished_requests: list[unfinished.Pending] = Field(default_factory=list)
    case_mode: str | None = None
    booking_confirmed: bool | None = None
    booking: Record | None = None
    provisional: Changes | None = None
    previous_program: Record | None = None

    def profile(self):
        return Changes(
            preferences=self.preferences or {},
            current_selection=self.current_selection,
            previous_selection=self.previous_selection,
            chosen_departure=self.chosen_departure,
            pending_questions=self.pending_questions or {},
        ).profile()


class Update(MCPModel):
    case_id: int = Field(gt=0, lt=2**63)
    bot: Literal["web", "public"]
    sequence: str = Field(pattern=r"^[0-9]{1,20}$")
    operation_id: str = Field(pattern=r"^[a-f0-9]{32}$")
    operation: Operation
    changes: Changes
    expected_version: int


class Receipt(MCPModel):
    status: Literal["applied", "already_applied", "conflict"]
    context_version: int
    selection_version: int
    changed_fields: list[str]
    invalidated_results: list[str]
    knowledge_query: str | None = None


def fingerprint(data):
    return store.digest(json.dumps(data, sort_keys=True, ensure_ascii=False, allow_nan=False))


def version(case):
    # Opaque equality token, small enough to round-trip through JSON numbers.
    return int(
        fingerprint([case[k] for k in ("id", "mode", "assignment_version", "selection_version", "state")])[
            :13
        ],
        16,
    )


def project(profile):
    return Changes.model_validate(
        {
            "preferences": {k: profile[k] for k in Preferences.__annotations__ if k in profile},
            "current_selection": profile.get("options"),
            "previous_selection": profile.get("previous_options"),
            "chosen_departure": profile.get("chosen"),
            "pending_questions": {k: profile[k] for k in Questions.__annotations__ if k in profile},
        }
    )


def current_case(db, cfg, case_id):
    case = db.execute(
        f"""
        SELECT c.* FROM cases c WHERE c.id=%s AND ({CASE_NOT_EXPIRED}) FOR UPDATE
    """,
        (case_id, *retention_parameters(cfg)),
    ).fetchone()
    if not case or case["mode"] == "human":
        raise ToolError("Conversation unavailable")
    return case


def read(command):
    from . import ingress, questions, routing

    with store.connect() as db:
        store.require_operational(db)
        cfg = store.config(db)
        case = current_case(db, cfg, command.case_id)
        item = db.execute(
            """
            SELECT * FROM inbox WHERE case_id=%s AND bot IN ('public','web') AND attempt_id=%s
                AND NOT done AND NOT failed AND attempt_until>now() FOR SHARE
        """,
            (case["id"], UUID(command.attempt)),
        ).fetchone()
        if not item or not handoff_mcp.authorize(db, case, item):
            raise ToolError("Conversation access expired")
        token = version(case)
        if command.expected_version is not None and command.expected_version != token:
            raise ToolError("Conversation changed")
        fields = project(case["state"]).model_dump()
        fields["case_mode"] = case["mode"]
        extras = {}
        if "case_mode" in command.sections:
            booking = db.execute(
                """SELECT departure FROM bookings
                WHERE case_id=%s AND status!='cancelled'""",
                (case["id"],),
            ).fetchone()
            extras["booking_confirmed"] = bool(booking)
            if "chosen_departure" in command.sections:
                extras["booking"] = booking
        if item["bot"] == "public":
            for section in ("current_selection", "previous_selection"):
                if section in command.sections and fields[section]:
                    fields[section] = questions.shown_cards(
                        db, {"case_id": case["id"], "telegram": True}, fields[section]
                    )
        if {"pending_questions", "preferences"} <= set(command.sections) and (
            earlier := ingress.deferred_search(db, case)
        ):
            pending = earlier["event"]["deferred_search"]["profile"]
            extras["previous_program"] = earlier["event"]["deferred_search"].get("program_observation")
            extras["provisional"] = project(
                {
                    k: v
                    for k, v in pending.items()
                    if k in Preferences.__annotations__ or k in Questions.__annotations__
                }
            )
        if "conversation" in command.sections:
            channel = "telegram" if item["bot"] == "public" else "web"
            scope, params = routing.message_scope_filter(channel, case["origin_identity"], cfg)
            if "pending_questions" in command.sections:
                extras["unfinished_requests"] = unfinished.backlog(db, case, item, scope, params)
            rows = db.execute(
                f"""
                SELECT m.id,m.author,m.body FROM messages m WHERE m.case_id=%s AND m.public
                AND m.id<=%s AND {scope} ORDER BY m.id DESC LIMIT 10
            """,
                (case["id"], item["event"].get("public_input_id"), *params),
            ).fetchall()
            fields["conversation"] = [routing.visible_message(row, case["lang"]) for row in reversed(rows)]
        return Snapshot.model_validate(
            {
                "context_version": token,
                "selection_version": case["selection_version"],
                "assignment_version": case["assignment_version"],
                **extras,
                **{k: fields[k] for k in command.sections},
            }
        )


def update_command(case, key, turn):
    changes = project(turn["profile"])
    operation: Operation = "preferences"
    if changes.chosen_departure:
        operation = "chosen_departure"
    elif "cards" in turn:
        operation = "selection"
    elif changes.pending_questions:
        operation = "clarification"
    return Update(
        case_id=key.case,
        bot=key.bot,
        sequence=key.sequence,
        operation_id=key.ticket,
        expected_version=version(case),
        operation=operation,
        changes=changes,
    )


def resume(db, case, item):
    from . import programs

    event = item["event"]
    if not event.get("context_stage"):
        return None
    prepared = handoff_mcp.HandoffStage.model_validate(event["context_stage"])
    key = handoff_mcp.HandoffKey(case=case["id"], bot=item["bot"], sequence=item["seq"], ticket=prepared.ticket)
    command = update_command(case, key, prepared.turn)
    if not programs.current_versions(db, prepared.turn) or event.get("context_command") != fingerprint(command.model_dump()) or (
        prepared.query and not knowledge_source_current(db, prepared.query)
    ):
        db.execute(
            """UPDATE inbox SET event=event-'context_stage'-'context_command'
                      WHERE bot=%s AND seq=%s AND attempt_id=%s""",
            (item["bot"], item["seq"], item["attempt_id"]),
        )
        return None
    prepared.attempt = str(item["attempt_id"])
    db.execute(
        """UPDATE inbox SET event=event || %s WHERE bot=%s AND seq=%s AND attempt_id=%s""",
        (Jsonb({"context_stage": prepared.model_dump()}), item["bot"], item["seq"], item["attempt_id"]),
    )
    return command


def knowledge_source_current(db, query):
    from . import knowledge

    return knowledge.current_source(store.config(db), query)


def stage(db, case, item, turn, bump, pending, fragment, delayed):
    key, prepared = handoff_mcp.prepare(case, item, turn, bump, pending, fragment, delayed)
    command = update_command(case, key, turn)
    db.execute(
        "UPDATE inbox SET event=event || %s WHERE bot=%s AND seq=%s AND attempt_id=%s",
        (
            Jsonb({"context_stage": prepared.model_dump(), "context_command": fingerprint(command.model_dump())}),
            key.bot,
            key.sequence,
            item["attempt_id"],
        ),
    )
    return command


def update(command):
    from . import ingress, programs, turn_limits

    with store.connect() as db:
        store.require_operational(db)
        cfg = store.config(db)
        case = current_case(db, cfg, command.case_id)
        item = db.execute(
            """
            SELECT *,attempt_until>now() AS held FROM inbox WHERE bot=%s AND seq=%s AND case_id=%s FOR UPDATE
        """,
            (command.bot, command.sequence, command.case_id),
        ).fetchone()
        if not item or not handoff_mcp.authorize(db, case, item):
            raise ToolError("Conversation access denied")
        event = item["event"]
        if event.get("context_command") != fingerprint(command.model_dump()):
            raise ToolError("Unrecognized context change")
        if item["done"] and "context_receipt" in event:
            return Receipt.model_validate(event["context_receipt"] | {"status": "already_applied"})
        prepared = handoff_mcp.HandoffStage.model_validate(event["context_stage"])
        if (
            item["done"]
            or item["failed"]
            or not item["held"]
            or prepared.attempt != str(item["attempt_id"])
            or prepared.ticket != command.operation_id
            or prepared.turn.get("handoff")
        ):
            raise ToolError("Expired context operation")
        if version(case) != command.expected_version or not programs.current_versions(db, prepared.turn):
            return Receipt(
                status="conflict",
                context_version=version(case),
                selection_version=case["selection_version"],
                changed_fields=[],
                invalidated_results=[],
            )
        if command.changes != project(prepared.turn["profile"]):
            raise ToolError("Prepared changes no longer match")
        before = case["state"]
        query = handoff_mcp.publish(db, cfg, case, item, prepared)
        # Advance even for an identical profile or a provisional search (ABA).
        db.execute(
            """UPDATE cases SET state=state || jsonb_build_object('_context_operation',%s::text)
                      WHERE id=%s""",
            (command.operation_id, case["id"]),
        )
        current = current_case(db, cfg, case["id"])
        after = current["state"]
        changed = sorted(
            k for k in before.keys() | after.keys() if k != "_context_operation" and before.get(k) != after.get(k)
        )
        invalidated = ["availability", "verification"] if ingress.preferences_changed(before, after) else []
        receipt = Receipt(
            status="applied",
            context_version=version(current),
            selection_version=case["selection_version"],
            changed_fields=changed,
            invalidated_results=invalidated,
            knowledge_query=str(query) if query else None,
        )
        db.execute(
            "UPDATE inbox SET event=(event-'context_stage'-'departure_proof') || %s WHERE bot=%s AND seq=%s",
            (Jsonb({"context_receipt": receipt.model_dump()}), command.bot, command.sequence),
        )
        ingress.complete(db, item)
        turn_limits.require_current_write(db, item)
        return receipt


def invoke(cfg, command):
    from . import domain_mcp

    name = "update_case_context" if isinstance(command, Update) else "read_case_context"
    return asyncio.run(
        domain_mcp.call_tool(name, command.model_dump(), {name}, cfg["transport"]["request_timeout_seconds"])
    )


# The guard follows graph nodes and their workers without putting authorization
# credentials into model input or serialized LangGraph state.
_active: ContextVar[tuple[dict, dict] | None] = ContextVar("active_turn", default=None)


@contextmanager
def authorized_reads(case, item):
    token = _active.set((case, item))
    try:
        yield
    finally:
        _active.reset(token)


def active_turn():
    return _active.get()


def check_active():
    from . import ingress

    active = _active.get()
    if active is None:
        return
    original, item = active
    with store.connect() as db:
        store.require_operational(db)
        case = current_case(db, store.config(db), original["id"])
        saved = ingress.held(db, item)
        if (not saved or saved["case_id"] != original["id"] or not handoff_mcp.authorize(db, case, saved)
                or version(case) != version(original)):
            raise ValueError("Conversation authorization or version is obsolete")
