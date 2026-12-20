"""One counter shared by LangGraph, the model adapters and parallel MCP clients."""

import asyncio
import json
from collections import Counter
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from threading import BoundedSemaphore, Lock

from psycopg.types.json import Jsonb
from pydantic import BaseModel

from . import store


class Reached(RuntimeError):
    """No more discretionary work is permitted for this turn."""


WRITES = {"handoff_case", "update_case_context"}
MANDATORY = WRITES | {"read_case_context", "recheck_departure"}


class Budget:
    def __init__(self, cfg, item=None):
        limits = cfg.get("itinerary", {})
        self.item = item
        previous = item["event"].get("dialogue_usage", {}) if item else {}
        self.used = {"reads": previous.get("reads", 0), "models": previous.get("models", 0)}
        self.maximum = limits.get("dialogue_mcp_calls", 12)
        self.models = limits.get("dialogue_model_calls", 4)
        self.parallel = limits.get("dialogue_parallel_reads", 4)
        self.repeats = limits.get("dialogue_repeats", 1)
        self.slots = BoundedSemaphore(self.parallel)
        self.lock = Lock()
        self.mandatory: set[str] = set()
        self.proposed: Counter = Counter()
        self.observed: set[str] = set()
        self.booking = bool(item and item["work_text"].startswith(("pick:", "/fare accept ")))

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
        # Only counters survive a retry. A renewed lease must still authorize
        # its own context read, departure verification and idempotent write.
        with store.connect() as db:
            updated = db.execute("""
                UPDATE inbox SET event=jsonb_set(event,'{dialogue_usage}',%s)
                WHERE bot=%s AND seq=%s AND attempt_id=%s AND attempt_until>now() AND NOT done
            """, (Jsonb(self.used), self.item["bot"], self.item["seq"], self.item["attempt_id"]))
            if not updated.rowcount:
                raise ValueError("Inactive turn")

    def tool(self, name):
        with self.lock:
            if name in MANDATORY:
                if name in self.mandatory or (name in WRITES and self.mandatory & WRITES):
                    raise Reached()
                self.mandatory.add(name)
                return
            reserve = 1 + int(self.booking and "recheck_departure" not in self.mandatory)
            if self.remaining_calls <= reserve:
                raise Reached()
            self.debit("reads")

    def model(self):
        with self.lock:
            if not self.remaining_models:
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
                raise Reached()

    def progress(self, value):
        if isinstance(value, BaseModel):
            value = value.model_dump(mode="json")
        if not value or not isinstance(value, (dict, list)):
            return
        fingerprint = store.digest(json.dumps(value, sort_keys=True))
        if fingerprint not in self.observed:
            self.observed.add(fingerprint)
            self.proposed.clear()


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
async def operation(name):
    budget = active.get()
    if not budget:
        yield
        return
    budget.tool(name)
    if name in WRITES:
        yield
        return
    await asyncio.to_thread(budget.slots.acquire)
    try:
        yield
    finally:
        budget.slots.release()


def invoke(call, settings, role, instruction, content):
    budget = active.get()
    if role in {"primary", "fallback"} and budget and not budget.model():
        return None
    return call(settings, role, instruction, content)
