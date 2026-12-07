"""Versioned itinerary selections shared by explicitly combined cases."""

from psycopg.types.json import Jsonb

from . import store
from .itinerary import conflicts, departure_identity


OWNER = "itinerary_case_id"
CARD_FIELDS = (
    "key", "source_key", "url", "source", "title", "route", "date", "end_date",
    "duration_days", "start_time", "end_time", "start_location", "end_location",
    "travel_minutes_from_previous", "price", "price_basis", "seats", "cached", "checked",
)


class InvalidCombination(ValueError):
    pass


class StaleItinerary(RuntimeError):
    pass


def _case_ids(db, itinerary_id):
    return [row["case_id"] for row in db.execute("""
        SELECT case_id FROM combined_itinerary_members WHERE itinerary_id=%s ORDER BY case_id
    """, (itinerary_id,))]


def _snapshot(db, case_id, *, lock=False):
    if lock:
        # Read members after obtaining the group lock, including extensions
        # committed while the current transaction waited for the lock.
        row = db.execute("""
            SELECT i.* FROM combined_itineraries i JOIN combined_itinerary_members m
                ON m.itinerary_id=i.id WHERE m.case_id=%s FOR UPDATE OF i
        """, (case_id,)).fetchone()
        return row | {"case_ids": _case_ids(db, row["id"])} if row else None
    return db.execute("""
        SELECT i.*, ARRAY(SELECT member.case_id FROM combined_itinerary_members member
            WHERE member.itinerary_id=i.id ORDER BY member.case_id) AS case_ids
        FROM combined_itineraries i JOIN combined_itinerary_members m ON m.itinerary_id=i.id
        WHERE m.case_id=%s
    """, (case_id,)).fetchone()


def snapshot(db, case, *, authorize, lock=False):
    group = _snapshot(db, case["id"], lock=lock)
    if group and all(authorize(case_id) for case_id in group["case_ids"]):
        return group
    return None


def _card(card, owner=None):
    result = {field: card[field] for field in CARD_FIELDS if field in card}
    if owner is not None:
        result[OWNER] = owner
    return result


def _put_selection(selections, card, owner):
    key = departure_identity(card)
    if key not in selections:
        selections[key] = _card(card, owner)


def _first_conflict(selected, cfg):
    for index, requested in enumerate(selected):
        if existing := conflicts(requested, selected[:index], cfg):
            return {"requested": requested, "existing": existing, "discard_requested": True}
    return None


def _store_state(db, group, selected, pending, *, membership_changed=False):
    if not membership_changed and group["selected_departures"] == selected and group["departure_conflict"] == pending:
        return group
    row = db.execute("""
        UPDATE combined_itineraries SET selected_departures=%s, departure_conflict=%s, version=version+1
        WHERE id=%s RETURNING *
    """, (Jsonb(selected), Jsonb(pending) if pending is not None else None, group["id"])).fetchone()
    return row | {"case_ids": group["case_ids"]}


def combine(db, first_id, second_id, itinerary_cfg, *, authorize):
    requested = sorted({first_id, second_id})
    if not all(authorize(case_id) for case_id in requested):
        raise PermissionError
    if len(requested) != 2:
        raise InvalidCombination("Choose a different case to combine")
    cases = db.execute("""
        SELECT id, state FROM cases WHERE id=ANY(%s::bigint[]) ORDER BY id FOR UPDATE
    """, (requested,)).fetchall()
    if len(cases) != 2:
        raise PermissionError

    groups = db.execute("""
        SELECT i.* FROM combined_itineraries i WHERE i.id IN (
            SELECT itinerary_id FROM combined_itinerary_members WHERE case_id=ANY(%s::bigint[])
        ) ORDER BY i.id FOR UPDATE
    """, (requested,)).fetchall()
    for group in groups:
        group["case_ids"] = _case_ids(db, group["id"])
        if not all(authorize(case_id) for case_id in group["case_ids"]):
            raise PermissionError
    if len(groups) > 1:
        raise InvalidCombination("Both cases already belong to different itineraries")
    if not all(authorize(case_id) for case_id in requested):
        raise PermissionError

    if groups:
        group = groups[0]
    else:
        group = db.execute("INSERT INTO combined_itineraries DEFAULT VALUES RETURNING *").fetchone()
        group["case_ids"] = []
    added = [case for case in cases if case["id"] not in group["case_ids"]]
    if not added:
        return group
    selected = {departure_identity(card): card for card in group["selected_departures"]}
    for case in added:
        state = case["state"]
        departures = state.get("selected_departures") or ([state["chosen"]] if state.get("chosen") else [])
        for card in departures:
            _put_selection(selected, card, case["id"])
        db.execute("INSERT INTO combined_itinerary_members(case_id,itinerary_id) VALUES (%s,%s)",
                   (case["id"], group["id"]))
    group["case_ids"] = sorted([*group["case_ids"], *(case["id"] for case in added)])
    selected = list(selected.values())
    pending = group["departure_conflict"] or _first_conflict(selected, itinerary_cfg)
    return _store_state(db, group, selected, pending, membership_changed=bool(groups))


def profile(state, group):
    if group is None:
        return state
    projected = state | {"combine": True, "selected_departures": group["selected_departures"]}
    projected.pop("departure_conflict", None)
    if pending := group["departure_conflict"]:
        projected["departure_conflict"] = pending
        if pending.get("move_from"):
            projected["move_from"] = pending["move_from"]
            projected["move_requested"] = True
        if "actions" in pending:
            projected["actions"] = pending["actions"]
    if projected.get("chosen") and not any(
        departure_identity(card) == departure_identity(projected["chosen"]) for card in group["selected_departures"]
    ):
        projected.pop("chosen")
    return projected


def local_profile(state, group, case_id):
    if group is None:
        return state
    owned = [card for card in group["selected_departures"] if card[OWNER] == case_id]
    local = state | {"selected_departures": [{key: val for key, val in card.items() if key != OWNER} for card in owned]}
    local.pop("departure_conflict", None)
    if local.get("move_from") and not any(
        departure_identity(card) == departure_identity(local["move_from"]) for card in owned
    ):
        local.pop("move_from")
        local.pop("move_requested", None)
    if local.get("chosen") and not any(
        departure_identity(card) == departure_identity(local["chosen"]) for card in owned
    ):
        local.pop("chosen")
        local.pop("move_requested", None)
    if actions := local.get("actions"):
        local["actions"] = [action for action in actions if not action["action"].startswith("keep:")]
    return local


def _token(group):
    return (group["id"], group["version"], group["case_ids"]) if group else None


def publish(db, case, expected, turn, *, authorize):
    """Persist selections in the transaction that publishes the calculated turn."""
    current = snapshot(db, case, authorize=authorize, lock=True)
    if _token(current) != _token(expected):
        raise StaleItinerary
    if current is None:
        return None

    state = turn["profile"]
    previous = {departure_identity(card): card for card in current["selected_departures"]}
    origin = turn.get("itinerary_move_from") or case["state"].get("move_from")
    if origin is None and current["departure_conflict"]:
        origin = current["departure_conflict"].get("move_from")
    moved = previous.get(departure_identity(origin)) if origin else None
    owner = moved[OWNER] if moved else case["id"]
    selected = {}
    for card in state.get("selected_departures", current["selected_departures"]):
        saved = previous.get(departure_identity(card))
        _put_selection(selected, card, saved[OWNER] if saved else owner)

    selected = list(selected.values())
    pending = current["departure_conflict"]
    if proposed := state.get("departure_conflict"):
        requested, existing = proposed["requested"], proposed["existing"]
        pending = {
            "requested": _card(requested, requested.get(OWNER, owner)),
            "existing": _card(existing, existing.get(OWNER)),
        }
        if proposed.get("discard_requested"):
            pending["discard_requested"] = True
        if departure := proposed.get("move_from") or state.get("move_from"):
            pending["move_from"] = _card(departure, departure.get(OWNER, owner))
        actions = [action for action in turn.get("actions", []) if action["action"].startswith("keep:")]
        if actions := actions or proposed.get("actions"):
            pending["actions"] = actions
    elif turn.get("intent") in {"resolve", "choose"}:
        pending = (_first_conflict(selected, store.config(db)["itinerary"])
                   if pending and pending.get("discard_requested") else None)
    return _store_state(db, current, selected, pending)


def mark_message(db, message_id, itinerary_id):
    db.execute("INSERT INTO combined_reply_scope(message_id,itinerary_id) VALUES (%s,%s)",
               (message_id, itinerary_id))


def can_read_scope(db, itinerary_id, *, authorize):
    if itinerary_id is None:
        return False
    members = _case_ids(db, itinerary_id)
    return bool(members) and all(authorize(case_id) for case_id in members)
