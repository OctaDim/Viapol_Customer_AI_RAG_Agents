"""One counter shared by LangGraph, the model adapters and parallel MCP clients."""

import asyncio
import json
from collections import Counter
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from threading import BoundedSemaphore, Lock
from time import monotonic

from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict, Field, NonNegativeInt, PositiveInt

from . import diagnostics, store


class Reached(RuntimeError):
    """No more discretionary work is permitted for this turn."""


WRITES = {"handoff_case", "update_case_context"}
MANDATORY = WRITES | {"read_case_context", "recheck_departure"}


class TurnLimits(BaseModel):
    """Freeze only processing parameters, never permissions or provider credentials."""

    model_config = ConfigDict(strict=True, extra="forbid")
    dialogue_model_calls: PositiveInt = Field(le=16)
    dialogue_mcp_calls: PositiveInt = Field(ge=3, le=12)
    dialogue_parallel_reads: PositiveInt = Field(le=4)
    dialogue_repeats: NonNegativeInt = Field(le=1)
    dialogue_repairs: NonNegativeInt = Field(le=3)
    dialogue_turn_seconds: PositiveInt = Field(le=360)
    dialogue_data_seconds: PositiveInt = Field(le=60)
    dialogue_save_seconds: PositiveInt = Field(le=60)
    dialogue_progress_seconds: PositiveInt = Field(le=15)
    dialogue_detail_seconds: PositiveInt = Field(le=30)
    dialogue_wait_seconds: PositiveInt = Field(le=60)
    dialogue_finish_seconds: PositiveInt = Field(le=240)
    llm_primary_seconds: PositiveInt = Field(le=60)
    llm_fallback_seconds: PositiveInt = Field(le=60)
    llm_privacy_controller_seconds: PositiveInt = Field(le=60)
    viapol_website_seconds: PositiveInt = Field(le=10)

    @staticmethod
    def section(key):
        return "timeouts" if key.endswith("_seconds") else "itinerary"

    @classmethod
    def capture(cls, cfg):
        values = {key: cfg[cls.section(key)][key] for key in cls.model_fields}
        # Earlier releases accepted larger values. Keep the administrator's
        # original settings in PostgreSQL, but enforce current hard ceilings.
        for key, value in values.items():
            if type(value) is int:
                values[key] = min(value, CEILINGS[key])
        return cls.model_validate(values)


CEILINGS = {key: spec["maximum"] for key, spec in TurnLimits.model_json_schema()["properties"].items()}


def capped(values, name):
    maximum = CEILINGS[name]
    return min(maximum, values.get(name, maximum))


class Usage(BaseModel):
    """Server-owned counters, no model output, arguments or tourist text."""

    model_config = ConfigDict(extra="forbid", strict=True)
    models: NonNegativeInt = 0
    reads: NonNegativeInt = 0
    proposed: dict[str, NonNegativeInt] = Field(default_factory=dict)
    repairs: dict[str, NonNegativeInt] = Field(default_factory=dict)
    evidence: list[str] = Field(default_factory=list)
    blocked: bool = False


def save_reserve(timeouts):
    duration = capped(timeouts, "dialogue_turn_seconds")
    reserve = capped(timeouts, "dialogue_save_seconds")
    # Keep partial/legacy configurations with short turns usable.
    if "dialogue_save_seconds" not in timeouts and duration < CEILINGS["dialogue_turn_seconds"]:
        reserve = min(reserve, 5)
    return min(reserve, duration / 10) if duration < 6 or reserve >= duration else reserve


class Budget:
    def __init__(self, cfg, item=None):
        limits = cfg.get("itinerary", {})
        self.semantic_rejected = False
        self.started = monotonic()
        timeouts = cfg.get("timeouts", {})
        duration = capped(timeouts, "dialogue_turn_seconds")
        self.deadline = self.started + duration
        if item and "turn_remaining" in item:
            self.deadline = min(self.deadline, item["turn_remaining"] + item["started_at"])
        self.write_reserve = save_reserve(timeouts)
        self.turn_start = self.deadline - duration
        self.save_at = self.deadline - self.write_reserve
        self.finish_at = min(self.save_at, self.turn_start + capped(timeouts, "dialogue_finish_seconds"))
        self.data_duration = capped(timeouts, "dialogue_data_seconds")
        self.data_deadline: float | None = None
        self.item = item
        previous = item["event"].get("dialogue_usage", {}) if item else {}
        usage = Usage.model_validate(previous)
        if item and item.get("data_remaining") is not None:
            self.data_deadline = item["started_at"] + item["data_remaining"]
        self.used = {"reads": usage.reads, "models": usage.models}
        self.maximum = capped(limits, "dialogue_mcp_calls")
        self.model_refused = False
        self.privacy_blocked = usage.blocked
        history = diagnostics.History.model_validate(item["event"].get("diagnostics", {}) if item else {})
        self.both_failed = any(step.result == "both_failed" for attempt in history.attempts for step in attempt.steps)
        self.approved_fragments: set[str] = set()
        self.models = capped(limits, "dialogue_model_calls")
        self.parallel = capped(limits, "dialogue_parallel_reads")
        self.repeats = capped(limits, "dialogue_repeats")
        self.max_repairs = capped(limits, "dialogue_repairs")
        self.repairs = Counter(usage.repairs)
        self.slots = BoundedSemaphore(self.parallel)
        self.lock = Lock()
        self.mandatory: set[str] = set()
        self.proposed = Counter(usage.proposed)
        self.observed = set(usage.evidence)
        self.booking = bool(item and item["work_text"].startswith(("pick:", "/fare accept ")))

    def remaining_seconds(self, reserve=0.0) -> float:
        return max(0.0, self.deadline - monotonic() - reserve)

    def work_seconds(self, reserve=0.0) -> float:
        return self.remaining_seconds(self.write_reserve + reserve)

    def main_seconds(self):
        return max(0.0, self.finish_at - monotonic())

    @property
    def finishing(self):
        return monotonic() >= self.finish_at

    def data_seconds(self, *, mandatory=False) -> float:
        boundary = self.save_at if mandatory else self.finish_at
        if boundary <= monotonic():
            self.stop("deadline" if not self.remaining_seconds() else "insufficient_time")
        with self.lock:
            if self.data_deadline is None:
                self.data_deadline = monotonic() + self.data_duration
                if self.item:
                    def start_data(db):
                        return db.execute("""
                            UPDATE inbox SET event=event || jsonb_build_object('dialogue_data_deadline',
                                extract(epoch FROM clock_timestamp()) + %s)
                            WHERE bot=%s AND seq=%s AND attempt_id=%s AND attempt_until>clock_timestamp()
                                AND NOT done AND NOT event ? 'dialogue_data_deadline'
                        """, (max(0.0, self.data_deadline - monotonic()), self.item["bot"],
                              self.item["seq"], self.item["attempt_id"]))
                    if not diagnostics.write_progress(start_data).rowcount:
                        raise ValueError("Inactive data phase")
            seconds = min(boundary, self.data_deadline) - monotonic()
        if seconds <= 0:
            self.stop("deadline" if not self.remaining_seconds() else "insufficient_time")
        return seconds

    @property
    def remaining_calls(self):
        return max(0, self.maximum - self.used["reads"])

    @property
    def remaining_models(self):
        return max(0, self.models - self.used["models"])

    def debit(self, field):
        self.used[field] += 1
        self.persist()

    def persist(self):
        if self.item is None:
            return
        usage = Usage(**self.used, proposed=dict(self.proposed), repairs=dict(self.repairs),
                      evidence=sorted(self.observed), blocked=self.privacy_blocked)
        updated = diagnostics.write_progress(lambda db: db.execute("""
                UPDATE inbox SET event=jsonb_set(event,'{dialogue_usage}',%s)
                WHERE bot=%s AND seq=%s AND attempt_id=%s AND attempt_until>clock_timestamp() AND NOT done
            """, (Jsonb(usage.model_dump()), self.item["bot"], self.item["seq"], self.item["attempt_id"])))
        if not updated.rowcount:
            raise ValueError("Inactive turn")

    def stop(self, reason):
        diagnostics.record("graph", "", monotonic(), reason, kind="action")
        raise Reached(reason)

    def tool(self, name):
        with self.lock:
            if not self.remaining_seconds():
                self.stop("deadline")
            if (name not in MANDATORY and self.finishing) or (name not in WRITES and not self.work_seconds()):
                self.stop("insufficient_time")
            if self.privacy_blocked and name != "read_case_context" and name not in WRITES:
                self.stop("controller_refused")
            if not self.remaining_calls:
                self.stop("tool_limit")
            if name in MANDATORY:
                if name in self.mandatory or (name in WRITES and self.mandatory & WRITES):
                    self.stop("repeat_limit")
                self.mandatory.add(name)
                self.debit("reads")
                return
            reserve = 1 + int(self.booking and "recheck_departure" not in self.mandatory)
            if self.remaining_calls <= reserve:
                self.stop("tool_limit")
            self.debit("reads")

    def block_privacy(self):
        with self.lock:
            self.privacy_blocked = True
            self.persist()

    def model(self, reserve=0):
        with self.lock:
            if self.privacy_blocked or self.both_failed:
                return False
            if not self.work_seconds() or (optional.get() and self.finishing):
                result = "deadline" if not self.remaining_seconds() else "insufficient_time"
                diagnostics.record("graph", "", monotonic(), result, kind="action")
                self.model_refused = True
                return False
            if self.remaining_models <= reserve:
                diagnostics.record("graph", "", monotonic(), "model_limit", kind="action")
                self.model_refused = True
                return False
            self.debit("models")
            return True

    def repair(self, step, reason, *, proposal=None):
        with self.lock:
            key = store.digest(step)
            repeated = store.digest(json.dumps([step, proposal if proposal is not None else reason], sort_keys=True))
            if self.repairs[key] >= self.max_repairs:
                result = "repair_limit"
            elif self.proposed[repeated] or (proposal is None and not self.repeats):
                result = "repeat_limit"
            else:
                self.repairs[key] += 1
                self.proposed[repeated] += 1
                self.persist()
                return True
        diagnostics.record("graph", "", monotonic(), result, kind="action")
        return False

    def proposals(self, tasks):
        tasks = list(tasks)
        if not tasks:
            return []
        blocked = set()
        keyed = {task.id: store.digest(json.dumps([task.tool, task.arguments], sort_keys=True)) for task in tasks}
        with self.lock:
            for task in tasks:
                key = keyed[task.id]
                if self.proposed[key] > self.repeats:
                    blocked.add(key)
                else:
                    self.proposed[key] += 1
            self.persist()
        if not blocked:
            return tasks
        skipped = {ident for ident, key in keyed.items() if key in blocked}
        while downstream := {t.id for t in tasks if t.id not in skipped and skipped.intersection(t.depends_on)}:
            skipped.update(downstream)
        remaining = [t for t in tasks if t.id not in skipped]
        if not remaining:
            self.stop("repeat_limit")
        diagnostics.record("graph", "", monotonic(), "repeat_limit", kind="action")
        return remaining

    def progress(self, value):
        if isinstance(value, BaseModel):
            value = value.model_dump(mode="json")
        if not value or not isinstance(value, (dict, list)):
            return
        if isinstance(value, dict):
            value = {k: v for k, v in value.items() if k != "checked_at"}
            if not value:
                return
        fingerprint = store.digest(json.dumps(value, sort_keys=True))
        with self.lock:
            if fingerprint not in self.observed:
                self.observed.add(fingerprint)
                self.proposed.clear()
                self.persist()


def begin_attempt(db, saved, cfg):
    saved["started_at"] = monotonic()
    if "dialogue_limits" in saved["event"]:
        limits = TurnLimits.model_validate(saved["event"]["dialogue_limits"])
    else:
        limits = TurnLimits.capture(cfg)
    for key, value in limits.model_dump().items():
        cfg[limits.section(key)][key] = value
    seconds = limits.dialogue_turn_seconds
    row = db.execute("""
        UPDATE inbox SET event=jsonb_set(CASE WHEN event ? 'dialogue_deadline' THEN event ELSE
            event || jsonb_build_object('dialogue_deadline',extract(epoch FROM clock_timestamp()) + %s) END,
            '{dialogue_limits}',%s)
        WHERE bot=%s AND seq=%s AND attempt_id=%s AND NOT done
        RETURNING (event->>'dialogue_deadline')::double precision - extract(epoch FROM clock_timestamp()) AS left,
            (event->>'dialogue_data_deadline')::double precision - extract(epoch FROM clock_timestamp()) AS data_left
    """, (seconds, Jsonb(limits.model_dump()), saved["bot"], saved["seq"], saved["attempt_id"])).fetchone()
    if not row:
        raise ValueError("Inactive turn")
    saved["turn_remaining"] = max(0.0, row["left"])
    saved["data_remaining"] = row["data_left"]
    if row["left"] <= 0:
        stale = ["context_stage", "context_command", "staff_handoff", "departure_proof"]
        for name in stale:
            saved["event"].pop(name, None)
        db.execute("UPDATE inbox SET event=event-%s::text[] WHERE bot=%s AND seq=%s AND attempt_id=%s",
                   (stale, saved["bot"], saved["seq"], saved["attempt_id"]))


def require_current_write(db, item):
    if db.execute("""
        SELECT FROM inbox WHERE bot=%s AND seq=%s AND (
            NOT event ? 'dialogue_deadline'
            OR (event->>'dialogue_deadline')::double precision > extract(epoch FROM clock_timestamp()))
    """, (item["bot"], item["seq"])).fetchone() is None:
        raise Reached()


optional: ContextVar[bool] = ContextVar("optional_dialogue_work", default=False)


@contextmanager
def discretionary():
    token = optional.set(True)
    try:
        yield
    finally:
        optional.reset(token)


active: ContextVar[Budget | None] = ContextVar("dialogue_budget", default=None)


@contextmanager
def scope(cfg, item=None):
    budget = Budget(cfg, item)
    token = active.set(budget)
    try:
        yield budget
    finally:
        active.reset(token)


@asynccontextmanager
async def bounded(seconds):
    if seconds <= 0:
        raise Reached()
    end = monotonic() + seconds
    timer = asyncio.timeout(seconds)
    try:
        async with timer:
            yield
    except TimeoutError:
        if not timer.expired():
            raise
        raise Reached() from None
    if timer.expired() or monotonic() >= end:
        raise Reached()


@asynccontextmanager
async def operation(name):
    budget = active.get()
    if not budget:
        yield
        return
    if name in WRITES:
        async with bounded(budget.remaining_seconds()):
            await asyncio.to_thread(budget.tool, name)
            yield
        return
    # R80 keeps its own background request beyond the interactive wait.
    if name == "search_knowledge":
        seconds = budget.remaining_seconds()
    elif name == "read_case_context":
        seconds = budget.work_seconds()
    else:
        seconds = await asyncio.to_thread(budget.data_seconds, mandatory=name in MANDATORY)
    async with bounded(seconds):
        # A cancelled to_thread(acquire) can take a slot after its caller has gone.
        while not budget.slots.acquire(blocking=False):
            await asyncio.sleep(0.01)
        try:
            await asyncio.to_thread(budget.tool, name)
            yield
        finally:
            budget.slots.release()


def invoke(call, settings, role, instruction, content, *, reserve=0):
    budget = active.get()
    if role in {"primary", "fallback"} and budget and not budget.model(reserve):
        return None
    return call(settings, role, instruction, content)


@dataclass(frozen=True)
class Failure:
    reason: str

    def __bool__(self):
        return False


@dataclass
class Candidate:
    role: str
    text: str
    rejection: str | None = None
    feedback: dict | None = None
    revised_input: str | None = None


TECHNICAL = {"timeout", "network_error", "provider_unavailable", "rate_limit"}


def candidates(call, settings, stage, instruction, content, *, reserve=0, check=None):
    """Switch providers only on a technical failure. Corrections reuse approved input."""
    budget = active.get() or Budget(settings)
    step = store.digest(instruction + content)
    request = content
    role = "primary"
    while True:
        if stage == "intent" and budget.finishing:
            return
        if check:
            check()
        if not budget.model(reserve):
            return
        feedback = None
        result = call(settings, role, instruction, request)
        if isinstance(result, Failure) and result.reason in TECHNICAL:
            if role == "primary":
                role = "fallback"
                continue
            budget.both_failed = True
            diagnostics.record(stage, "", monotonic(), "both_failed", kind="action")
            return
        if isinstance(result, Failure) and result.reason in {"invalid_json", "schema_rejected"}:
            reason = result.reason
            result = ""
        elif result:
            candidate = Candidate(role, result)
            yield candidate
            reason = candidate.rejection
            feedback = candidate.feedback
            if candidate.revised_input is not None:
                content = candidate.revised_input
        else:
            return
        if not reason or budget.privacy_blocked:
            return
        if not budget.repair(step, reason, proposal=result):
            return
        if budget.remaining_models <= reserve:
            diagnostics.record("graph", "", monotonic(), "model_limit", kind="action")
            budget.model_refused = True
            return
        diagnostics.record(stage, "", monotonic(), "repair", kind="action")
        payload = json.loads(content)
        if not isinstance(payload, dict):
            payload = {"fragments": payload}
        request = json.dumps(payload | {"correction": feedback or reason}, ensure_ascii=False)
        role = "primary"
