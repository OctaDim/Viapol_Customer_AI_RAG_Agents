"""One counter shared by LangGraph, the model adapters and parallel MCP clients."""

import asyncio
import json
from collections import Counter
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from threading import BoundedSemaphore, Lock
from time import monotonic

from psycopg.types.json import Jsonb
from pydantic import BaseModel

from . import diagnostics, store


class Reached(RuntimeError):
    """No more discretionary work is permitted for this turn."""


WRITES = {"handoff_case", "update_case_context"}
MANDATORY = WRITES | {"read_case_context", "recheck_departure"}


class Budget:
    def __init__(self, cfg, item=None):
        limits = cfg.get("itinerary", {})
        self.started = monotonic()
        timeouts = cfg.get("timeouts", {})
        duration = timeouts.get("dialogue_turn_seconds", 90)
        self.deadline = self.started + duration
        if item and "turn_remaining" in item:
            self.deadline = min(self.deadline, item["turn_remaining"] + item["started_at"])
        self.write_reserve = min(5.0, duration / 10)
        self.data_duration = timeouts.get("dialogue_data_seconds", 40)
        self.data_deadline: float | None = None
        self.item = item
        previous = item["event"].get("dialogue_usage", {}) if item else {}
        self.used = {"reads": previous.get("reads", 0), "models": previous.get("models", 0)}
        self.maximum = limits.get("dialogue_mcp_calls", 12)
        self.model_refused = False
        self.privacy_blocked = False
        self.models = limits.get("dialogue_model_calls", 4)
        self.parallel = limits.get("dialogue_parallel_reads", 4)
        self.repeats = limits.get("dialogue_repeats", 1)
        self.slots = BoundedSemaphore(self.parallel)
        self.lock = Lock()
        self.mandatory: set[str] = set()
        self.proposed: Counter = Counter()
        self.observed: set[str] = set()
        self.booking = bool(item and item["work_text"].startswith(("pick:", "/fare accept ")))

    def remaining_seconds(self, reserve=0.0) -> float:
        return max(0.0, self.deadline - monotonic() - reserve)

    def work_seconds(self, reserve=0.0) -> float:
        return self.remaining_seconds(self.write_reserve + reserve)

    def data_seconds(self) -> float:
        with self.lock:
            if self.data_deadline is None:
                self.data_deadline = monotonic() + self.data_duration
            seconds = min(self.work_seconds(), self.data_deadline - monotonic())
        if seconds <= 0:
            self.stop("deadline" if not self.remaining_seconds() else "insufficient_time")
        return seconds

    @property
    def remaining_calls(self):
        return max(0, self.maximum - self.used["reads"] - len(self.mandatory))

    @property
    def remaining_models(self):
        return max(0, self.models - self.used["models"])

    def debit(self, field):
        self.used[field] += 1
        if self.item is None:
            return
        # A renewed lease must still authorize
        # its own context read, departure verification and idempotent write.
        with store.connect() as db:
            updated = db.execute("""
                UPDATE inbox SET event=jsonb_set(event,'{dialogue_usage}',%s)
                WHERE bot=%s AND seq=%s AND attempt_id=%s AND attempt_until>now() AND NOT done
            """, (Jsonb(self.used), self.item["bot"], self.item["seq"], self.item["attempt_id"]))
            if not updated.rowcount:
                raise ValueError("Inactive turn")

    def stop(self, reason):
        diagnostics.record("graph", "", monotonic(), reason, kind="action")
        raise Reached(reason)

    def tool(self, name):
        if self.remaining_seconds() <= 0:
            self.stop("deadline")
        with self.lock:
            if name in MANDATORY:
                if name in self.mandatory or (name in WRITES and self.mandatory & WRITES):
                    self.stop("repeat_limit")
                self.mandatory.add(name)
                return
            reserve = 1 + int(self.booking and "recheck_departure" not in self.mandatory)
            if self.remaining_calls <= reserve:
                self.stop("tool_limit")
            self.debit("reads")

    def model(self):
        with self.lock:
            if self.privacy_blocked:
                return False
            if not self.remaining_models:
                diagnostics.record("graph", "", monotonic(), "model_limit", kind="action")
                self.model_refused = True
                return False
            self.debit("models")
            return True

    def proposals(self, tasks):
        # Identifiers are supplied by a model. Renaming the same proposal
        # without receiving new evidence cannot reset the repetition count.
        for task in tasks:
            key = (task.tool, json.dumps(task.arguments, sort_keys=True))
            self.proposed[key] += 1
            if self.proposed[key] > self.repeats + 1:
                self.stop("repeat_limit")

    def progress(self, value):
        if isinstance(value, BaseModel):
            value = value.model_dump(mode="json")
        if not value or not isinstance(value, (dict, list)):
            return
        fingerprint = store.digest(json.dumps(value, sort_keys=True))
        if fingerprint not in self.observed:
            self.observed.add(fingerprint)
            self.proposed.clear()


def begin_attempt(db, saved, cfg):
    # Use database time across services. The monotonic clock remains local.
    saved["started_at"] = monotonic()
    seconds = cfg["timeouts"]["dialogue_turn_seconds"]
    current = db.execute("""
        SELECT (event->>'dialogue_deadline')::double precision - extract(epoch FROM clock_timestamp()) AS left
        FROM inbox WHERE bot=%s AND seq=%s
    """, (saved["bot"], saved["seq"])).fetchone()["left"]
    if current is not None and current > 0:
        saved["turn_remaining"] = current
        return
    # Recovery after an outage must repeat the read and recheck, never
    # resurrect a staged answer with a fresh deadline.
    if current is not None:
        for name in ("context_stage", "context_command", "staff_handoff", "departure_proof"):
            saved["event"].pop(name, None)
    db.execute("""
        UPDATE inbox SET event=(event - CASE WHEN %s THEN
            ARRAY['context_stage','context_command','staff_handoff','departure_proof']
            ELSE ARRAY[]::text[] END)
            || jsonb_build_object('dialogue_deadline',extract(epoch FROM clock_timestamp()) + %s)
        WHERE bot=%s AND seq=%s AND attempt_id=%s
    """, (current is not None, seconds, saved["bot"], saved["seq"], saved["attempt_id"]))
    saved["turn_remaining"] = seconds


def require_current_write(db, item):
    if db.execute("""
        SELECT FROM inbox WHERE bot=%s AND seq=%s AND (
            NOT event ? 'dialogue_deadline'
            OR (event->>'dialogue_deadline')::double precision > extract(epoch FROM clock_timestamp()))
    """, (item["bot"], item["seq"])).fetchone() is None:
        raise Reached()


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
    budget.tool(name)
    if name in WRITES:
        async with bounded(budget.remaining_seconds()):
            yield
        return
    # R80 keeps its own background request beyond the interactive wait.
    if name == "search_knowledge":
        seconds = budget.remaining_seconds()
    elif name == "read_case_context":
        seconds = budget.work_seconds()
    else:
        seconds = budget.data_seconds()
    async with bounded(seconds):
        # A cancelled to_thread(acquire) can take a slot after its caller has gone.
        while not budget.slots.acquire(blocking=False):
            await asyncio.sleep(0.01)
        try:
            yield
        finally:
            budget.slots.release()


def invoke(call, settings, role, instruction, content):
    budget = active.get()
    if role in {"primary", "fallback"} and budget and not budget.model():
        return None
    return call(settings, role, instruction, content)
