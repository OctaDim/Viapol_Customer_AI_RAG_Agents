"""Reproduce controlled failures without inferring causes of past conversations."""
import json
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from services.api.viapol import (
    assessment,
    clarifications,
    dialogue,
    ingress,
    privacy,
    store,
)
from tests.test_model_privacy import audit_results, openai_turn, provider
from tests.test_selection_privacy import DIALOGUES
from tests.test_telegram_isolation import client as client  # noqa: PLC0414 - pytest fixture
from tests.test_telegram_isolation import update


@pytest.mark.parametrize(("number", "reason"), [
    (15, "question_repeated"), (19, "known_parameter"),
    (20, "wrong_type"), (21, "unsupported_claim"),
])
def test_controlled_rejections(monkeypatch, caplog, number, reason):
    sample = next(d for d in DIALOGUES if d["number"] == number)
    t = openai_turn()
    text = sample["turns"][-1] if number in (20, 21) else sample["turns"][1]
    t.update(text=text, lang=sample["language"], intent="plan",
             model_messages=[(text, t["model_messages"][0][1])])
    monkeypatch.setattr(privacy, "entity_spans", lambda *_: [])
    if number in (15, 19):
        if number == 15:
            question = {"question": "Что вас интересует?", "missing": ["interests"]}
            t["profile"]["pending_clarification"] = question
        else:
            t["profile"]["people"] = 1
            question = {"question": "How many people are travelling?", "missing": ["people"]}
        with provider(monkeypatch, answer=json.dumps(question)):
            assert not clarifications.ask(t, "Explore trip options")["primary_answer"]
    elif number == 20:
        with provider(monkeypatch, answer='{"intent":"program","people":"private-value"}'):
            assert dialogue.interpret_telegram(t)["intent"] == "model_unavailable"
    else:
        row = assessment.Match(ref="a", condition=1, status="confirmed", quote=1)
        with provider(monkeypatch, answer='{"supported":false}'):
            assert not assessment.verify(t, [{"id": 1}], [{"ref": "a", "evidence": "Билет в музей"}],
                                         {"a": {1: row}})
    results = audit_results(caplog)
    assert reason in results
    assert results.index("received") < results.index(reason)
    assert "private-value" not in caplog.text and text not in caplog.text


def test_parallel_identical_inputs_survive_restart_and_delivery(client, monkeypatch, caplog):
    from psycopg.types.json import Jsonb

    from services.api.viapol.delivery import expire_cases
    from tests.test_admin_lifecycle import OPERATOR

    monkeypatch.setattr(privacy, "entity_spans", lambda *_: [])
    text = "Посоветуйте поездку с детьми"
    with store.connect() as db:
        cfg = store.config(db)
        cfg["models"] = openai_turn()["cfg"]["models"]
        revision = db.execute("UPDATE settings SET value=%s,revision=revision+1 RETURNING revision",
                              (Jsonb(cfg),)).fetchone()["revision"]
        db.execute("INSERT INTO accounts(login,password,role) VALUES (%s,%s,'admin')",
                   (OPERATOR[0], store.password_hash(OPERATOR[1])))
        for seq in (41, 42):
            event = update(seq, seq, text) | {"diagnostics": {"injected": "private-value"}}
            assert ingress.accept(db, "public", event)
            assert not ingress.accept(db, "public", event)
        cases = {r["seq"]: r["case_id"] for r in db.execute("SELECT seq,case_id FROM inbox")}
    first = ingress.claim("public", stream="41")
    ingress.fail(first)
    with store.connect() as db:
        db.execute("UPDATE inbox SET next_attempt=NULL")
    store.setup()
    from contextvars import ContextVar
    stream: ContextVar[str] = ContextVar("test_stream")
    barrier = Barrier(2)

    def respond(body):
        if body["model"] == "gpt-6.3-astra":
            barrier.wait(timeout=10)
            if stream.get() == "41":
                raise TimeoutError("private-value")
        if stream.get() == "42":
            return '{"intent":"plan","private-value":true}'
        return '{"intent":"clarify","clarification":{"missing":["people"],"question":"Сколько вас?"}}'

    with provider(monkeypatch, answer=respond), ThreadPoolExecutor(2) as pool:
        def run(seq):
            stream.set(seq)
            ingress.run_stream("public", seq)
        list(pool.map(run, cases))
    with store.connect() as db:
        rows = {r["seq"]: r for r in db.execute("SELECT seq,event,done FROM inbox")}
        assert all(r["done"] for r in rows.values())
        db.execute("UPDATE cases SET admin_delivered_at=now() WHERE id=%s", (cases["41"],))
    for seq, reason, outcome, attempts in (("41", "timeout", "answered", 2),
                                           ("42", "extra_field", "unavailable", 1)):
        history = rows[seq]["event"].get("diagnostics", {})
        assert "private-value" not in str(history)
        assert len(history["attempts"]) == attempts
        steps = history["attempts"][-1]["steps"]
        assert reason in [s["result"] for s in steps]
        assert ("extra_field" if seq == "41" else "timeout") not in [s["result"] for s in steps]
        assert history["publication"]["result"] == outcome
        assert history["publication"]["message"] > 0
        calls = [s for s in steps if s["kind"] == "call"]
        assert calls[0]["role"] == "controller"
        assert all(s["settings_revision"] == revision for s in calls)
        assert any(s["role"] == "primary" and s["model"] == "gpt-6.3-astra" for s in calls)
        assert all(s["remaining"] > 0 and s["duration"] >= 0 for s in calls)
    assert "private-value" not in caplog.text and text not in caplog.text
    path = f"/admin/cases/{cases['41']}/diagnostics"
    assert client.get(path).status_code == 401
    assert client.get(f"/admin/cases/{cases['42']}/diagnostics", auth=OPERATOR).status_code == 404
    detail = client.get(path, auth=OPERATOR).raise_for_status().json()
    assert len(detail) == 1 and len(detail[0]["attempts"]) == 2
    assert text not in str(detail)
    assert detail[0]["publication"]["source"] == "fallback"
    assert detail[0]["deliveries"] == []
    base = "/internal/telegram/public"
    failed = False
    for _ in range(15):
        command = client.post(base + "/next").json()
        if not command:
            break
        target = f"{base}/{command['id']}"
        lease = {"lease": command["lease"]}
        if not client.post(target + "/begin", json=lease).json()["send"]:
            continue
        with store.connect() as db:
            message = db.execute("SELECT public_message FROM outbox WHERE id=%s",
                                 (command["id"],)).fetchone()["public_message"]
        if not failed and message == detail[0]["publication"]["message"]:
            failed = True
            for _ in range(2):
                assert client.post(target + "/fail", json=lease | {"outcome": "retry"}).json()["recorded"]
            with store.connect() as db:
                db.execute("UPDATE outbox SET deadline=NULL WHERE id=%s", (command["id"],))
        else:
            for _ in range(2):
                client.post(target + "/ack", json=lease | {"message_id": 987}).raise_for_status()
    assert failed
    store.setup()
    updated = client.get(path, auth=OPERATOR).raise_for_status().json()
    assert updated[0]["publication"] == detail[0]["publication"]
    assert [s["result"] for s in updated[0]["deliveries"]] == ["delivery_failed", "delivered"]
    with store.connect() as db:
        db.execute("UPDATE accounts SET enabled=false WHERE login=%s", (OPERATOR[0],))
    assert client.get(path, auth=OPERATOR).status_code in {401, 403}
    with store.connect() as db:
        db.execute("UPDATE accounts SET enabled=true WHERE login=%s", (OPERATOR[0],))
    with store.connect() as db:
        db.execute("UPDATE cases SET last_tourist=now()-interval '400 days' WHERE id=%s", (cases["41"],))
    assert client.get(path, auth=OPERATOR).status_code == 404
    with store.connect() as db:
        assert expire_cases(db, store.config(db)) == 1
        assert not db.execute("SELECT 1 FROM inbox WHERE seq='41'").fetchone()
        assert db.execute("SELECT 1 FROM inbox WHERE seq='42'").fetchone()


@pytest.mark.parametrize(("data", "reason"), [
    ("{", "invalid_json"),
    ('{}', "missing_field"),
    ('{"intent":"plan","private-name":"private-value"}', "extra_field"),
    ('{"intent":"plan","people":"1"}', "wrong_type"),
    ('{"intent":"plan","people":0}', "invalid_value"),
])
def test_schema_diagnostics_are_specific_and_private(monkeypatch, caplog, data, reason):
    monkeypatch.setattr(privacy, "entity_spans", lambda *_: [])
    t = openai_turn()
    with provider(monkeypatch, answer=data):
        result = dialogue.interpret_telegram(t)
    assert result["profile"] == {}
    assert reason in audit_results(caplog)
    assert "private-" not in caplog.text


@pytest.mark.parametrize("reason", ["model_limit", "tool_limit", "repeat_limit", "deadline", "insufficient_time"])
def test_refusal_before_launch_is_not_a_timeout(monkeypatch, caplog, reason):
    from types import SimpleNamespace

    from services.api.viapol import turn_limits

    t = openai_turn()
    with provider(monkeypatch) as calls, turn_limits.scope(t["cfg"]) as budget:
        if reason == "model_limit":
            budget.used["models"] = budget.models
            assert not turn_limits.invoke(dialogue._call_model, t["cfg"], "primary", "instruction", "content")
        elif reason == "tool_limit":
            budget.used["reads"] = budget.maximum
            with pytest.raises(turn_limits.Reached):
                budget.tool("read_catalog")
        elif reason == "repeat_limit":
            with pytest.raises(turn_limits.Reached):
                budget.proposals([SimpleNamespace(id="program", tool="read_program", arguments={}, depends_on=[])] * 3)
        else:
            budget.deadline = budget.started + (0 if reason == "deadline" else 0.05)
            assert not dialogue._call_model(t["cfg"], "primary", "instruction", "content")
    assert not calls and reason in audit_results(caplog)
    assert "timeout" not in audit_results(caplog)


def test_controller_and_double_failure_are_separate_outcomes(client, monkeypatch):
    from tests.test_model_privacy import configure_telegram_models

    configure_telegram_models()
    monkeypatch.setattr(privacy, "entity_spans", lambda *_: [])
    for seq, options in [(51, {"verdict": "BLOCK"}), (52, {"primary_ok": False, "fallback_ok": False})]:
        with provider(monkeypatch, **options):
            client.post("/internal/telegram/public/updates", json=update(seq, seq, "Хочу в Минск")).raise_for_status()
        with store.connect() as db:
            history = db.execute("SELECT event->'diagnostics' AS h FROM inbox WHERE seq=%s",
                                 (str(seq),)).fetchone()["h"]
        assert history["publication"]["result"] == "unavailable"
        assert history["publication"]["source"] == "api"
        steps = history["attempts"][0]["steps"]
        if seq == 51:
            assert "controller_refused" in [s["result"] for s in steps]
            assert {s["role"] for s in steps if s["kind"] == "call"} == {"controller"}
        else:
            assert [s["role"] for s in steps if s["result"] == "provider_unavailable"] == ["primary", "fallback"]
            assert steps[-1]["result"] == "both_failed"
        assert "SYNTHETIC_SECRET_IN_ERROR" not in str(history)


def test_admin_refuses_invalid_history_before_serialization(client):
    from psycopg.types.json import Jsonb

    from tests.test_admin_lifecycle import OPERATOR

    with store.connect() as db:
        db.execute("INSERT INTO accounts(login,password,role) VALUES (%s,%s,'admin')",
                   (OPERATOR[0], store.password_hash(OPERATOR[1])))
        ingress.accept(db, "public", update(61, 61, "Вопрос о программе"))
        case = db.execute("UPDATE cases SET admin_delivered_at=now() RETURNING id").fetchone()["id"]
    path = f"/admin/cases/{case}/diagnostics"
    assert client.get(path, auth=OPERATOR).json() == []
    for history in ({"attempts": [{"started": "1"}]}, {"attempts": [{"started": -1}]},
                    {"attempts": [{}]}, {"attempts": [], "extra": "private-value"},
                    {"publication": {"result": "private-value", "time": 0}},
                    {"publication": {"result": "answered", "message": 999999, "time": 0}}):
        with store.connect() as db:
            db.execute("UPDATE inbox SET event=jsonb_set(event,'{diagnostics}',%s)", (Jsonb(history),))
        response = client.get(path, auth=OPERATOR)
        assert response.status_code == 500
        assert "private-value" not in response.text


def test_network_failure_has_its_own_code(monkeypatch, caplog):
    import httpx

    def disconnected(body):
        raise httpx.ConnectError("private-value")

    monkeypatch.setattr(privacy, "entity_spans", lambda *_: [])
    with provider(monkeypatch, answer=disconnected):
        assert dialogue.interpret_telegram(openai_turn())["intent"] == "model_unavailable"
    assert "network_error" in audit_results(caplog)
    assert "private-value" not in caplog.text


@pytest.mark.parametrize("role", ["primary", "fallback"])
def test_legacy_web_source(monkeypatch, role):
    t = openai_turn()
    t.pop("model_messages")
    monkeypatch.setattr(privacy, "entity_spans", lambda *_: [])
    with provider(monkeypatch, primary_timeout=role == "fallback"):
        result = dialogue.clarify(t)
    assert result["reply_source"] == role


def test_custom_model_distinguished_without_logging_its_name(client, caplog):
    from services.api.viapol import diagnostics

    with store.connect() as db:
        ingress.accept(db, "public", update(81, 81, "Поездка"))
    item = ingress.claim("public")
    with diagnostics.processing(item):
        for model in ("opaque-a", "opaque-b"):
            diagnostics.Operation("semantic", role="primary", model=model).finish("received")
    with store.connect() as db:
        detail = next(diagnostics.details(db, item["case_id"]))
    assert "opaque-" not in caplog.text + detail.model_dump_json()
    assert {s.model_id for s in detail.attempts[0].steps} == {store.digest(m) for m in ("opaque-a", "opaque-b")}


def test_delivery_tracks_card_uncertainty_and_late_receipt(client):
    from services.api.viapol import diagnostics, routing

    with store.connect() as db:
        ingress.accept(db, "public", update(82, 82, "Экскурсии"))
    item = ingress.claim("public")
    with store.connect() as db:
        case = db.execute("SELECT * FROM cases WHERE id=%s", (item["case_id"],)).fetchone()
        card = {"title": "Мир", "date": "2032-06-01", "key": "trip", "seats": "7", "price": "150 BYN"}
        result = {"cards": [card], "reply": "Вариант", "profile": {"options": [card]}}
        answer = routing.publish_turn(db, case, item["work_text"], store.config(db), result,
                                      message_id=item["event"]["public_input_id"])
        diagnostics.publish(db, item, result, answer)
        card_id = db.execute("SELECT id FROM messages WHERE author='ai' ORDER BY id DESC LIMIT 1").fetchone()["id"]
    base = "/internal/telegram/public"
    for _ in range(8):
        cmd = client.post(base + "/next").raise_for_status().json()
        if not cmd:
            break
        target = f"{base}/{cmd['id']}"
        lease = {"lease": cmd["lease"]}
        if not client.post(target + "/begin", json=lease).json()["send"]:
            continue
        with store.connect() as db:
            message = db.execute("SELECT public_message FROM outbox WHERE id=%s", (cmd["id"],)).fetchone()
        if message["public_message"] == card_id:
            for _ in range(2):
                client.post(target + "/fail", json=lease | {"outcome": "unknown"}).raise_for_status()
        client.post(target + "/ack", json=lease | {"message_id": 821}).raise_for_status()
        if message["public_message"] == card_id:
            break
    with store.connect() as db:
        detail = next(diagnostics.details(db, item["case_id"]))
    assert [s.result for s in detail.deliveries] == ["delivered", "unknown", "delivered"]
    assert [s.message for s in detail.deliveries] == [answer, card_id, card_id]


def test_diagnostic_reservation_does_not_block_event_loop(client, monkeypatch):
    import asyncio
    from threading import Timer
    from time import monotonic

    from services.api.viapol import diagnostics, turn_limits

    with store.connect() as db:
        ingress.accept(db, "public", update(83, 83, "Экскурсии"))
    item = ingress.claim("public")
    cfg = openai_turn()["cfg"]

    async def run():
        with diagnostics.processing(item), turn_limits.scope(cfg) as budget:
            budget.deadline = monotonic() + 0.4
            budget.write_reserve = 0.01
            started = monotonic()
            task = asyncio.create_task(dialogue._call_model_async(cfg, "primary", "instruction", "text"))
            await asyncio.sleep(0.04)
            elapsed = monotonic() - started
            await asyncio.gather(task, return_exceptions=True)
            assert elapsed < 0.25
            assert monotonic() - started < 0.8

    with store.connect() as db, provider(monkeypatch) as calls:
        db.execute("SELECT seq FROM inbox FOR UPDATE")
        release = Timer(1.2, db.rollback)
        release.start()
        try:
            asyncio.run(run())
        finally:
            release.cancel()
            release.join()
        assert not calls


def test_delivered_stop_notice_requires_system_author(client):
    from services.api.viapol import diagnostics

    with store.connect() as db:
        ingress.accept(db, "public", update(83, 83, "Экскурсии"))
    item = ingress.claim("public")
    with store.connect() as db:
        case = db.execute("SELECT * FROM cases WHERE id=%s", (item["case_id"],)).fetchone()
        assert ingress.stop_turn(db, case, item, "deadline")
        cmd = db.execute("SELECT * FROM outbox WHERE public_message IS NOT NULL").fetchone()
        diagnostics.delivery(db, cmd, "delivered")
        detail = next(diagnostics.details(db, case["id"]))
        assert detail.publication.result == "stopped"
        assert detail.publication.message == detail.deliveries[0].message == cmd["public_message"]
        db.execute("UPDATE messages SET author='ai' WHERE id=%s", (cmd["public_message"],))
        with pytest.raises(ValueError, match="publication reference"):
            next(diagnostics.details(db, case["id"]))


@pytest.mark.parametrize("ui,language", [("en", "ru"), ("ru", "en")])
def test_failure_notice_uses_interface_language_after_partial_answer(client, ui, language):
    from services.api.viapol import routing

    with store.connect() as db:
        ingress.accept(db, "public", update(84, 84, "Вопрос"))
    item = ingress.claim("public")
    with store.connect() as db:
        case = db.execute("UPDATE cases SET lang=%s WHERE id=%s RETURNING *", (ui, item["case_id"])).fetchone()
        turn = {"lang": language, "profile": {"communication_lang": language}}
        turn.update(dialogue.unavailable_reply(turn))
        prefix = "Details. " if language == "en" else "Подробности. "
        turn["reply"] = prefix + turn["reply"]
        answer = routing.publish_turn(db, case, item["work_text"], store.config(db), turn,
                                      message_id=item["event"]["public_input_id"])
        row = db.execute("SELECT body FROM messages WHERE id=%s", (answer,)).fetchone()
        assert row["body"] == prefix + dialogue.unavailable_text(case)


@pytest.mark.parametrize("expires", [False, True])
def test_cancelled_diagnostic_write_retries_only_rolled_back_sql(client, monkeypatch, expires):
    from psycopg.errors import QueryCanceled

    from services.api.viapol import diagnostics

    with store.connect() as db:
        assert ingress.accept(db, "public", update(47, 47, "Хочу на экскурсию"))
    item = ingress.claim("public", stream="47")
    with store.connect() as db:
        diagnostics.begin(db, item)
    original = diagnostics.append
    calls = []

    def timeout(db, item, step):
        slot = original(db, item, step)
        calls.append(slot)
        if len(calls) == 1:
            db.execute("SET LOCAL statement_timeout = 10")
            db.execute("SELECT pg_sleep(0.2)")
        return slot

    monkeypatch.setattr(diagnostics, "append", timeout)
    if expires:
        monkeypatch.setattr(diagnostics, "available", lambda: 0 if calls else 1)
    with diagnostics.processing(item, 1):
        if expires:
            with pytest.raises(QueryCanceled):
                diagnostics.Operation("intent", role="primary")
        else:
            operation = diagnostics.Operation("intent", role="primary")
            operation.finish("received")
    with store.connect() as db:
        steps = db.execute("SELECT event#>'{diagnostics,attempts,-1,steps}' AS steps FROM inbox").fetchone()["steps"]
    assert len(calls) == (1 if expires else 2)
    assert [s["result"] for s in steps] == ([] if expires else ["received"])
