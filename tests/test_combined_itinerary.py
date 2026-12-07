"""Shared itinerary membership and selection concurrency on isolated PostgreSQL."""

import os
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from threading import Barrier, Event, Lock
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from psycopg.types.json import Jsonb
from sqlalchemy.exc import DBAPIError

from services.api.viapol import availability, catalog, combined_itinerary as combined, itinerary, migrate, routing, store
from tests.test_confirm_departure import NEXT, START, row
from tests.test_telegram_isolation import client
from tests.test_web_journey import link, new_session


def test_explicit_combination_requires_access_to_both_cases(client):
    first, widget = new_session(client, "widget")
    second, pwa = new_session(client, "pwa")

    assert client.post(f"/v1/cases/{first}/combine?source={second}", headers=pwa).status_code == 403
    assert link(client, widget, pwa, "pwa") == first
    # Another tab can change the default without changing the case in this request.
    assert client.post(f"/v1/cases/{second}", headers=pwa).is_success
    endpoint = f"/v1/cases/{second}/combine?source={first}"
    for _ in range(2):
        result = client.post(endpoint, headers=pwa)
        assert result.status_code == 200, result.text
        assert result.json()["case"] == first
        assert result.json()["combined_cases"] == [first, second]
    assert client.get(f"/v1/history?case={second}", headers=widget).status_code == 403

    with store.connect() as db:
        assert db.execute("SELECT count(*) AS n FROM combined_itineraries").fetchone()["n"] == 1


def test_employee_starting_later_receives_a_summary_with_the_current_shared_itinerary(client):
    with store.connect() as db:
        left = insert_case(db, {"chosen": selected("Несвиж", START, "left"), "people": 2})
        right = insert_case(db, {"chosen": selected("Мир", NEXT, "right"), "people": 2})
        cfg = store.config(db)
        cfg["staff"]["telegram_ids"] = [700]
        db.execute("UPDATE settings SET value=%s", (Jsonb(cfg),))
        store.sync_staff(db, cfg)
        trip = combined.combine(db, left["id"], right["id"], cfg["itinerary"], authorize=lambda _: True)
        profile = combined.profile(left["state"], trip) | {
            "party_sizes": [2, 3, 4],
            "date_options": [{"start": START, "end": None}, {"start": NEXT, "end": NEXT}],
        }
        routing.handoff(db, left, profile, "/staff", cfg, itinerary=trip)
        availability.deliver_pending(db, cfg, [700])
        message, = db.execute("""
            SELECT args->>'text' AS body FROM outbox WHERE bot='staff' AND target=700 AND transfer IS NOT NULL
        """).fetchall()
    assert "Варианты состава: 2, 3, 4" in message["body"]
    assert f"Желаемые даты: с {START}, {NEXT}" in message["body"]
    assert f"Совместный маршрут: Несвиж · {START}; Мир · {NEXT}" in message["body"]


def selected(title, day, key):
    return row(day) | {"title": title, "route": title, "key": key}


def insert_case(db, state=None):
    return db.execute("INSERT INTO cases(lang,state) VALUES ('ru',%s) RETURNING *",
                      (Jsonb(state or {}),)).fetchone()


@pytest.mark.parametrize("keep_requested", [True, False])
def test_separate_web_cases_resolve_a_shared_move_and_limit_reply_access(client, monkeypatch, keep_requested):
    first, widget = new_session(client, "widget")
    second, pwa = new_session(client, "pwa")
    _, limited = new_session(client, "widget")
    _, limited_other = new_session(client, "pwa")
    assert link(client, widget, limited, "widget") == first
    assert link(client, widget, pwa, "pwa") == first
    assert client.post(f"/v1/cases/{second}", headers=pwa).status_code == 200
    assert link(client, pwa, limited_other, "pwa") == second
    assert link(client, pwa, widget, "widget") == second
    assert client.post(f"/v1/cases/{first}", headers=widget).status_code == 200

    nesvizh = selected("Несвиж", START, "nesvizh")
    mir = selected("Мир", NEXT, "mir")
    moved = nesvizh | {"date": NEXT}
    later = (date.fromisoformat(NEXT) + timedelta(days=1)).isoformat()
    monkeypatch.setattr(catalog, "refresh", lambda db, cfg: [
        nesvizh, mir, moved, nesvizh | {"date": later}, mir | {"date": later},
    ])
    with store.connect() as db:
        for ident, card in ((first, nesvizh), (second, mir)):
            state = {"chosen": card, "people": 2, "route": card["route"]}
            db.execute("UPDATE cases SET state=%s WHERE id=%s", (Jsonb(state), ident))
        db.execute("INSERT INTO bookings(case_id,status,number,departure) VALUES (%s,'confirmed','BOOK-1',%s)",
                   (first, Jsonb(nesvizh)))
    result = client.post(f"/v1/cases/{second}/combine?source={first}", headers=widget)
    assert result.status_code == 200, result.text

    def submit(case, headers, text):
        result = client.post("/v1/messages", headers=headers, json={
            "operation": str(uuid4()), "text": text, "case": case, "lang": "ru",
        })
        assert result.status_code == 200, result.text

    submit(first, widget, f"Перенести Несвиж на {NEXT}")
    history = client.get(f"/v1/history?case={second}", headers=pwa).json()
    assert [action["text"] for action in history["actions"]] == [f"Несвиж · {NEXT}", f"Мир · {NEXT}"]
    with store.connect() as db:
        group = combined.snapshot(db, {"id": first}, authorize=lambda ident: ident in {first, second})
        assert [(card["title"], card["date"]) for card in group["selected_departures"]] == [
            ("Несвиж", START), ("Мир", NEXT),
        ]

    limited_history = client.get(f"/v1/history?case={first}", headers=limited).json()
    assert limited_history["actions"] == []
    assert all("Какую поездку оставить" not in message["body"] for message in limited_history["messages"])
    assert client.get(f"/v1/history?case={second}", headers=limited).status_code == 403

    submit(second, pwa, history["actions"][0 if keep_requested else 1]["action"])
    resolved_history = client.get(f"/v1/history?case={second}", headers=pwa).json()
    options = [(card["title"], card["date"]) for card in resolved_history["options"]]
    assert options == [("Мир" if keep_requested else "Несвиж", later)]
    assert client.get(f"/v1/history?case={second}", headers=limited_other).json()["options"] == []
    with store.connect() as db:
        group = combined.snapshot(db, {"id": first}, authorize=lambda ident: ident in {first, second})
        assert group["departure_conflict"] is None
        expected = [("Несвиж", NEXT)] if keep_requested else [("Несвиж", START), ("Мир", NEXT)]
        assert [(card["title"], card["date"]) for card in group["selected_departures"]] == expected
        booking = db.execute("SELECT number,departure FROM bookings WHERE case_id=%s", (first,)).fetchone()
        assert booking == {"number": "BOOK-1", "departure": nesvizh}
        if keep_requested:
            transfer = db.execute("SELECT case_id FROM transfers ORDER BY opened DESC LIMIT 1").fetchone()
            assert transfer == {"case_id": first}


def test_combining_existing_choices_requires_explicit_resolution_and_scopes_projection(client):
    nesvizh = selected("Несвиж", START, "nesvizh")
    mir = selected("Мир", START, "mir")
    with store.connect() as db:
        case = insert_case(db, {"chosen": nesvizh, "phone": "000-111-222"})
        other = insert_case(db, {"chosen": mir | {"contact": "omitted"}})
        third = insert_case(db)
        cfg = store.config(db)["itinerary"]
        ids = {case["id"], other["id"]}
        authorized = ids.__contains__

        assert combined.snapshot(db, case, authorize=authorized) is None
        group = combined.combine(db, case["id"], other["id"], cfg, authorize=authorized)
        assert group["case_ids"] == sorted(ids)
        assert [card["title"] for card in group["selected_departures"]] == ["Несвиж", "Мир"]
        pending = group["departure_conflict"]
        assert pending["discard_requested"] is True
        assert pending["requested"]["title"] == "Мир"
        assert pending["existing"]["title"] == "Несвиж"
        assert all("contact" not in card for card in group["selected_departures"])
        assert combined.snapshot(db, other, authorize=lambda case_id: case_id == other["id"]) is None
        projected = combined.profile(other["state"], group)
        assert "phone" not in projected
        assert combined.local_profile(projected, group, other["id"])["selected_departures"] == [mir]

        with pytest.raises(PermissionError):
            combined.combine(db, other["id"], third["id"], cfg,
                             authorize=lambda ident: ident in {other["id"], third["id"]})
        assert combined.snapshot(db, other, authorize=authorized) == group
        ids.add(third["id"])
        extended = combined.combine(db, other["id"], third["id"], cfg, authorize=authorized)
        assert extended["version"] > group["version"]
        assert extended["case_ids"] == sorted(ids)
        assert extended["departure_conflict"] == pending


@pytest.mark.parametrize(("start_time", "travel", "allow_change", "conflict"), [
    ("11:15", 45, True, False),
    ("11:14", 45, True, True),
    ("09:59", 0, True, True),
    ("11:15", 45, False, True),
    ("11:15", None, True, True),
])
def test_combined_same_day_checks_interval_and_transfer(client, start_time, travel, allow_change, conflict):
    first_card = selected("Несвиж", START, "nesvizh") | {
        "start_time": "08:00", "end_time": "10:00", "end_location": "Несвиж",
    }
    second_card = selected("Мир", START, "mir") | {
        "start_time": start_time, "end_time": "12:00", "start_location": "Мир",
        "travel_minutes_from_previous": travel,
    }
    cfg = {"allow_same_day": True, "allow_change_of_location": allow_change, "minimum_connection_minutes": 30}
    with store.connect() as db:
        first = insert_case(db, {"chosen": first_card})
        second = insert_case(db, {"chosen": second_card})
        allowed = {first["id"], second["id"]}.__contains__
        group = combined.combine(db, first["id"], second["id"], cfg, authorize=allowed)
        assert bool(group["departure_conflict"]) is conflict
        assert [card["title"] for card in group["selected_departures"]] == ["Несвиж", "Мир"]


def test_competing_case_publications_retry_against_latest_selection(client):
    first_card = selected("Несвиж", START, "nesvizh")
    second_card = selected("Мир", START, "mir")
    with store.connect() as db:
        first = insert_case(db)
        second = insert_case(db)
        cfg = store.config(db)["itinerary"]
        allowed = {first["id"], second["id"]}.__contains__
        initial = combined.combine(db, first["id"], second["id"], cfg, authorize=allowed)

    holding_version = Event()
    competing_publication = Event()

    def first_publication():
        with store.connect() as db:
            case = db.execute("SELECT * FROM cases WHERE id=%s FOR UPDATE", (first["id"],)).fetchone()
            group = combined.publish(db, case, initial, {
                "intent": "choose", "profile": {"selected_departures": [first_card]},
            }, authorize=allowed)
            holding_version.set()
            assert competing_publication.wait(5)
            return group

    def second_publication():
        assert holding_version.wait(5)
        with store.connect() as db:
            case = db.execute("SELECT * FROM cases WHERE id=%s FOR UPDATE", (second["id"],)).fetchone()
            competing_publication.set()
            with pytest.raises(combined.StaleItinerary):
                combined.publish(db, case, initial, {
                    "intent": "choose", "profile": {"selected_departures": [second_card]},
                }, authorize=allowed)

    with ThreadPoolExecutor(2) as pool:
        first_future = pool.submit(first_publication)
        second_future = pool.submit(second_publication)
        latest = first_future.result(timeout=8)
        second_future.result(timeout=8)

    with store.connect() as db:
        case = db.execute("SELECT * FROM cases WHERE id=%s FOR UPDATE", (second["id"],)).fetchone()
        refreshed = combined.snapshot(db, case, authorize=allowed)
        assert refreshed == latest
        existing = itinerary.conflicts(second_card, refreshed["selected_departures"], cfg)
        assert existing["title"] == "Несвиж"
        conflict = {"requested": second_card, "existing": existing}
        pending = combined.publish(db, case, refreshed, {
            "intent": "choose", "profile": {"departure_conflict": conflict},
        }, authorize=allowed)
        assert pending["selected_departures"] == refreshed["selected_departures"]
        assert pending["departure_conflict"]["requested"]["title"] == "Мир"
        assert pending["version"] > refreshed["version"]
        db.rollback()

    with store.connect() as db:
        assert combined.snapshot(db, second, authorize=allowed) == latest


def test_parallel_web_picks_retry_and_publish_one_selection(client, monkeypatch):
    first, widget = new_session(client, "widget")
    second, pwa = new_session(client, "pwa")
    assert link(client, widget, pwa, "pwa") == first
    assert client.post(f"/v1/cases/{second}", headers=pwa).status_code == 200
    assert link(client, pwa, widget, "widget") == second
    assert client.post(f"/v1/cases/{first}", headers=widget).status_code == 200
    assert client.post(f"/v1/cases/{second}/combine?source={first}", headers=widget).status_code == 200
    nesvizh = selected("Несвиж", START, "nesvizh")
    mir = selected("Мир", START, "mir")
    with store.connect() as db:
        for ident, card in ((first, nesvizh), (second, mir)):
            state = {"options": [card], "people": 2, "route": card["route"]}
            db.execute("UPDATE cases SET state=%s WHERE id=%s", (Jsonb(state), ident))

    both_calculating = Barrier(2)
    refresh_lock = Lock()
    refreshes = 0

    def refresh(db, cfg):
        nonlocal refreshes
        with refresh_lock:
            refreshes += 1
            simultaneous = refreshes <= 2
        if simultaneous:
            both_calculating.wait(timeout=5)
        return [nesvizh, mir]

    monkeypatch.setattr(catalog, "refresh", refresh)

    def pick(case, headers, card):
        result = client.post("/v1/messages", headers=headers, json={
            "operation": str(uuid4()), "text": f"pick:{card['key']}", "case": case, "lang": "ru",
        })
        assert result.status_code == 200, result.text

    with ThreadPoolExecutor(2) as pool:
        first_pick = pool.submit(pick, first, widget, nesvizh)
        second_pick = pool.submit(pick, second, pwa, mir)
        first_pick.result(timeout=12)
        second_pick.result(timeout=12)

    with store.connect() as db:
        group = combined.snapshot(db, {"id": first}, authorize=lambda ident: ident in {first, second})
        assert len(group["selected_departures"]) == 1
        pending = group["departure_conflict"]
        assert pending["existing"]["title"] == group["selected_departures"][0]["title"]
        assert {pending[key]["title"] for key in ("existing", "requested")} == {"Несвиж", "Мир"}
        assert db.execute("SELECT count(*) AS n FROM transfers").fetchone()["n"] == 1
        assert db.execute("SELECT count(*) AS n FROM inbox WHERE bot='web' AND NOT done").fetchone()["n"] == 0
    assert refreshes == 3
    for case, headers in ((first, widget), (second, pwa)):
        history = client.get(f"/v1/history?case={case}", headers=headers).json()
        assert {action["text"] for action in history["actions"]} == {f"Несвиж · {START}", f"Мир · {START}"}


def test_expiry_revokes_scope_and_preserves_independent_case(client):
    mir = selected("Мир", NEXT, "mir")
    first, widget = new_session(client, "widget")
    second, pwa = new_session(client, "pwa")
    assert link(client, widget, pwa, "pwa") == first
    with store.connect() as db:
        db.execute("UPDATE cases SET state=%s WHERE id=%s", (Jsonb({"chosen": mir}), second))
        allowed = {first, second}.__contains__
        group = combined.combine(db, first, second, store.config(db)["itinerary"], authorize=allowed)
        message_id = store.message(db, second, "ai", "Общий маршрут")
        combined.mark_message(db, message_id, group["id"])
        assert combined.can_read_scope(db, group["id"], authorize=allowed)
        assert not combined.can_read_scope(db, group["id"], authorize=lambda ident: ident == second)

    history_url = f"/v1/history?case={second}"
    assert [message["id"] for message in client.get(history_url, headers=pwa).json()["messages"]] == [message_id]

    with store.connect() as db:
        db.execute("DELETE FROM cases WHERE id=%s", (first,))
        assert combined.snapshot(db, {"id": second}, authorize=allowed) is None
        scope = db.execute("SELECT itinerary_id FROM combined_reply_scope WHERE message_id=%s",
                           (message_id,)).fetchone()
        assert scope == {"itinerary_id": None}
        assert not combined.can_read_scope(db, scope["itinerary_id"], authorize=allowed)
        assert db.execute("SELECT state FROM cases WHERE id=%s", (second,)).fetchone()["state"] == {
            "chosen": mir,
        }

    surviving = client.get(history_url, headers=pwa)
    assert surviving.status_code == 200, surviving.text
    assert surviving.json()["messages"] == []


def test_itinerary_migration_preserves_existing_choices_and_protects_scoped_replies(client):
    previous_revision = "0019_installation_identity"
    options = Config()
    options.set_main_option("script_location", str(store.ROOT / "migrations"))
    dsn = os.environ["VIAPOL_DATABASE_URL"]

    def downgrade():
        with migrate.startup_connection(dsn) as (connection, _):
            options.attributes["connection"] = connection
            command.downgrade(options, previous_revision)
            connection.commit()

    downgrade()
    nesvizh = selected("Несвиж", START, "nesvizh")
    mir = selected("Мир", NEXT, "mir")
    with store.connect() as db:
        first = insert_case(db, {"chosen": nesvizh})
        second = insert_case(db, {"chosen": mir})
        assert db.execute("SELECT version_num FROM alembic_version").fetchone()["version_num"] == previous_revision

    with migrate.startup_connection(dsn) as (connection, _):
        migrate.upgrade(connection)
        connection.commit()

    allowed = {first["id"], second["id"]}.__contains__
    with store.connect() as db:
        assert db.execute("SELECT state FROM cases WHERE id=%s", (first["id"],)).fetchone()["state"] == {
            "chosen": nesvizh,
        }
        group = combined.combine(db, first["id"], second["id"], store.config(db)["itinerary"], authorize=allowed)
        message_id = store.message(db, second["id"], "ai", "Общий маршрут")
        combined.mark_message(db, message_id, group["id"])

    with pytest.raises(DBAPIError, match="scoped replies cannot be preserved"):
        downgrade()

    with store.connect() as db:
        assert combined.snapshot(db, second, authorize=allowed) == group
        assert db.execute("SELECT version_num FROM alembic_version").fetchone()["version_num"] == "0020_combined_itineraries"
        assert db.execute("SELECT itinerary_id FROM combined_reply_scope WHERE message_id=%s",
                          (message_id,)).fetchone()["itinerary_id"] == group["id"]
