"""Historical itinerary data retains its original permissions after U2."""

import os

import pytest
from alembic import command
from alembic.config import Config
from psycopg.types.json import Jsonb
from sqlalchemy.exc import DBAPIError

from services.api.viapol import availability, migrate, routing, store
from tests.test_confirm_departure import NEXT, START, row
from tests.test_telegram_isolation import client as client  # noqa: PLC0414
from tests.test_web_journey import legacy_schema, new_session, second_case


def archive(db, *cases):
    ident = db.execute("INSERT INTO combined_itineraries DEFAULT VALUES RETURNING id").fetchone()["id"]
    for case in cases:
        db.execute("INSERT INTO combined_itinerary_members VALUES (%s,%s)", (case, ident))
    message = store.message(db, cases[-1], "ai", "Прежний совмещённый маршрут")
    db.execute("INSERT INTO combined_reply_scope VALUES (%s,%s)", (message, ident))
    return ident, message


def test_expiry_revokes_archived_reply_without_affecting_surviving_case(client):
    first, pwa = new_session(client, "pwa")
    second = second_case(pwa, "pwa")
    _, alone = new_session(client, "pwa")
    mir = row(NEXT) | {"title": "Мир", "route": "Мир"}
    with store.connect() as db:
        db.execute("UPDATE cases SET state=%s WHERE id=%s", (Jsonb({"chosen": mir}), second))
        ident, message = archive(db, first, second)

    history_url = f"/v1/history?case={second}"
    assert [item["id"] for item in client.get(history_url, headers=pwa).json()["messages"]] == [message]
    assert client.get(history_url, headers=alone).status_code == 403

    with store.connect() as db:
        db.execute("DELETE FROM cases WHERE id=%s", (first,))
        assert db.execute("SELECT itinerary_id FROM combined_reply_scope WHERE message_id=%s",
                          (message,)).fetchone() == {"itinerary_id": None}
        assert not db.execute("SELECT 1 FROM combined_itineraries WHERE id=%s", (ident,)).fetchone()
    history = client.get(history_url, headers=pwa).json()
    assert history["messages"] == []
    with store.connect() as db:
        assert db.execute("SELECT state FROM cases WHERE id=%s", (second,)).fetchone()["state"] == {"chosen": mir}


def test_migration_retires_active_selection_and_preserves_bookings_and_reply_scope(client, monkeypatch):
    options = Config()
    options.set_main_option("script_location", str(migrate.DIRECTORY))
    dsn = os.environ["VIAPOL_DATABASE_URL"]

    def downgrade(revision):
        with migrate.startup_connection(dsn) as (connection, _):
            options.attributes["connection"] = connection
            command.downgrade(options, revision)
            connection.commit()

    token = "legacy-pwa-origin"
    identity = store.digest(token)
    pwa = {"Authorization": "Bearer " + token}
    with legacy_schema(monkeypatch, "0021_remove_manual_settings"):
        chosen = row(START) | {"title": "Несвиж"}
        with store.connect() as db:
            first, second = [row["id"] for row in db.execute("INSERT INTO cases(lang) VALUES ('ru'),('ru') RETURNING id")]
            db.execute("INSERT INTO web_sessions VALUES (%s,'pwa')", (identity,))
            db.execute("INSERT INTO channels VALUES ('web',%s,%s)", (identity, second))
            db.execute("INSERT INTO memberships VALUES ('web',%s,%s)", (identity, first))
            db.execute("INSERT INTO settings(value) VALUES (%s)", (Jsonb(store.initial_settings()),))
            ident, message = archive(db, first, second)
            state = {"chosen": chosen, "people": 2, "combine": True, "selected_departures": [chosen],
                     "options_scope": ident, "options": [chosen]}
            db.execute("UPDATE cases SET state=%s WHERE id=%s", (Jsonb(state), second))
            db.execute("INSERT INTO bookings(case_id,status,number,departure) VALUES (%s,'booked','fixture',%s)",
                       (second, Jsonb(chosen)))
            cfg = store.config(db)
            cfg["itinerary"]["minimum_connection_minutes"] = 45
            cfg["exchange_rates"] = {"endpoint": "https://fixture.invalid/rates"}
            cfg["timeouts"]["exchange_rates_seconds"] = 7
            db.execute("UPDATE settings SET value=%s", (Jsonb(cfg),))
        with pytest.raises(DBAPIError, match="scoped replies cannot be preserved"):
            downgrade("0019_installation_identity")
        store.setup()
        with store.connect() as db:
            assert migrate.revisions(db) == [migrate.head()]
            state = db.execute("SELECT state FROM cases WHERE id=%s", (second,)).fetchone()["state"]
            assert state == {"chosen": chosen, "people": 2, "archived_selections": [chosen]}
            assert db.execute("SELECT departure FROM bookings WHERE case_id=%s", (second,)).fetchone() == {
                "departure": chosen,
            }
            cfg = store.config(db)
            assert cfg["itinerary"] == store.local_defaults(include_local=False)["itinerary"]
            assert "minimum_connection_minutes" not in cfg["itinerary"]
            assert "exchange_rates" not in cfg and "exchange_rates_seconds" not in cfg["timeouts"]
            cfg["staff"]["telegram_ids"] = [700]
            db.execute("UPDATE settings SET value=%s", (Jsonb(cfg),))
            store.sync_staff(db, cfg)
            case = db.execute("SELECT * FROM cases WHERE id=%s", (second,)).fetchone()
            routing.handoff(db, case, state, "/staff")
            availability.deliver_pending(db, cfg, [700])
            summary, = db.execute("""
                SELECT args->>'text' AS body FROM outbox WHERE bot='staff' AND target=700 AND transfer IS NOT NULL
            """).fetchall()
            assert "Несвиж" in summary["body"] and "Совместный маршрут" not in summary["body"]
        history = client.get(f"/v1/history?case={second}", headers=pwa).json()
        assert message in {item["id"] for item in history["messages"]}
        assert history["options"] == []
        with pytest.raises(RuntimeError, match="Restore a verified database snapshot"):
            downgrade("0022_retire_catalog_options")
