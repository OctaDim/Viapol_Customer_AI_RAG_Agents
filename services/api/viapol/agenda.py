"""Request-local execution state shared by every dialogue graph node."""

from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from contextvars import copy_context
from dataclasses import dataclass, field

from . import turn_limits
from .tool_plan import Proposal


@dataclass
class Agenda:
    request: int
    context: int
    selection: int
    assignment: int
    channel: str
    definitions: list[dict] = field(default_factory=list)
    tasks: dict[str, Proposal] = field(default_factory=dict)
    pending: dict[str, Future] = field(default_factory=dict)
    completed: dict[str, object] = field(default_factory=dict)
    sources: dict[str, list[tuple[str, str]]] = field(default_factory=dict)
    missing: list[str] = field(default_factory=list)
    evidence: dict = field(default_factory=dict)
    next_step: str = "understand"
    executor: ThreadPoolExecutor | None = None
    budget: turn_limits.Budget = field(default_factory=lambda: turn_limits.Budget({}))

    @property
    def remaining_calls(self):
        return self.budget.remaining_calls

    @property
    def remaining_models(self):
        return self.budget.remaining_models

    @property
    def workers(self):
        return self.budget.parallel

    @classmethod
    def start(cls, turn):
        cfg = turn["cfg"]
        versions = turn.get("versions", {})
        return cls(turn.get("message_id") or 0, versions.get("context", 0), versions.get("selection", 0),
                   versions.get("assignment", 0), turn.get("channel", "telegram" if turn.get("telegram") else "web"),
                   budget=turn_limits.active.get() or turn_limits.Budget(cfg))

    def add(self, name, args, dependencies=()):
        key = name
        while key in self.tasks:
            key += "_"
        task = Proposal(id=key, tool=name, arguments=args, depends_on=list(dependencies))
        self.tasks[key] = task
        return task

    def stopped(self, task):
        return any(prior.tool == task.tool and prior.arguments.items() <= task.arguments.items()
                   for prior in self.evidence.get("skipped", ()))

    def ready(self):
        return [task for key, task in self.tasks.items()
                if key not in self.completed and key not in self.pending and not self.stopped(task)
                and set(task.depends_on) <= self.completed.keys()]

    def dispatch(self, execute):
        self.budget.data_seconds()
        if self.executor is None:
            self.executor = ThreadPoolExecutor(max_workers=self.workers)
        for task in self.ready()[:self.workers - len(self.pending)]:
            self.pending[task.id] = self.executor.submit(copy_context().run, self._execute, execute, task)
        if not self.pending and len(self.completed) != len(self.tasks):
            raise turn_limits.Reached()

    def _execute(self, execute, task):
        result = execute(task)
        self.budget.data_seconds()
        return result

    def receive(self):
        # Semantic assessment can outlast a sibling that finished on time.
        ready = {future for future in self.pending.values() if future.done()}
        if not ready:
            ready, _ = wait(self.pending.values(), return_when=FIRST_COMPLETED, timeout=self.budget.data_seconds())
        if not ready or not self.budget.work_seconds():
            raise turn_limits.Reached()
        key = min((key for key, future in self.pending.items() if future in ready),
                  key=lambda task: self.pending[task].exception() is not None)
        self.completed[key] = self.pending.pop(key).result()
        self.budget.progress(self.completed[key])
        return key

    @property
    def program_snapshots(self):
        from .domain_mcp import ProgramObservation

        return {row.source: row for row in self.completed.values()
                if isinstance(row, ProgramObservation) and row.snapshot}

    def decide(self):
        if self.ready():
            self.next_step = "dispatch"
        elif self.pending:
            self.next_step = "receive"
        elif any(self.stopped(task) for task in self.tasks.values()):
            raise turn_limits.Reached("repeat_limit")
        else:
            self.next_step = "answer"

    def close(self):
        if self.executor:
            self.executor.shutdown(wait=False, cancel_futures=True)
            self.executor = None


def plan(turn):
    flow = turn["agenda"]
    flow.definitions = turn.get("available_tools", [])
    flow.evidence["preferences"] = turn["profile"]
    flow.evidence["specific_topic"] = bool(turn.get("topics") or turn.get("program_detail"))
    flow.tasks = {task.id: task for task in turn.get("tasks", [])}
    if turn["intent"] not in ("staff", "staff_question", "choose", "fare_decision"):
        accepted = flow.budget.proposals(flow.tasks.values())
        if len(accepted) != len(flow.tasks):
            flow.evidence["skipped"] = [task for task in flow.tasks.values() if task not in accepted]
            flow.tasks = {task.id: task for task in accepted}
    intent = turn["intent"]
    # Mandatory confirmations and user actions cannot be replaced by proposals.
    if (turn.get("previous_program") and intent == "plan" and turn.get("same_search") is not False
            and not turn.get("requested_results")):
        intent = "program_availability"
    if not flow.tasks:
        if intent == "plan":
            flow.missing = [field for field in ("people", "start") if not turn["profile"].get(field)]
            if not flow.missing:
                flow.add("read_catalog", {})
        elif intent in ("choose", "fare_decision") and not turn["text"].startswith("/fare back "):
            check = flow.add("recheck_departure", {})
            flow.add("handoff_case", {}, [check.id])
        elif intent in ("staff", "staff_question"):
            flow.add("handoff_case", {})
        elif intent == "company":
            flow.add("read_facts", {})
    flow.next_step = {"plan": "clarify", "clarify": "model_clarification"}.get(intent, intent)
    if turn.get("linked_comparison") or (
            intent == "compare" and turn.get("program_name") and not turn.get("referenced_cards")
            and not any(t.tool == "read_comparison" for t in turn.get("tasks", []))):
        flow.next_step = "program"
    elif turn.get("context_read") and intent in ("compare", "company"):
        flow.next_step = "related"
    result = {"intent": intent, "agenda": flow}
    if flow.evidence.get("skipped"):
        result["tasks"] = list(flow.tasks.values())
    return result


def ready_for_publication(turn):
    flow = turn["agenda"]
    flow.next_step = "handoff" if turn.get("handoff") else "publish"
    return {"agenda": flow, "knowledge_result": flow.evidence.get("knowledge")}
