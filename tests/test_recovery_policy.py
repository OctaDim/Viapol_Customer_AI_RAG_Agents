"""AE176. Transport failures, rejected content and privacy stops have distinct effects."""
import json

import httpx
import pytest

from services.api.viapol import (
    assessment,
    dialogue,
    model_transport,
    privacy,
    turn_limits,
)
from tests.test_model_privacy import audit_results, openai_turn, provider


@pytest.mark.parametrize("status", [400, 401, 403, 404, 422])
def test_non_transient_failures_stop_without_switch(monkeypatch, status):
    from tests.test_model_privacy import turn

    t = turn()
    monkeypatch.setattr(privacy, "entity_spans", lambda *_: [])
    with provider(monkeypatch, primary_ok=False, primary_status=status) as calls:
        assert dialogue.consult_model(t, ["group size"]) is None
    assert [body["model"] for _, _, body in calls if body["model"] != "privacy"] == ["dialogue"]


@pytest.mark.parametrize("technical", ["network_error", "rate_limit", "timeout", "provider_unavailable"])
def test_technical_fallback_preserves_input_and_output_contract(monkeypatch, caplog, technical):
    t = openai_turn()
    monkeypatch.setattr(privacy, "entity_spans", lambda *_: [])

    def answer(body):
        if body["model"] == "gpt-6.3-astra":
            if technical == "network_error":
                raise httpx.ConnectError("synthetic")
            if technical == "timeout":
                raise httpx.ReadTimeout("synthetic")
        return '{"intent":"plan","people":2}'

    # Return real status responses for the HTTP cases through the shared provider.
    if technical in ("rate_limit", "provider_unavailable"):
        t["cfg"]["models"]["primary"]["name"] = "dialogue"
    with provider(monkeypatch, answer=answer, primary_ok=technical not in ("rate_limit", "provider_unavailable"),
                  primary_status=429 if technical == "rate_limit" else 503) as calls, turn_limits.scope(t["cfg"]) as budget:
        result = dialogue.interpret_telegram(t)
        assert result["intent_source"] == "fallback"
        assert budget.used["models"] == 2
    first, second = [body for _, _, body in calls[-2:]]
    assert first["messages"] == second["messages"]
    assert first["response_format"] == second["response_format"]
    assert first["response_format"]["type"] == "json_schema"
    schema = first["response_format"]["json_schema"]["schema"]
    assert "intent" in schema["required"] and schema["additionalProperties"] is False
    assert technical in audit_results(caplog)


@pytest.mark.parametrize("bad", ["{", '{"intent":"plan","people":false}', '{"intent":"plan","unknown":2}',
                                  '{"intent":"plan","people":1,"adults":2,"children":1}'])
def test_bad_structure_or_meaning_is_repaired_on_primary(monkeypatch, caplog, bad):
    t = openai_turn()
    monkeypatch.setattr(privacy, "entity_spans", lambda *_: [])
    answers = iter([bad, '{"intent":"plan","people":3}'])
    with provider(monkeypatch, answer=lambda _: next(answers)) as calls, turn_limits.scope(t["cfg"]) as budget:
        result = dialogue.interpret_telegram(t)
        assert result["profile"]["people"] == 3
        assert result["intent_source"] == "primary"
        assert budget.remaining_models == 14
    assert [body["model"] for _, _, body in calls] == ["gpt-6-luna", "gpt-6.3-astra", "gpt-6.3-astra"]
    assert "repair" in audit_results(caplog)
    before, after = [json.loads(body["messages"][-1]["content"]) for _, _, body in calls[-2:]]
    assert after.pop("correction") and after == before
    assert "fallback" not in audit_results(caplog)


def test_unsupported_claim_cannot_trigger_technical_switch(monkeypatch):
    t = openai_turn()
    with provider(monkeypatch, answer='{"supported":false}') as calls:
        verdict = assessment.propose(t, assessment.VERIFY, "{}", assessment.Verdict.model_validate_json)
    assert not verdict.supported
    assert len(calls) == 1 and calls[0][2]["model"] == "gpt-6.3-astra"
    assert calls[0][2]["response_format"]["json_schema"]["schema"]["required"] == ["supported"]


def test_unclassified_error_is_not_provider_unavailability():
    assert model_transport.failure(RuntimeError()) != "provider_unavailable"


def test_ticket_schema_error_is_corrected_by_primary(monkeypatch):
    from types import SimpleNamespace

    from services.api.viapol import catalog_workflow
    from tests.test_model_privacy import turn

    monkeypatch.setattr(privacy, "entity_spans", lambda *_: [])
    program = SimpleNamespace(data=SimpleNamespace(included=["Входной билет включён"], description=[]))
    attempts = iter(['{"unexpected":true}', '{"missing":"ticket_inclusion"}'])
    with provider(monkeypatch, answer=lambda _: next(attempts)) as calls:
        result = catalog_workflow.semantic_ticket_check(
            turn(), program, dialogue.approved_fragments, dialogue._call_model,
        )
    assert [body["model"] for _, _, body in calls] == ["privacy", "dialogue", "dialogue"]
    assert result == "unconfirmed"


@pytest.mark.parametrize("verdict", ["BLOCK", "SAFE"])
def test_public_stream_rechecks_exact_version_before_network(monkeypatch, verdict):
    from tests.test_model_privacy import turn

    t = turn()
    t.update(profile={}, intent="clarify", reply="Proposed public question")
    masked = verdict == "SAFE"
    monkeypatch.setattr(privacy, "entity_spans", lambda *_: [(0, 8, "PERSON")] if masked else [])
    with provider(monkeypatch, verdict=verdict) as calls:
        assert dialogue.stream_public_reply(t, lambda _: pytest.fail("Unsafe stream")) == {}
    assert [body["model"] for _, _, body in calls] == ["privacy"]
    if masked:
        assert "Proposed" not in calls[0][2]["messages"][-1]["content"]


@pytest.mark.parametrize("bad", ["", "[]"])
def test_repair_with_approved_fragment_sequence(monkeypatch, bad):
    t = openai_turn()
    answers = iter([bad, '{"supported":true}'])
    with provider(monkeypatch, answer=lambda _: next(answers)) as calls:
        verdict = assessment.propose(t, assessment.CHECK_QUESTION, '["context","question"]',
                                     assessment.Verdict.model_validate_json)
    assert verdict and verdict.supported
    payload = json.loads(calls[-1][2]["messages"][-1]["content"])
    assert payload["fragments"] == ["context", "question"] and payload["correction"]
