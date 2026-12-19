"""Exercise the trusted recheck-to-handoff link through the domain MCP server."""

import pytest
from psycopg.types.json import Jsonb

from services.api.viapol import (
    case_context,
    dialogue,
    domain_mcp,
    handoff_mcp,
    ingress,
    store,
)
from tests.test_case_context import client as client  # noqa: PLC0414
from tests.test_case_context import tools as tools  # noqa: PLC0414
from tests.test_telegram_isolation import update

ROW = {"url": "https://viapol.by/nesvizh.htm", "key": "7", "date": "2032-01-03",
       "start_time": "08:30", "seats": "3", "price": "180 BYN", "price_basis": "person",
       "checked": "2031-12-31T16:30:00+03:00", "cached": False, "source": "https://viapol.by/",
       "title": "Несвиж"}


def setup(monkeypatch, observed=ROW):
    card = dialogue._option(ROW)
    with store.connect() as db:
        case = store.channel_case(db, "telegram", "51", "ru")
        state = {"options": [card], "start": card["date"], "people": 2}
        db.execute("UPDATE cases SET state=%s", (Jsonb(state),))
        ingress.accept(db, "public", update(1, 51, "pick:" + card["key"]))
    calls = []

    def refresh(query):
        calls.append(query)
        return domain_mcp.CatalogResult.model_validate({"rows": [observed], "complete_sources": [ROW["source"]]})

    monkeypatch.setattr(domain_mcp, "catalog_for_period", refresh)
    return ingress.claim("public"), case["id"], card, calls


@pytest.mark.parametrize("change", ["none", "missing", "foreign", "time", "people", "fare", "card", "source"])
def test_recheck_binds_the_exact_reservation_and_receipt(tools, monkeypatch, change):
    item, ident, card, calls = setup(monkeypatch)
    with store.connect() as db:
        case = db.execute("SELECT * FROM cases").fetchone()
    with case_context.authorized_reads(case, item):
        result = dialogue.catalog_workflow.recheck({"cfg": store.local_defaults(include_local=False)}, card)
    assert result.verification_id and len(calls) == 1
    chosen = dialogue._option(result.match.model_dump(), case["state"])
    profile = case["state"] | {"chosen": chosen}
    if change in ("time", "fare", "card", "source"):
        chosen.update({"time": {"start_time": "09:45"}, "fare": {"price": "200 BYN"},
                       "card": {"key": "other"}, "source": {"source": "https://other.invalid"}}[change])
    if change == "people":
        profile["people"] = 4
    turn = {"handoff": True, "profile": profile, "intent": "choose", "reply": "Передаю",
            "verification_id": result.verification_id}
    with store.connect() as db:
        key = handoff_mcp.stage(db, case, item, turn, False, None, None, False).model_dump()
    assert key["case"] == ident
    if change == "missing":
        key.pop("verification_id")
    elif change == "foreign":
        key["verification_id"] = "f" * 32
    if change == "none":
        receipt = tools("handoff_case", key)
        assert tools("handoff_case", key) == receipt
        with pytest.raises(domain_mcp.ToolResultUnavailable):
            tools("handoff_case", key | {"verification_id": "a" * 32})
    else:
        with pytest.raises(domain_mcp.ToolResultUnavailable):
            tools("handoff_case", key)
    with store.connect() as db:
        assert db.execute("SELECT count(*) AS n FROM transfers").fetchone()["n"] == int(change == "none")


def test_recheck_again_after_price_consent(tools, monkeypatch):
    item, ident, _, calls = setup(monkeypatch, ROW | {"price": "200 BYN"})
    assert ingress.execute(item)
    with store.connect() as db:
        answer = db.execute("SELECT body FROM messages WHERE author='ai'").fetchone()["body"]
        assert "180" in answer and "200" in answer
        assert not db.execute("SELECT 1 FROM transfers").fetchone()
        token = db.execute("SELECT state FROM cases").fetchone()["state"]["fare_change"]["token"]
        ingress.accept(db, "public", update(2, 51, "/fare accept " + token))
    assert ingress.process_one("public", case_id=ident)["processed"]
    assert len(calls) == 2
    with store.connect() as db:
        assert db.execute("SELECT state FROM cases").fetchone()["state"]["chosen"]["price"] == "200 BYN"


def test_saved_departure_is_an_open_staff_question(tools, monkeypatch):
    item, _, _, _ = setup(monkeypatch, ROW | {"cached": True})
    assert ingress.execute(item)
    with store.connect() as db:
        case = db.execute("SELECT * FROM cases").fetchone()
        assert case["mode"] == "waiting" and "chosen" not in case["state"]
        assert case["state"]["unconfirmed_departure"]["checked"] == ROW["checked"]
        assert ROW["checked"] in db.execute("SELECT body FROM messages WHERE author='ai'").fetchone()["body"]


def test_newer_check_replaces_an_earlier_token(tools, monkeypatch):
    item, _, card, _ = setup(monkeypatch)
    with store.connect() as db:
        case = db.execute("SELECT * FROM cases").fetchone()
        cfg = store.config(db)
    with case_context.authorized_reads(case, item):
        old = dialogue.catalog_workflow.recheck({"cfg": cfg}, card)
        fresh = dialogue.catalog_workflow.recheck({"cfg": cfg}, card)
    assert old.verification_id != fresh.verification_id
    turn = {"handoff": True, "profile": case["state"] | {"chosen": dialogue._option(old.match.model_dump(), case["state"])},
            "intent": "choose", "reply": "Передаю", "verification_id": old.verification_id}
    with store.connect() as db:
        key = handoff_mcp.stage(db, case, item, turn, False, None, None, False)
    with pytest.raises(domain_mcp.ToolResultUnavailable):
        tools("handoff_case", key.model_dump())
    with store.connect() as db:
        assert not db.execute("SELECT 1 FROM transfers").fetchone()


def test_direct_contact_does_not_use_catalogue(tools, monkeypatch):
    monkeypatch.setattr(domain_mcp, "catalog_for_period", lambda _: pytest.fail("Unexpected recheck"))
    with store.connect() as db:
        ingress.accept(db, "public", update(1, 51, "/staff"))
    assert ingress.process_one("public")["processed"]
    with store.connect() as db:
        receipt = db.execute("SELECT event FROM inbox").fetchone()["event"]["staff_handoff_receipt"]
        assert receipt["verification_id"] is None
