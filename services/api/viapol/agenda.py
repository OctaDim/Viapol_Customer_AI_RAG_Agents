"""Request-local execution state shared by every dialogue graph node."""

from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from time import monotonic

from .tool_plan import Proposal


@dataclass
class Agenda:
    request: int
    context: int
    selection: int
    assignment: int
    channel: str
    deadline: float
    definitions: list[dict] = field(default_factory=list)
    tasks: dict[str, Proposal] = field(default_factory=dict)
    pending: dict[str, Future] = field(default_factory=dict)
    completed: dict[str, object] = field(default_factory=dict)
    sources: dict[str, list[tuple[str, str]]] = field(default_factory=dict)
    missing: list[str] = field(default_factory=list)
    evidence: dict = field(default_factory=dict)
    next_step: str = "understand"
    remaining_calls: int = 12
    remaining_models: int = 4
    workers: int = 4
    executor: ThreadPoolExecutor | None = None

    @classmethod
    def start(cls, turn):
        cfg = turn["cfg"]
        versions = turn.get("versions", {})
        timeout = cfg.get("timeouts", {}).get("viapol_website_seconds", 10)
        return cls(turn.get("message_id") or 0, versions.get("context", 0), versions.get("selection", 0),
                   versions.get("assignment", 0), turn.get("channel", "telegram" if turn.get("telegram") else "web"),
                   monotonic() + timeout * (len(cfg.get("source", {})) + 1))

    def add(self, name, args, dependencies=()):
        key = name
        while key in self.tasks:
            key += "_"
        task = Proposal(id=key, tool=name, arguments=args, depends_on=list(dependencies))
        self.tasks[key] = task
        return task

    def close(self):
        if self.executor:
            self.executor.shutdown(wait=False, cancel_futures=True)
            self.executor = None


def plan(turn):
    flow = turn["agenda"]
    flow.definitions = turn.get("available_tools", [])
    flow.tasks = {task.id: task for task in turn.get("tasks", [])}
    names = {task.tool for task in flow.tasks.values()}
    intent = turn["intent"]
    # Mandatory confirmations and user actions cannot be replaced by proposals.
    if intent in ("program", "plan", "program_availability") and {"read_program", "read_catalog"} <= names:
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
    return {"intent": intent, "agenda": flow}


def ready_for_publication(turn):
    flow = turn["agenda"]
    flow.next_step = "handoff" if turn.get("handoff") else "publish"
    return {"agenda": flow}
