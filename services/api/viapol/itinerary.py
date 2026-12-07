"""Find compatible departures for tourists combining several excursions."""
from datetime import date, datetime, time, timedelta


def departure_identity(card):
    return (card.get("source_key", card["key"]), card["url"], card["date"], card.get("start_time", ""))


def journey_dates(card):
    start = date.fromisoformat(card["date"])
    published_end = card.get("end_date")
    if published_end:
        return start, date.fromisoformat(published_end)
    duration = card.get("duration_days") or 1
    return start, start + timedelta(days=duration - 1)


def compatible(left, right, cfg):
    first, second = sorted((left, right), key=lambda card: (card["date"], card.get("start_time") or ""))
    _, previous_end = journey_dates(first)
    next_start, _ = journey_dates(second)
    if previous_end < next_start:
        return True
    if previous_end > next_start or not cfg["allow_same_day"]:
        return False
    if not (first.get("end_time") and second.get("start_time")
            and first.get("end_location") and second.get("start_location")):
        return False
    changed_location = first["end_location"] != second["start_location"]
    if changed_location and not cfg["allow_change_of_location"]:
        return False
    travel = second.get("travel_minutes_from_previous") if changed_location else 0
    if travel is None:
        return False
    end = datetime.combine(previous_end, time.fromisoformat(first["end_time"]))
    start = datetime.combine(next_start, time.fromisoformat(second["start_time"]))
    return start - end >= timedelta(minutes=travel + cfg["minimum_connection_minutes"])


def conflicts(card, selected, cfg):
    return next((earlier for earlier in selected if not compatible(card, earlier, cfg)), None)
