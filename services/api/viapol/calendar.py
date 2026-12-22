from datetime import datetime, time, timedelta
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import AwareDatetime, BaseModel

DAYS = ('monday', 'tuesday', 'wednesday', 'thursday', 'friday', 'saturday', 'sunday')


def intervals(cal, day):
    override = cal['exceptions'].get(day.isoformat())
    slots = cal['weekly'][DAYS[day.weekday()]] if override is None else override.get('hours', []) if isinstance(override, dict) else override
    zone = ZoneInfo(cal['timezone'])
    return [(datetime.combine(day, time.fromisoformat(start), zone), datetime.combine(day, time.fromisoformat(end), zone))
            for start, end in (slot.split('-') for slot in slots)]


class ReplyDeadline(BaseModel):
    due_at: AwareDatetime | None = None
    basis_at: AwareDatetime
    basis: Literal["handoff", "opening", "clarification", "unscheduled"]
    wait_minutes: int | None = None
    remaining_minutes: int | None = None


def deadline(cfg, now):
    calendar, limits = cfg["work_calendar"], cfg["handoff"]
    now = now.astimezone(ZoneInfo(calendar["timezone"]))
    wait = limits["quoted_wait_minutes"]
    after_hours = limits["after_hours_extra_wait_minutes"]
    remaining = None
    day = now.date()
    last_exception = max((datetime.fromisoformat(date).date() for date in calendar["exceptions"]), default=day)
    last_candidate = max(day, last_exception) + timedelta(weeks=1) if any(calendar["weekly"].values()) else last_exception
    while day <= last_candidate:
        for start, end in sorted(intervals(calendar, day)):
            if now >= end:
                continue
            if start <= now:
                if now + timedelta(minutes=wait) <= end:
                    return ReplyDeadline(due_at=now + timedelta(minutes=wait), basis_at=now,
                                         basis="handoff", wait_minutes=wait)
                remaining = int((end - now).total_seconds() // 60)
            elif remaining is None or day > now.date():
                return ReplyDeadline(due_at=start + timedelta(minutes=after_hours), basis_at=start,
                                     basis="opening", wait_minutes=after_hours, remaining_minutes=remaining)
        day += timedelta(days=1)
    return ReplyDeadline(basis_at=now, basis="unscheduled", remaining_minutes=remaining)
