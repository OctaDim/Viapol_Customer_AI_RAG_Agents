from typing import Literal

from psycopg.types.json import Jsonb
from pydantic import Field, PositiveInt
from viapol_mcp.models import MCPModel

State = Literal["waiting", "running", "completed", "partial", "clarification", "interrupted", "cancelled"]
Goal = Literal["departures", "availability", "program", "compare", "company", "request", "handoff"]
OPEN = ("partial", "interrupted", "clarification")


class Work(MCPModel):
    origin: PositiveInt
    state: State = "waiting"
    selection: int
    assignment: int
    parts: dict[Goal, State] = Field(default_factory=lambda: {"request": "waiting"})
    changed: list[str] = Field(default_factory=list)
    published: list[PositiveInt] = Field(default_factory=list)
    program_url: str | None = None
    topics: list[str] = Field(default_factory=list)

    def advance(self, state: State):
        self.state = state
        self.parts = {goal: "completed" if prior == "completed" else state for goal, prior in self.parts.items()}


class Pending(MCPModel):
    work: Work
    question: str


def initial(case, message):
    return Work(origin=message, selection=case["selection_version"], assignment=case["assignment_version"])


def save(db, item, work):
    db.execute("UPDATE inbox SET event=jsonb_set(event,'{work}',%s) WHERE bot=%s AND seq=%s",
               (Jsonb(work.model_dump()), item["bot"], item["seq"]))


def accepted_search(case, item):
    event = item["event"]
    if not event.get("preference_acknowledged") or not event.get("work"):
        return False
    work = Work.model_validate(event["work"])
    return (set(work.parts) == {"departures"} and work.selection == case["selection_version"]
            and work.assignment == case["assignment_version"] and case["mode"] == "ai")


def transition(db, item, state):
    if raw := item["event"].get("work"):
        work = Work.model_validate(raw)
        work.advance(state)
        save(db, item, work)


def backlog(db, case, item, scope, params):
    rows = db.execute(f"""
        SELECT i.event->'work' AS work,m.body FROM inbox i
        JOIN messages m ON m.case_id=i.case_id AND m.id=(i.event#>>'{{work,origin}}')::bigint
        WHERE i.case_id=%s AND i.done AND i.event#>>'{{work,state}}'=ANY(%s)
          AND m.author='tourist' AND m.public AND m.id<%s AND {scope}
        ORDER BY i.created_at DESC
    """, (case["id"], list(OPEN), item["event"]["public_input_id"], *params))
    result = []
    seen = set()
    for row in rows:
        work = Work.model_validate(row["work"])
        if (work.assignment == case["assignment_version"] and work.selection == case["selection_version"]
                and "handoff" not in work.parts and work.origin not in seen):
            seen.add(work.origin)
            result.append(Pending(work=work, question=row["body"]))
    return result


def resume(turn, result):
    index = result.pop("resume_request", None)
    if not index:
        return True
    choices = turn.get("unfinished", [])
    if index > len(choices) or result["intent"] not in ("plan", "program", "compare", "company", "program_availability"):
        return False
    from .case_context import project

    if (project(result["profile"]).preferences != project(turn["profile"]).preferences
            or result["profile"].get("phone") != turn["profile"].get("phone")):
        return False
    pending = choices[index - 1]
    work = pending.work
    remaining = {goal for goal, status in work.parts.items() if status != "completed"}
    if not remaining or result.get("tasks") or result.get("tour_choice"):
        return False
    result["resuming"] = work
    if remaining == {"request"}:
        # No interpretation was accepted. Read the scoped original through R35 again.
        result["reinterpret"] = pending.question
        return True
    if remaining == {"availability"} and work.program_url:
        result.update(intent="program_availability", requested_results=["availability"])
    elif "departures" in remaining or remaining == {"availability"}:
        result.update(intent="plan", requested_results=["departures"])
    elif "program" in remaining:
        result.update(intent="program" if len(remaining) == 1 else "program_availability",
                      text=pending.question, topics=work.topics)
    elif remaining <= {"company", "compare"}:
        result.update(intent=next(iter(remaining)), text=pending.question)
    else:
        return False
    return True


def describe(turn):
    intent = turn.get("intent")
    return {"plan": ["departures"], "program_availability": ["program", "availability"],
            "program": ["program"], "company": ["company"], "compare": ["compare"],
            "choose": ["handoff"], "staff": ["handoff"], "staff_question": ["handoff"]}.get(intent, ["request"])


def start(db, case, saved, result, changed):
    if not (raw := saved["event"].get("work")):
        return
    work = result.get("resuming") or Work.model_validate(raw)
    work.assignment = case["assignment_version"]
    work.selection = case["selection_version"]
    if not result.get("resuming") or set(work.parts) == {"request"}:
        work.parts = dict.fromkeys(describe(result), "running")
        work.topics = result.get("topics", [])
    work.changed = sorted(set(work.changed).union(changed))
    work.advance("running")
    save(db, saved, work)


def finish(db, item, turn, message):
    row = db.execute("""SELECT event->'work' AS work FROM inbox WHERE bot=%s AND seq=%s""",
                     (item["bot"], item["seq"])).fetchone()
    if not row or not row["work"]:
        return
    work = Work.model_validate(row["work"])
    case = db.execute("SELECT assignment_version, selection_version FROM cases WHERE id=%s",
                      (item["case_id"],)).fetchone()
    work.selection = case["selection_version"]
    work.assignment = case["assignment_version"]
    if url := turn.get("resume_url"):
        work.program_url = url
    if message:
        work.published.append(message)
    pending_details = "compare" in turn.get("completed_parts", [])
    if pending_details:
        work.parts["program"] = "waiting"
    if turn.get("unavailable") or turn.get("interrupted"):
        work.state = "partial" if turn.get("completed_parts") else "interrupted"
    elif turn.get("asks_tourist") and (pending_details or not turn.get("cards")):
        work.state = "clarification"
    else:
        work.state = "completed"
    if work.parts == {"request": "running"}:
        work.parts = dict.fromkeys(describe(turn), work.state)
    for goal, status in work.parts.items():
        if status == "completed" or goal in turn.get("completed_parts", []):
            work.parts[goal] = "completed"
        else:
            work.parts[goal] = work.state
    save(db, item, work)
    previous = db.execute("""
        SELECT bot,seq,jsonb_build_object('work',event->'work') AS event FROM inbox
        WHERE case_id=%s AND done AND event#>>'{work,state}'=ANY(%s)
          AND (bot,seq)<>(%s,%s) FOR UPDATE
    """, (item["case_id"], list(OPEN), item["bot"], item["seq"])).fetchall()
    for earlier in previous:
        prior = Work.model_validate(earlier["event"]["work"])
        if prior.origin == work.origin:
            save(db, earlier, work)
        elif (turn.get("handoff") or prior.assignment != work.assignment or prior.selection != work.selection
              or prior.state == "clarification" and set(work.parts).intersection(prior.parts)):
            transition(db, earlier, "cancelled")
