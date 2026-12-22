"""AE181–182. Precomputed turn outcomes, no customer content in aggregates."""
from datetime import UTC, datetime, timedelta

import pytest
from psycopg.types.json import Jsonb

from services.api.viapol import diagnostics, store
from tests.test_admin_lifecycle import OPERATOR
from tests.test_admin_lifecycle import panel as panel  # noqa: PLC0414

NAMES = {"primary": "gpt-6.3-astra", "fallback": "gpt-6.2-sol", "controller": "gpt-6-luna"}


def step(kind, result, role=None, stage="intent"):
    return diagnostics.Step(kind=kind, stage=stage, role=role, model=NAMES.get(role, ""),
                            result=result, duration=0.4, started=10)


def sample():
    def history(seconds, steps, source="primary"):
        return diagnostics.History(attempts=[diagnostics.Attempt(steps=steps, started=10)],
            publication=diagnostics.Publication(time=10 + seconds, source=source, message=401, substantive=source != "api",
                                                result="answered" if source != "api" else "unavailable"))

    recovered = history(2, [
        step("call", "timeout", "primary"), step("action", "fallback", "fallback"),
        step("call", "received", "fallback"), step("check", "success", "fallback")], "fallback")
    recovered.attempts.insert(0, diagnostics.Attempt(started=10, steps=[step("action", "retry", stage="queue")]))
    corrected = history(12, [
        step("call", "received", "primary"), step("check", "wrong_type", "primary"), step("action", "repair"),
        step("call", "received", "primary"), step("check", "success", "primary")])
    denied = history(3, [
        step("call", "received", "controller", "controller"),
        step("check", "controller_refused", "controller", "controller")], "api")
    failed = history(5, [
        step("call", "received", "primary"), step("check", "invalid_json", "primary"), step("action", "repair"),
        step("call", "received", "primary"), step("check", "wrong_type", "primary"),
        step("action", "model_limit", stage="graph")], "api")
    return recovered, corrected, denied, failed


def test_synthetic_report_strips_identifiers_and_distinguishes_origins():
    from tests import synthetic_report

    for index, (history, source) in enumerate(zip(sample(), ["fallback", "primary", "api", "api"], strict=True)):
        output = synthetic_report.turn_trace(index + 1, history)
        assert output["turn"] == index + 1
        assert output["source"] == source
        assert output["calls"] == [s.model for attempt in history.attempts for s in attempt.steps if s.kind == "call"]
        assert "401" not in str(output) and "started" not in str(output)
        assert all(row["duration"] == 0.4 for row in output["steps"])


def test_diagnostics_authorization_scope_and_filters(panel):
    with store.connect() as db:
        cases = [store.channel_case(db, "telegram", str(i), "ru")["id"] for i in (11, 12, 13, 14)]
        for i, history in enumerate([*sample(), sample()[0]]):
            case = cases[[0, 0, 1, 2, 3][i]]
            db.execute("INSERT INTO inbox(bot, seq, event, case_id, done) VALUES ('public', %s, %s, %s, true)",
                       (str(i), Jsonb({"diagnostics": history.model_dump(), "text": "DO_NOT_EXPORT"}), case))
        db.execute("UPDATE cases SET last_tourist=now()-interval '1000 days' WHERE id=%s", (cases[3],))
    path = "/admin/diagnostics"
    assert panel.get(path).status_code == 401

    def query(**params):
        response = panel.get(path, params=params, auth=OPERATOR)
        assert "DO_NOT_EXPORT" not in response.text
        assert not any(key in response.text for key in ("case_id", "inputs", "attempts", "owner", "message"))
        return response.raise_for_status().json()

    data = query()
    assert (data["turns"], data["cases"], data["unavailable_cases"]) == (4, 3, 2)
    assert data["calls"] == {"primary": 5, "fallback": 1, "controller": 1}
    assert data["mean_calls"] == 1.5 and data["max_calls"] == 2
    assert data["switches"] == {"timeout": 1}
    assert data["median"] == 7 and data["p95"] == pytest.approx(11.5)
    assert data["response_count"] == 2 and data["privacy_failures"] == 1
    assert data["errors"]["wrong_type"] == 2 and data["limits"] == {"model_limit": 1}
    assert data["repairs"] == {"successful": 1, "failed": 1}
    assert query(stage="intent")["turns"] == 3
    assert query(model=NAMES["fallback"])["switches"] == {"timeout": 1}
    assert query(stage="intent", model=NAMES["primary"])["calls"]["primary"] == 5
    empty = query(model=NAMES["primary"], stage="controller")
    assert not empty["turns"] and empty["p95"] is None and empty["mean_calls"] is None
    assert not query(start=(datetime.now(UTC).date() + timedelta(days=3)).isoformat(),
                     end=(datetime.now(UTC).date() + timedelta(days=4)).isoformat())["cases"]
    assert panel.get(path, auth=OPERATOR, params={"start": "2030-01-03", "end": "2030-01-01"}).status_code == 422
    with store.connect() as db:
        db.execute("UPDATE accounts SET enabled=false WHERE login=%s", (OPERATOR[0],))
    assert panel.get(path, auth=OPERATOR).status_code == 401


def test_export_uses_observed_attempts_from_synthetic_inputs(panel, monkeypatch, tmp_path):
    import json

    from services.api.viapol import ingress, privacy
    from tests.synthetic_report import write_report
    from tests.test_model_privacy import openai_turn, provider
    from tests.test_telegram_isolation import update

    monkeypatch.setattr(privacy, "entity_spans", lambda *_: [])
    question = '{"intent":"clarify","clarification":{"missing":["day"],"question":"Когда поедете?"}}'
    private = "PRIVATE_SYNTHETIC_INPUT"
    with store.connect() as db:
        cfg = store.config(db)
        cfg["models"] = openai_turn()["cfg"]["models"]
        db.execute("UPDATE settings SET value=%s", (Jsonb(cfg),))
    histories, observed = [], []
    for i, responses in enumerate([['{"intent":"plan","people":true}', question], [question], []], 1):
        with store.connect() as db:
            assert ingress.accept(db, "public", update(i, i, private))
        answers = iter(responses)
        with provider(monkeypatch, primary_timeout=i == 2, verdict="BLOCK" if i == 3 else "SAFE",
                      answer=lambda _, replies=answers: next(replies)) as calls:
            ingress.run_stream("public", str(i))
            observed.append([body["model"] for _, _, body in calls])
        with store.connect() as db:
            row = db.execute("SELECT event->'diagnostics' AS trace FROM inbox WHERE seq=%s AND bot='public'",
                             (str(i),)).fetchone()
            histories.append(diagnostics.History.model_validate(row["trace"]))
    destination = tmp_path / "traces.json"
    write_report(destination, histories)
    text = destination.read_text()
    assert private not in text and "case_id" not in text and "exception" not in text
    traces = json.loads(text)
    assert [t["calls"] for t in traces] == observed
    assert [t["source"] for t in traces] == ["primary", "fallback", "api"]
    assert "repair" in [step["result"] for step in traces[0]["steps"]]
    assert traces[2]["result"] == "unavailable"
