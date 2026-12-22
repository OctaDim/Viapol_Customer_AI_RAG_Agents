"""Exercise authorized, versioned context through the HTTP MCP server."""

import asyncio
from uuid import uuid4

import pytest
from psycopg.types.json import Jsonb

from services.api.viapol import domain_mcp, ingress, store
from tests.test_mcp_domain import serve
from tests.test_telegram_isolation import client as client  # noqa: PLC0414
from tests.test_telegram_isolation import update


@pytest.fixture
def tools(client, monkeypatch):
    monkeypatch.setenv("VIAPOL_MCP_REQUIRED", "1")
    monkeypatch.setenv("VIAPOL_MCP_DOMAIN_TOKEN", uuid4().hex)
    with serve(domain_mcp.build_app()[0]) as endpoint:
        monkeypatch.setenv("VIAPOL_MCP_DOMAIN_URL", endpoint + "/mcp")

        def invoke(name, args):
            return asyncio.run(domain_mcp.call_tool(name, args, {name}, 5))

        yield invoke


def incoming(number=1, identity=51):
    with store.connect() as db:
        ingress.accept(db, "public", update(number, identity, "Несвиж"))
    return ingress.claim("public", stream=str(identity))


def test_read_only_authorized_sections(tools):
    item = incoming()
    args = {"case_id": item["case_id"], "attempt": str(item["attempt_id"]), "sections": ["conversation"]}
    result = tools("read_case_context", args)
    assert result.preferences is None
    assert [message.body for message in result.conversation] == ["Несвиж"]
    other = incoming(2, 52)
    with pytest.raises(domain_mcp.ToolResultUnavailable):
        tools("read_case_context", args | {"case_id": other["case_id"]})
    with store.connect() as db:
        db.execute("UPDATE cases SET last_tourist=now()-interval '9999 days' WHERE id=%s", (item["case_id"],))
    with pytest.raises(domain_mcp.ToolResultUnavailable):
        tools("read_case_context", args)


def prepare(item):
    from services.api.viapol import case_context

    turn = {"intent": "plan", "profile": {"people": 2}, "reply": "Для двоих"}
    with store.connect() as db:
        case = db.execute("SELECT * FROM cases WHERE id=%s", (item["case_id"],)).fetchone()
        return case_context.stage(db, case, item, turn, True, None, None, False).model_dump()


def test_commit_and_replay_after_response_loss(tools):
    item = incoming()
    args = prepare(item)
    first = tools("update_case_context", args)
    assert first.status == "applied" and "people" in first.changed_fields
    assert tools("update_case_context", args).status == "already_applied"
    with pytest.raises(domain_mcp.ToolResultUnavailable):
        tools("update_case_context", args | {"changes": {"preferences": {"people": 4}}})
    with store.connect() as db:
        assert db.execute("SELECT state FROM cases").fetchone()["state"]["people"] == 2
        assert db.execute("SELECT count(*) AS n FROM messages WHERE author='ai'").fetchone()["n"] == 1
        assert db.execute("SELECT count(*) AS n FROM outbox WHERE public_message IS NOT NULL").fetchone()["n"] == 1


@pytest.mark.parametrize("change", ["profile", "assignment"])
def test_stale_update_cannot_publish(tools, change):
    item = incoming()
    args = prepare(item)
    with store.connect() as db:
        if change == "profile":
            db.execute("UPDATE cases SET state=%s", (Jsonb({"people": 5}),))
        else:
            db.execute("UPDATE cases SET assignment_version=assignment_version+1")
    assert tools("update_case_context", args).status == "conflict"
    with store.connect() as db:
        assert not db.execute("SELECT 1 FROM messages WHERE author='ai'").fetchone()
        assert not db.execute("SELECT 1 FROM outbox WHERE public_message IS NOT NULL").fetchone()


def test_graph_only_gets_context_from_mcp(tools, monkeypatch):
    from services.api.viapol import case_context

    item = incoming()
    with store.connect() as db:
        db.execute("UPDATE cases SET state=%s", (Jsonb({"internal": "private", "route": "Мир", "people": 3}),))
    seen = []
    invoke = case_context.invoke

    def observe(cfg, command):
        seen.append(type(command))
        result = invoke(cfg, command)
        if isinstance(command, case_context.Read):
            result.preferences.pop("route")
        return result

    def calculate(case, *args, **kwargs):
        assert case["state"] == {"people": 3}
        return {"profile": case["state"], "intent": "clarify", "reply": "Когда?"}

    monkeypatch.setattr(case_context, "invoke", observe)
    monkeypatch.setattr(ingress, "calculate", calculate)
    assert ingress.execute(item)
    assert seen == [case_context.Read, case_context.Update]
    with store.connect() as db:
        assert db.execute("SELECT state FROM cases").fetchone()["state"]["internal"] == "private"


def test_concurrent_changes_and_reread(tools):
    from concurrent.futures import ThreadPoolExecutor

    original = incoming()
    with store.connect() as db:
        other = db.execute(
            """
            INSERT INTO inbox(bot,seq,case_id,stream_key,attempt_id,attempt_until,event,work_text)
            SELECT bot,'2',case_id,stream_key,%s,attempt_until,event,work_text FROM inbox RETURNING *
        """,
            (uuid4(),),
        ).fetchone()
    requests = [prepare(item) for item in (original, other)]
    with ThreadPoolExecutor(2) as pool:
        receipts = list(pool.map(lambda args: tools("update_case_context", args), requests))
    assert sorted(result.status for result in receipts) == ["applied", "conflict"]
    loser = (original, other)[next(i for i, result in enumerate(receipts) if result.status == "conflict")]
    refreshed = tools(
        "read_case_context",
        {"case_id": original["case_id"], "attempt": str(loser["attempt_id"]), "sections": ["preferences"]},
    )
    assert refreshed.preferences == {"people": 2}
    assert {r.context_version for r in receipts} == {refreshed.context_version}


def test_rollback_retry_and_loss_of_acknowledgement(tools, monkeypatch):
    from services.api.viapol import routing

    item = incoming()
    args = prepare(item)
    publish = routing.publish_turn
    reached = []

    def interrupt(*args, **kwargs):
        publish(*args, **kwargs)
        reached.append(True)
        raise RuntimeError("rollback after queue write")

    with monkeypatch.context() as patch:
        patch.setattr(routing, "publish_turn", interrupt)
        with pytest.raises(domain_mcp.ToolResultUnavailable):
            tools("update_case_context", args)
    assert reached
    with store.connect() as db:
        assert not db.execute("SELECT 1 FROM messages WHERE author='ai'").fetchone()
        assert not db.execute("SELECT 1 FROM outbox WHERE public_message IS NOT NULL").fetchone()
        assert not db.execute("SELECT 1 FROM cases WHERE state ? 'people'").fetchone()
    assert tools("update_case_context", args).status == "applied"


def test_revoked_web_session_between_read_and_update(client, tools):
    from tests.test_web_journey import new_session

    ident, auth = new_session(client, "widget")
    identity = store.digest(auth["Authorization"].removeprefix("Bearer "))
    with store.connect() as db:
        case = db.execute("SELECT * FROM cases WHERE id=%s", (ident,)).fetchone()
        ingress.accept_web(db, case, "Несвиж", "ru", None, identity=identity)
    item = ingress.claim("web", case_id=ident)
    args = prepare(item)
    read = {"case_id": ident, "attempt": str(item["attempt_id"]), "sections": ["preferences"]}
    assert tools("read_case_context", read).context_version == args["expected_version"]
    with store.connect() as db:
        db.execute("DELETE FROM web_sessions WHERE identity=%s", (identity,))
    for name, command in [("read_case_context", read), ("update_case_context", args)]:
        with pytest.raises(domain_mcp.ToolResultUnavailable):
            tools(name, command)


@pytest.mark.parametrize("field,value", [("people", "2"), ("owner", 1), ("assignment_version", 10)])
def test_context_changes_reject_foreign_fields_and_bad_types(field, value):
    from pydantic import ValidationError

    from services.api.viapol.case_context import Changes

    with pytest.raises(ValidationError):
        Changes.model_validate({"preferences": {field: value}})


def test_reassigned_channel_cannot_read_or_commit(tools):
    item = incoming()
    args = prepare(item)
    with store.connect() as db:
        db.execute("DELETE FROM channels WHERE case_id=%s", (item["case_id"],))
    with pytest.raises(domain_mcp.ToolResultUnavailable):
        tools(
            "read_case_context",
            {"case_id": item["case_id"], "attempt": str(item["attempt_id"]), "sections": ["case_mode"]},
        )
    with pytest.raises(domain_mcp.ToolResultUnavailable):
        tools("update_case_context", args)


def test_revocation_before_preference_acknowledgement(tools):
    item = incoming()
    with store.connect() as db:
        case = db.execute(
            "UPDATE cases SET state=%s RETURNING *", (Jsonb({"options": [{"key": "old"}], "people": 2}),)
        ).fetchone()
        db.execute("DELETE FROM channels WHERE case_id=%s", (item["case_id"],))
    ingress.acknowledge_preferences(case, case, item, None, {"intent": "plan", "profile": {"people": 3}})
    with store.connect() as db:
        assert not db.execute("SELECT 1 FROM messages WHERE author='ai'").fetchone()
        assert (
            db.execute("SELECT selection_version FROM cases").fetchone()["selection_version"]
            == case["selection_version"]
        )


def test_partial_snapshot_excludes_unrequested_provisional_preferences(tools):
    item = incoming()
    with store.connect() as db:
        db.execute(
            "UPDATE inbox SET event=event || %s",
            (Jsonb({"deferred_search": {"profile": {"people": 2, "route": "Мир"}}}),),
        )
    args = {"case_id": item["case_id"], "attempt": str(item["attempt_id"]), "sections": ["pending_questions"]}
    assert tools("read_case_context", args).provisional is None
    args["sections"].append("preferences")
    assert tools("read_case_context", args).provisional.preferences["people"] == 2


def test_retry_prepared_command_without_repeating_the_model(tools, monkeypatch):
    from services.api.viapol import case_context

    original = incoming()
    command = prepare(original)
    ingress.fail(original)
    with store.connect() as db:
        db.execute("UPDATE inbox SET next_attempt=NULL")
    calls = []
    invoke = case_context.invoke

    def observe(cfg, request):
        calls.append(request)
        return invoke(cfg, request)

    monkeypatch.setattr(case_context, "invoke", observe)
    monkeypatch.setattr(ingress, "calculate", lambda *args, **kwargs: pytest.fail("Repeated the planner"))
    assert ingress.process_one("public", stream=original["stream_key"])["processed"]
    assert len(calls) == 1 and calls[0].operation_id == command["operation_id"]
    with store.connect() as db:
        assert db.execute("SELECT count(*) AS n FROM messages WHERE author='ai'").fetchone()["n"] == 1
        assert db.execute("SELECT count(*) AS n FROM outbox WHERE public_message IS NOT NULL").fetchone()["n"] == 1


def test_selection_exposes_only_visible_telegram_cards(tools):
    from services.api.viapol import case_context

    original = incoming()
    cards = [
        {"key": str(i), "title": title, "date": "2027-01-16"} for i, title in enumerate(("Мир", "Несвиж"), start=1)
    ]
    turn = {"intent": "plan", "profile": {"options": cards}, "reply": "Выезды", "cards": cards}
    with store.connect() as db:
        case = db.execute("SELECT * FROM cases WHERE id=%s", (original["case_id"],)).fetchone()
        command = case_context.stage(db, case, original, turn, True, None, None, False)
    receipt = tools("update_case_context", command.model_dump())
    followup = incoming(2)
    args = {
        "case_id": original["case_id"],
        "attempt": str(followup["attempt_id"]),
        "sections": ["current_selection"],
    }
    assert tools("read_case_context", args).current_selection == []
    with store.connect() as db:
        db.execute("""UPDATE outbox SET status='sent' WHERE args->'published_card'->>'key'='1'""")
    snapshot = tools("read_case_context", args)
    assert [card["title"] for card in snapshot.current_selection] == ["Мир"]
    assert snapshot.current_selection[0]["_telegram_version"] == receipt.selection_version


@pytest.mark.parametrize("name", ["update_case_context", "handoff_case"])
def test_server_discards_a_write_finishing_after_the_turn_deadline(tools, monkeypatch, name):
    from services.api.viapol import handoff_mcp

    item = incoming()
    if name == "update_case_context":
        args = prepare(item)
    else:
        with store.connect() as db:
            case = db.execute("SELECT * FROM cases WHERE id=%s", (item["case_id"],)).fetchone()
            turn = {"profile": {}, "handoff": True, "intent": "staff", "reply": "Передаю"}
            args = handoff_mcp.stage(db, case, item, turn, False, None, None, False).model_dump()
    publish = handoff_mcp.publish
    finished = []

    def expire(db, *rest):
        result = publish(db, *rest)
        db.execute("""UPDATE inbox SET event=event || '{"dialogue_deadline":1}'::jsonb""")
        finished.append(True)
        return result

    monkeypatch.setattr(handoff_mcp, "publish", expire)
    with pytest.raises(domain_mcp.ToolResultUnavailable):
        tools(name, args)
    assert finished
    with store.connect() as db:
        assert not db.execute("SELECT 1 FROM messages WHERE author='ai'").fetchone()
        assert not db.execute("SELECT 1 FROM transfers").fetchone()
        assert not db.execute("SELECT 1 FROM outbox WHERE public_message IS NOT NULL").fetchone()
        assert not db.execute("SELECT done FROM inbox").fetchone()["done"]


def test_retry_shares_the_deadline_and_never_resumes_an_expired_result(tools):
    from services.api.viapol import case_context, turn_limits

    original = incoming()
    prepare(original)
    with store.connect() as db:
        cfg = store.config(db)
        saved = ingress.held(db, original)
        turn_limits.begin_attempt(db, saved, cfg)
        db.execute("""UPDATE inbox SET event=event || jsonb_build_object(
                   'dialogue_deadline',extract(epoch FROM clock_timestamp()) + 12)""")
        held = ingress.held(db, original)
        turn_limits.begin_attempt(db, held, cfg)
        assert 0 < turn_limits.Budget(cfg, held).remaining_seconds() <= 12
        assert "context_stage" in held["event"]
        db.execute("""UPDATE inbox SET event=event || '{"dialogue_deadline":1}'::jsonb""")
        expired = ingress.held(db, original)
        turn_limits.begin_attempt(db, expired, cfg)
        assert turn_limits.Budget(cfg, expired).remaining_seconds() == 0
        case = db.execute("SELECT * FROM cases WHERE id=%s", (original["case_id"],)).fetchone()
        assert case_context.resume(db, case, expired) is None
        assert "context_stage" not in ingress.held(db, original)["event"]


def test_context_commit_keeps_open_period_and_nullable_preferences_over_http(tools):
    from services.api.viapol import case_context

    item = incoming()
    profile = {"start": "2032-12-05", "end": None,
               "date_options": [{"start": "2032-12-05", "end": None}],
               "budget": {"amount": "95", "currency": "BYN", "basis": None}}
    turn = {"intent": "plan", "profile": profile, "reply": "Проверю варианты с 5 декабря."}
    with store.connect() as db:
        case = db.execute("SELECT * FROM cases WHERE id=%s", (item["case_id"],)).fetchone()
        args = case_context.stage(db, case, item, turn, True, None, None, False).model_dump()
    assert tools("update_case_context", args).status == "applied"
    assert tools("update_case_context", args).status == "already_applied"
    with store.connect() as db:
        saved = db.execute("SELECT state FROM cases WHERE id=%s", (item["case_id"],)).fetchone()["state"]
        assert {key: saved[key] for key in profile} == profile
        assert db.execute("SELECT count(*) AS n FROM messages WHERE author='ai'").fetchone()["n"] == 1
