"""Access checks for historical replies about previously combined cases."""


def _case_ids(db, itinerary_id):
    return [row["case_id"] for row in db.execute("""
        SELECT case_id FROM combined_itinerary_members WHERE itinerary_id=%s ORDER BY case_id
    """, (itinerary_id,))]


def can_read_scope(db, itinerary_id, *, authorize):
    if itinerary_id is None:
        return False
    members = _case_ids(db, itinerary_id)
    return bool(members) and all(authorize(case_id) for case_id in members)
