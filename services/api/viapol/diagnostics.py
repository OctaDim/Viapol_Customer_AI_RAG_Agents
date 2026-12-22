"""Case-scoped processing history. Only the five public event fields may be logged."""

import logging
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from math import ceil
from time import monotonic
from typing import Literal, get_args

from psycopg.errors import QueryCanceled
from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict, Field, PositiveInt, ValidationError

from . import store

_log = logging.getLogger("viapol.models")
_log.setLevel(logging.INFO)
if not _log.hasHandlers():
    _log.addHandler(logging.StreamHandler())

Model = Literal["", "configured", "nvidia/nemotron-3.5-super-vl:free",
                "nvidia/nemotron-3.5-lightning:free", "gpt-6.3-astra", "gpt-6.2-sol", "gpt-6-luna"]
Role = Literal["primary", "fallback", "controller"]
Stage = Literal["intent", "controller", "question", "semantic", "public_reply", "reply", "graph",
                "privacy", "delivery", "publication", "queue", "read_case_context", "update_case_context",
                "read_comparison", "read_facts", "search_knowledge", "read_catalog", "read_program",
                "refresh_programs", "probe_knowledge", "recheck_departure", "handoff_case"]
Result = Literal[
    "success", "received", "fallback", "unconfigured", "cancelled", "approved", "controller_refused",
    "invalid_output", "timeout", "rate_limit", "provider_unavailable", "provider_rejected", "invalid_json", "network_error",
    "schema_rejected", "business_rejected", "tool_rejected", "question_rejected", "missing_field",
    "extra_field", "wrong_type", "invalid_value", "question_repeated", "known_parameter", "no_novelty",
    "unnecessary_question", "local_failure", "controller_timeout", "mandatory_conflict", "unconfirmed",
    "source_conflict", "unsupported_claim", "incomplete_answer", "promise", "lost_condition",
    "altered_meaning", "omitted_need", "unsafe_wording", "wrong_language", "ambiguous_polarity",
    "unsupported_change", "wrong_program", "wrong_subject", "model_limit", "tool_limit", "repair_limit", "repeat_limit",
    "deadline", "insufficient_time", "limit_reached", "both_failed", "dependency_rejected",
    "argument_rejected", "unknown", "retry", "exhausted", "recalculate", "repair", "delivered",
    "delivery_failed", "answered", "unavailable", "deferred", "forwarded", "stopped", "combined",
]


class Strict(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", allow_inf_nan=False, hide_input_in_errors=True)


class ModelEvent(Strict):
    time: datetime
    stage: Stage
    model: Model
    duration_seconds: float = Field(ge=0)
    result: Result


class Step(Strict):
    kind: Literal["call", "check", "action", "tool", "delivery"]
    stage: Stage
    result: Result
    role: Role | None = None
    model: Model = ""
    settings_revision: int | None = Field(default=None, ge=0)
    model_id: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    duration: float = Field(ge=0)
    remaining: float | None = Field(default=None, ge=0)
    started: float = Field(ge=0)


class Attempt(Strict):
    started: float = Field(ge=0)
    steps: list[Step] = Field(default_factory=list)


class Delivery(Step):
    kind: Literal["delivery"] = "delivery"
    stage: Literal["delivery"] = "delivery"
    message: PositiveInt
    command: PositiveInt


class Publication(Strict):
    language: Literal["ru", "en"] | None = None
    substantive: bool | None = None
    cards: list[PositiveInt] = Field(default_factory=list)
    successor: PositiveInt | None = None
    result: Literal["answered", "unavailable", "deferred", "forwarded", "stopped", "combined"]
    message: PositiveInt | None = None
    time: float = Field(ge=0)
    source: Literal["api", "primary", "fallback", "unknown"] = "api"


class History(Strict):
    attempts: list[Attempt] = Field(default_factory=list)
    publication: Publication | None = None
    deliveries: list[Delivery] = Field(default_factory=list)


class Detail(History):
    inputs: list[PositiveInt]


_current: ContextVar[dict | None] = ContextVar("processing_event", default=None)


@contextmanager
def processing(item, revision=None):
    token = _current.set(item | {"settings_revision": revision})
    try:
        yield
    finally:
        _current.reset(token)


def now():
    return datetime.now(UTC).timestamp()


def begin(db, item):
    if item["bot"] not in ("web", "public") or not item["case_id"]:
        return
    history = History.model_validate(item["event"].get("diagnostics", {}))
    history.attempts.append(Attempt(started=now()))
    db.execute("UPDATE inbox SET event=jsonb_set(event,'{diagnostics}',%s) WHERE bot=%s AND seq=%s",
               (Jsonb(history.model_dump(exclude_none=True)), item["bot"], item["seq"]))


def safe_name(model):
    return model if model in get_args(Model) else "configured"


def log(stage, model, duration, result):
    event = ModelEvent(time=datetime.now(UTC), stage=stage, model=safe_name(model),
                       duration_seconds=duration, result=result)
    _log.info(event.model_dump_json())


def available():
    from .turn_limits import active

    budget = active.get()
    return budget.remaining_seconds() if budget else None


@contextmanager
def diagnostic_connection():
    remaining = available()
    timeout = 2.0 if remaining is None else min(2.0, remaining)
    with store.connect(connect_timeout=max(1, ceil(timeout))) as db:
        left = available()
        milliseconds = max(1, int(1000 * (timeout if left is None else min(timeout, left))))
        db.execute("SELECT set_config('statement_timeout',%s,true)", (str(milliseconds),))
        yield db


def write_progress(write):
    # PostgreSQL confirms cancellation before the transaction rolls back.
    # Retry that small transaction once, never the external operation or a
    # commit with an uncertain outcome (for example, a broken connection).
    try:
        with diagnostic_connection() as db:
            return write(db)
    except QueryCanceled:
        left = available()
        if left is not None and left <= 0:
            raise
    with diagnostic_connection() as db:
        return write(db)


def current_step(db, item, phases):
    return db.execute("""
        SELECT event#>>'{diagnostics,attempts,-1,steps,-1,stage}' AS stage
        FROM inbox WHERE bot=%s AND seq=%s AND attempt_id=%s
            AND phase=ANY(%s) AND NOT done
    """, (item["bot"], item["seq"], item["attempt_id"], list(phases))).fetchone()


def identity(model):
    return store.digest(model) if model and safe_name(model) == "configured" else None


def append(db, item, step):
    # The row lock orders parallel tasks.
    row = db.execute("""
        UPDATE inbox SET event=jsonb_set(event,'{diagnostics,attempts,-1,steps}',
            (event#>'{diagnostics,attempts,-1,steps}') || %s)
        WHERE bot=%s AND seq=%s AND attempt_id=%s AND NOT done
            AND event#>'{diagnostics,attempts,-1,steps}' IS NOT NULL
        RETURNING jsonb_array_length(event#>'{diagnostics,attempts}')-1 AS attempt,
                  jsonb_array_length(event#>'{diagnostics,attempts,-1,steps}')-1 AS step
    """, (Jsonb([step.model_dump(exclude_none=True)]), item["bot"], item["seq"], item["attempt_id"])).fetchone()
    return row


def record(stage, model, started, result, *, kind="check", role=None):
    duration = max(0.0, monotonic() - started)
    log(stage, model, duration, result)
    if item := _current.get():
        step = Step(kind=kind, stage=stage, result=result, role=role, model=safe_name(model), model_id=identity(model),
                    settings_revision=item["settings_revision"] if role else None, duration=duration, remaining=available(), started=now() - duration)
        write_progress(lambda db: append(db, item, step))


class Operation:
    """Reserve the exact slot before external I/O, including calls interrupted by a restart."""

    def __init__(self, stage, *, role=None, model=""):
        self.item = _current.get()
        self.step = Step(kind="call" if role else "tool", stage=stage, role=role,
                         model=safe_name(model), model_id=identity(model), started=now(), remaining=available(),
                         settings_revision=self.item["settings_revision"] if role and self.item else None,
                         duration=0, result="unknown")
        self.slot = None
        if self.item:
            self.slot = write_progress(lambda db: append(db, self.item, self.step))
        self.started = monotonic()

    def finish(self, result):
        duration = monotonic() - self.started
        log(self.step.stage, self.step.model, duration, result)
        if self.item and self.slot:
            # A writing MCP operation commits publication before returning its receipt.
            path = ["diagnostics", "attempts", str(self.slot["attempt"]), "steps", str(self.slot["step"])]
            update = Step.model_validate(self.step.model_dump() | {"duration": duration, "result": result})
            write_progress(lambda db: db.execute("""
                    UPDATE inbox SET event=jsonb_set(event,%s,%s,false)
                    WHERE bot=%s AND seq=%s AND case_id=%s AND event#>%s=%s
                """, (path, Jsonb(update.model_dump(exclude_none=True)), self.item["bot"], self.item["seq"],
                      self.item["case_id"], path, Jsonb(self.step.model_dump(exclude_none=True)))))


def action(db, item, result):
    if item["bot"] != "staff" and item["case_id"]:
        append(db, item, Step(kind="action", stage="queue", started=now(), result=result, duration=0))


def publication(db, item, result, message=None, source="api", *, cards=None, successor=None, substantive=None, language=None):
    if item["bot"] == "staff":
        return
    value = Publication(result=result, message=message, language=language, source=source, time=now(), substantive=substantive,
                        cards=cards or [], successor=successor)
    db.execute("""
        UPDATE inbox SET event=jsonb_set(event,'{diagnostics,publication}',%s)
        WHERE bot=%s AND seq=%s AND event ? 'diagnostics'
          AND (event#>'{diagnostics,publication}' IS NULL
               OR event#>>'{diagnostics,publication,result}'='deferred')
    """, (Jsonb(value.model_dump(exclude_none=True)), item["bot"], item["seq"]))


def publish(db, item, turn, message):
    from . import unfinished

    unfinished.finish(db, item, turn, message)
    failed = turn.get("unavailable") or turn.get("intent") == "model_unavailable"
    question = turn.get("profile", {}).get("pending_clarification", {}).get("question")
    substantive = not failed and turn.get("substantive", turn.get("primary_answer", True)) and (
        bool(turn.get("cards")) or (turn.get("reply") != question and not turn.get("handoff"))
    )
    publication(db, item, "unavailable" if failed else "answered", message,
                "api" if failed else turn.get("reply_source", "api"), cards=turn.get("published_cards"),
                substantive=substantive, language=turn.get("lang"))


def delivery(db, cmd, result):
    if cmd["bot"] != "public" or not cmd["public_message"]:
        return
    step = Delivery(message=cmd["public_message"], command=cmd["id"], started=now(), result=result, duration=0)
    db.execute("""
        UPDATE inbox SET event=jsonb_set(event,'{diagnostics,deliveries}',
            (event#>'{diagnostics,deliveries}') || %s)
        WHERE case_id=%s AND bot='public' AND (event#>>'{diagnostics,publication,message}'=%s
            OR event#>'{diagnostics,publication,cards}' @> %s)
    """, (Jsonb([step.model_dump(exclude_none=True)]), cmd["case_id"], str(cmd["public_message"]),
          Jsonb([cmd["public_message"]])))


def details(db, case_id):
    rows = db.execute("""
        SELECT event->'diagnostics' AS history, event->'public_input_id' AS input, turn_parts
        FROM inbox WHERE case_id=%s AND bot IN ('public','web') AND event ? 'diagnostics'
        ORDER BY created_at,seq
    """, (case_id,))
    messages = {row["id"]: row["author"] for row in db.execute(
        "SELECT id,author FROM messages WHERE case_id=%s AND author IN ('tourist','ai','system')", (case_id,)
    )}
    for row in rows:
        inputs = [part["message_id"] for part in row["turn_parts"] or [] if isinstance(part, dict)
                  and part.get("message_id")]
        history = History.model_validate(row["history"])
        detail = Detail.model_validate(history.model_dump() | {"inputs": inputs or [row["input"]]})
        if any(messages.get(ident) != "tourist" for ident in detail.inputs):
            raise ValueError("Invalid diagnostic input reference")
        outputs = set()
        if published := detail.publication:
            if published.result == "combined":
                if messages.get(published.successor) != "tourist" or published.successor in detail.inputs:
                    raise ValueError("Invalid diagnostic successor")
            elif published.result == "stopped" and published.message is not None:
                if messages.get(published.message) != "system" or published.cards:
                    raise ValueError("Invalid diagnostic publication reference")
                outputs = {published.message}
            elif published.result in ("answered", "unavailable"):
                outputs = {published.message, *published.cards}
                if any(messages.get(ident) != "ai" for ident in outputs):
                    raise ValueError("Invalid diagnostic publication reference")
        if any(event.message not in outputs for event in detail.deliveries):
            raise ValueError("Invalid diagnostic delivery reference")
        yield detail


def schema_feedback(issue, schema, output):
    path = issue["loc"]
    if not path or path[0] not in schema.model_fields:
        return
    field = path[0]
    document = schema.model_json_schema()
    definition = document["properties"][field]
    # Never reuse provider-supplied keys or rejected values as instructions.
    # Only descend through known schema fields and real array positions.
    for part in path[1:]:
        if "$ref" in definition:
            definition = document.get("$defs", {}).get(definition["$ref"].removeprefix("#/$defs/"), {})
        if type(part) is int and part >= 0 and "items" in definition:
            definition = definition["items"]
            field += f"[{part}]"
        elif part in definition.get("properties", {}):
            definition = definition["properties"][part]
            field += f".{part}"
        else:
            return
    types = {item.get("type") for item in definition.get("anyOf", [definition])} - {None, "null"}
    if len(types) == 1:
        output.update(reason=_schema_code(issue["type"]), field=field, expected=types.pop())
        if len(path) > 1:
            for key in ("enum", "minimum", "exclusiveMinimum", "maximum", "maxLength"):
                if key in definition:
                    output[key] = definition[key]


def schema_reason(error: ValidationError, schema=None, feedback=None):
    issue = error.errors(include_url=False, include_context=False, include_input=False)[0]
    if schema and feedback is not None:
        schema_feedback(issue, schema, feedback)
    return _schema_code(issue["type"])


def _schema_code(code):
    if code == "json_invalid":
        return "invalid_json"
    if code == "missing":
        return "missing_field"
    if code == "extra_forbidden":
        return "extra_field"
    if code.endswith("_type"):
        return "wrong_type"
    return "invalid_value"
