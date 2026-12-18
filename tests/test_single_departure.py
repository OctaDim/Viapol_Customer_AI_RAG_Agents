from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

from psycopg.types.json import Jsonb

from services.api.viapol import catalog, dialogue, store
from tests.test_confirm_departure import START, row
from tests.test_telegram_isolation import client as client  # noqa: PLC0414
from tests.test_web_journey import new_session


def test_obsolete_combination_and_two_quick_picks_leave_one_selection(client, monkeypatch):
    case, widget = new_session(client, "widget")
    other, pwa = new_session(client, "pwa")
    nesvizh = row(START)
    mir = nesvizh | {"key": "20", "title": "Мир", "route": "Мир", "url": "https://viapol.by/mir.htm"}
    options = [dialogue._option(item) for item in (nesvizh, mir)]
    with store.connect() as db:
        db.execute("UPDATE cases SET state=%s WHERE id=%s", (Jsonb({"people": 2, "start": START, "options": options}), case))
    retired_status = client.post(f"/v1/cases/{case}/combine?source={other}", headers=pwa).status_code
    assert retired_status == 404
    monkeypatch.setattr(catalog, "refresh", lambda *args: [nesvizh, mir])

    def select(card):
        return client.post("/v1/messages", headers=widget, json={
            "case": case, "lang": "ru", "text": "pick:" + card["key"], "operation": str(uuid4()),
        })

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert all(response.is_success for response in pool.map(select, options))
    with store.connect() as db:
        state = db.execute("SELECT state FROM cases WHERE id=%s", (case,)).fetchone()["state"]
        assert state["chosen"]["url"] in {item["url"] for item in options}
        assert db.execute("SELECT count(*) AS n FROM transfers").fetchone()["n"] == 1
        assert db.execute("SELECT state FROM cases WHERE id=%s", (other,)).fetchone()["state"] == {}
