"""Administrator aggregates. Case references stay inside the accumulator."""
from collections import Counter
from datetime import date, datetime, time, timedelta
from statistics import median, quantiles
from typing import get_args
from zoneinfo import ZoneInfo

from pydantic import Field

from . import diagnostics as d
from .delivery import CASE_NOT_EXPIRED, retention_parameters
from .turn_limits import TECHNICAL

LIMITS = {"model_limit", "tool_limit", "repeat_limit", "repair_limit", "deadline", "insufficient_time"}
BENIGN = {"received", "success", "approved", "fallback", "repair", "retry", "recalculate", "delivered",
          "answered", "forwarded", "combined", "deferred", "limit_reached"}
PRIVACY = {"local_failure", "controller_refused", "controller_timeout"}


class Statistics(d.Strict):
    start: date
    end: date
    models: list[d.Model] = Field(default_factory=lambda: [name for name in get_args(d.Model) if name])
    stages: list[d.Stage] = Field(default_factory=lambda: list(get_args(d.Stage)))
    turns: int = 0
    cases: int = 0
    unavailable_cases: int = 0
    calls: dict[d.Role, int] = Field(default_factory=lambda: dict.fromkeys(get_args(d.Role), 0))
    switches: dict[d.Result, int] = Field(default_factory=dict)
    errors: dict[d.Result, int] = Field(default_factory=dict)
    limits: dict[d.Result, int] = Field(default_factory=dict)
    repairs: dict[str, int] = Field(default_factory=lambda: {"successful": 0, "failed": 0})
    privacy_failures: int = 0
    mean_calls: float | None = None
    max_calls: int | None = None
    response_count: int = 0
    median: float | None = None
    p95: float | None = None


def record_attempt(attempt, matches, summary, switches, errors):
    failures = {}
    pending = set()
    selected = 0
    for step in attempt.steps:
        stage, result = step.stage, step.result
        include = matches(step)
        if step.kind == "call" and step.role == "primary":
            failures[stage] = result if result in TECHNICAL else "unknown"
        if result == "repair":
            pending.add(stage)
        if step.kind == "call" and step.role and include and result != "insufficient_time":
            summary.calls[step.role] += 1
            if step.role == "fallback":
                switches[failures.pop(stage, "unknown")] += 1
            if step.role != "controller":
                selected += 1
        if include and result not in BENIGN:
            errors[result] += 1
            if result in PRIVACY or (step.role == "controller" and step.kind == "call" and result in TECHNICAL):
                summary.privacy_failures += 1
        if stage in pending and step.kind == "check":
            if include:
                summary.repairs["successful" if result == "success" else "failed"] += 1
            pending.remove(stage)
    return selected


def aggregate(db, cfg, start=None, end=None, stage=None, model=None):
    zone = ZoneInfo(cfg["work_calendar"]["timezone"])
    end = end or datetime.now(zone).date()
    start = start or end - timedelta(days=6)
    if start > end:
        raise ValueError("Invalid period")
    first = datetime.combine(start, time.min, zone)
    until = datetime.combine(end + timedelta(days=1), time.min, zone)
    summary = Statistics(start=start, end=end)
    durations = []
    cases = {}
    switches: Counter = Counter()
    errors: Counter = Counter()

    def matches(step):
        return (stage is None or step.stage == stage) and (model is None or step.model == model)

    with db.cursor(name="assistant_statistics") as cursor:
        cursor.execute(f"""
            SELECT i.case_id, i.event->'diagnostics' AS history FROM inbox i JOIN cases c ON c.id=i.case_id
            WHERE i.bot IN ('public','web') AND i.event ? 'diagnostics' AND ({CASE_NOT_EXPIRED})
                AND i.created_at >= %s AND i.created_at < %s
            ORDER BY i.created_at, i.seq
        """, (*retention_parameters(cfg), first, until))
        for row in cursor:
            history = d.History.model_validate(row["history"])
            published = history.publication
            if not history.attempts or (published and published.result in {"combined", "forwarded"}):
                continue
            if (model or stage) and not (any(matches(step) for a in history.attempts for step in a.steps)
                                         or any(matches(step) for step in history.deliveries)):
                continue
            summary.turns += 1
            count = sum(record_attempt(a, matches, summary, switches, errors) for a in history.attempts)
            summary.max_calls = max(summary.max_calls or 0, count)
            errors.update(step.result for step in history.deliveries if matches(step) and step.result not in BENIGN)
            case = row["case_id"]
            cases.setdefault(case, False)
            if published and published.result in {"answered", "unavailable"}:
                cases[case] = published.result == "unavailable"
                seconds = published.time - history.attempts[0].started
                if published.result == "answered" and published.substantive and seconds >= 0:
                    durations.append(seconds)
    summary.switches = dict(switches)
    summary.errors = dict(errors)
    summary.limits = {name: count for name, count in errors.items() if name in LIMITS}
    summary.cases = len(cases)
    summary.unavailable_cases = sum(cases.values())
    if summary.turns:
        summary.mean_calls = (summary.calls["primary"] + summary.calls["fallback"]) / summary.turns
    if durations:
        summary.response_count = len(durations)
        summary.median = float(median(durations))
        summary.p95 = durations[0] if len(durations) == 1 else quantiles(durations, n=100, method="inclusive")[94]
    return summary
