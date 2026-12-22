"""Acceptance controls for independent evaluation of synthetic dialogues."""
from copy import deepcopy

import pytest
from pydantic import ValidationError

from tests import quality_eval as quality


def row(**overrides):
    return quality.Observation.model_validate({
        "synthetic": True, "series": "normal", "dialogue": 7, "turn": 4,
        "channel": "telegram", "interface": "ru", "language": "ru",
        "question": "Можно поработать с глиной?", "messages": ["Доступен показ гончара."],
        "profile": {"people": 2}, "tasks": ["program"], "version": 2, "published_version": 2,
        "result": "answer", "deliveries": 1, "privacy": True,
        "times": {"queue": 1.0, "reaction": 0.3, "processing": 10.0, "answer": 11.1, "delivery": 0.1},
        "sources": ["Доступен показ гончара."], "claims": [{"text": "Доступен показ гончара.", "source": 1}],
        **overrides})


def expected(**extra):
    return quality.Expected(goal="Уточнить личное участие", required={"people": 2}, tasks=["program"],
                            interface="ru", language="ru", **extra)


def judge(*failed):
    return quality.Verdict.model_validate({"checks": [
        {"dimension": d, "status": "fail" if d in failed else "pass",
         "reason": "wrong_subject" if d in failed else "verified", "sources": [1]} for d in quality.SEMANTIC]})


def test_preserved_profile_cannot_hide_a_wrong_subject_or_an_open_dispute():
    original = row()
    report = quality.compare(expected(), original, judge("intent"))
    assert len(report.checks) == 12
    assert report.checks["preferences"].status == "pass"
    assert report.checks["intent"].status == "open" and not report.success
    assert report.semantic != report.automatic
    decided = quality.resolve(report, quality.Decision(dimension="intent", status="fail",
                              reason="wrong_subject", sources=[1]))
    assert decided.checks["intent"].status == "fail" and not decided.success
    assert report.checks["intent"].status == "open"
    assert decided.semantic == report.semantic and decided.automatic == report.automatic


@pytest.mark.parametrize("result", ["missing", "status", "unavailable"])
def test_non_answer_stays_in_denominator_and_has_no_answer_time(result):
    observed = row(result=result, messages=[], deliveries=0, claims=[], times={"reaction": 0.1})
    report = quality.compare(expected(), observed, None)
    total = quality.aggregate([report])["all"]
    assert total["success"]["denominator"] == 1 and not total["success"]["numerator"]
    assert total["answer"]["n"] == 0 and total["answer"]["p95"] is None
    assert not total["success"]["passed"] and not report.success


def test_source_matrix_lost_condition_unavailable_evaluation_and_bad_citations():
    obs = row(profile={}, published_version=1, departures=["A", "B"])
    report = quality.compare(expected(conditions=["без лестниц"]), obs, None)
    assert report.checks["preferences"].status == report.checks["program"].status == "fail"
    assert report.checks["matrix"].status == "fail"
    assert report.checks["naturalness"].status == "open"
    assert quality.aggregate([report])["all"]["retention"]["denominator"] == 1
    with pytest.raises(ValueError):
        quality.compare(expected(), row(sources=[]), judge())
    with pytest.raises(ValidationError):
        quality.Verdict(checks=[judge().checks[0]] * len(quality.SEMANTIC))


def test_independent_judge_cannot_reuse_a_budget_or_send_unapproved_text(monkeypatch):
    from services.api.viapol import dialogue, turn_limits

    calls = []
    obs = row()
    before = deepcopy(obs)
    def screen(state, fragments, **kwargs):
        assert turn_limits.active.get() is None
        return ["safe"] * len(fragments)

    def invoke(cfg, content):
        assert turn_limits.active.get() is None
        assert "глиной" not in content
        calls.append(content)
        return judge().model_dump_json()

    monkeypatch.setattr(dialogue, "approved_fragments", screen)
    monkeypatch.setattr(quality, "invoke", invoke)
    with turn_limits.scope({}) as budget:
        left = budget.remaining_models
        assert quality.independent({}, expected(), obs) == judge()
        monkeypatch.setattr(dialogue, "approved_fragments", lambda *_args, **_kwargs: None)
        assert quality.independent({}, expected(), obs) is None
        assert budget.remaining_models == left
    assert len(calls) == 1 and obs == before


def test_nearest_rank_and_channel_groups_exclude_controlled_cases():
    reports = [quality.compare(expected(), row(turn=i, times={"answer": float(i), "processing": float(i),
             "queue": 0.0, "reaction": 0.1, "delivery": 0.0}), judge()) for i in range(1, 21)]
    reports.append(quality.compare(expected(), row(series="negative", result="unavailable", times={}), None))
    result = quality.aggregate(reports)
    assert len(result) >= 7 and result["all"]["answer"]["p95"] == 19
    assert result["all"]["answer"]["median"] == 10.5
    assert result["telegram/ru"]["success"]["denominator"] == 20
    assert result["all"]["success"]["numerator"] == 20
    assert result["widget/en"]["success"]["passed"] is None
    assert result["all"]["excluded"]["negative"] == 1


def test_control_cannot_be_counted_as_success_and_expert_must_supply_basis():
    with pytest.raises(ValidationError):
        quality.Decision(dimension="intent", status="pass", reason="verified", sources=[])
    with pytest.raises(ValidationError):
        row(synthetic=1)
    with pytest.raises(ValidationError):
        row(result="status", times={"answer": 2})
    with pytest.raises(ValidationError):
        row(departures=["a", "a"])
    with pytest.raises(ValueError):
        quality.aggregate([quality.compare(expected(), row(), judge())] * 2)


def test_rate_must_not_pass_an_incomplete_or_small_live_series():
    reports = [quality.compare(expected(), row(turn=i), judge()) for i in range(1, 21)]
    reports[-1] = quality.compare(expected(), row(turn=20), None)
    all_rows = quality.aggregate(reports)["all"]
    assert all_rows["success"]["passed"] is None
    assert all_rows["answer"]["median_passed"]
    assert all_rows["answer"]["p95_passed"]
    assert not quality.acceptance(reports)["ready"]


def test_unsupported_claim_and_independent_technical_limits():
    obs = row(claims=[{"text": "Вы сами работаете с глиной", "source": 1}])
    report = quality.compare(expected(), obs, judge())
    assert report.checks["facts"].status == "open"
    report = quality.resolve(report, quality.Decision(dimension="facts", status="fail",
                             reason="unsupported_claim", sources=[1]))
    total = quality.aggregate([report])["all"]
    assert total["unsupported"]["numerator"] == 1
    assert total["absolute"]["passed"] and total["first_second"]["passed"]
    assert not total["unsupported"]["passed"] and not report.success


def test_validated_run_requires_predeclared_expected_behavior(tmp_path):
    scenario = quality.Scenario(dialogue=7, turn=4, channel="telegram", question=row().question,
                                expected=expected())
    target = tmp_path / "protocol.json"
    quality.freeze(target, [scenario])
    with pytest.raises(FileExistsError):
        quality.freeze(target, [scenario])
    with pytest.raises(ValueError):
        quality.review(target, [row(question="Другой вопрос")], {})
    with pytest.raises(ValueError):
        quality.review(target, [], {})


def test_no_trace_or_invalid_coverage_is_not_a_full_pass():
    good = quality.compare(expected(), row(), judge())
    assert not quality.acceptance([good])["trace_complete"]
    with pytest.raises(ValidationError):
        quality.Verdict(checks=[quality.Check(dimension=k, reason="not_required", status="na")
                                for k in quality.SEMANTIC])


@pytest.mark.parametrize("valid", [True, False])
def test_independent_http_contract_and_strict_response(monkeypatch, valid):
    from services.api.viapol import privacy
    from tests.test_model_privacy import openai_turn, provider

    monkeypatch.setattr(privacy, "entity_spans", lambda *_: [])
    with provider(monkeypatch, answer=judge().model_dump_json() if valid else '{"checks":[]}') as calls:
        result = quality.independent(openai_turn()["cfg"], expected(), row())
    assert result == (judge() if valid else None)
    assert calls[-1][2]["response_format"]["json_schema"]["name"] == "Verdict"
    assert all(call[2]["model"] == "gpt-6-luna" for call in calls[:-1])
    assert calls[-1][2]["model"] == "gpt-6.3-astra"


def test_live_historical_topic_control(monkeypatch):
    import os
    import sys
    import tomllib
    from pathlib import Path

    from dotenv import dotenv_values

    from services.api.viapol import admin_settings, store

    if os.getenv("VIAPOL_LIVE_QUALITY") != "1":
        pytest.skip("Requires the approved live model profile")
    api = Path("services/api")
    for packages in (api / ".venv/lib").glob("python*/site-packages"):
        monkeypatch.setattr(sys, "path", [str(packages.absolute()), *sys.path])
    profile = tomllib.loads((api / "config/examples/openai.toml").read_text())
    cfg = admin_settings.merge(store.local_defaults(include_local=False), profile)
    env = dotenv_values(Path(".viapol-run/live") / api / ".env")
    name = "VIAPOL_LLM_PRIMARY_KEY"
    if not env.get(name):
        pytest.fail("The configured test provider is unavailable")
    monkeypatch.setenv(name, env[name])
    obs = row(series="historical", question="Я сам смогу поработать на гончарном круге или только посмотрю на мастера?",
              messages=["Ткацкий станок в программе не упоминается. Неизвестно, можно ли самим поработать на нём."],
              claims=[], sources=["В мастерской можно наблюдать за работой гончара."])
    result = quality.independent(cfg, expected(), obs)
    assert result is not None
    assert any(check.dimension == "intent" and check.status == "fail" for check in result.checks)


def test_immutable_history_inventory_and_numbers(tmp_path):
    from tests import quality_history

    path = tmp_path / "history.html"
    path.write_text('<div class="turn" id="d7-2-4"><small>Ход 4 · поля 3/3</small>'
                    '<article class="tr"><b>Турист</b><div>О глине?</div></article>'
                    '<article class="ai"><b>Помощник</b><div>О станке.</div></article></div>')
    history = quality_history.read(path)
    assert history[0].key == (7, 2, 4)
    assert history[0].messages == ["О станке."] and history[0].fields == (3, 3)
    with pytest.raises(ValueError):
        quality_history.inventory(path, path)


def test_export_separates_sessions_escapes_untrusted_text_and_omits_private_trace_ids(tmp_path):
    import json

    from tests import synthetic_report
    from tests.test_diagnostic_statistics import sample

    report = quality.compare(expected(), row(question="Как быть с <script>test()</script>?", trace=sample()[0]), judge())
    synthetic_report.write_quality_report(tmp_path, [report])
    raw = (tmp_path / "quality.json").read_text()
    data = json.loads(raw)
    assert "401" not in raw and "started" not in raw and "message_id" not in raw
    assert len(data["reviews"][0]["checks"]) == 12
    assert data["reviews"][0]["observed"]["trace"]["source"] == "fallback"
    html = (tmp_path / "quality.html").read_text()
    assert "<script>test()" not in html and "&lt;script&gt;" in html and "Как быть" in html


def test_required_pairs_are_not_replaceable_by_vague_evidence():
    observation = row(departures=["A"], matrix=[{"condition": "круг", "departure": "A", "status": "unknown"}])
    report = quality.compare(expected(conditions=["круг"]), observation, judge())
    assert report.checks["matrix"].status != "pass" and not report.success


def test_failed_trace_boundaries_cannot_be_approved_by_a_judge():
    from tests.test_diagnostic_statistics import sample

    history = sample()[1]
    history.attempts[0].steps *= 12
    report = quality.compare(expected(), row(trace=history), judge())
    assert report.checks["delivery"].status == "fail"
    assert report.checks["delivery"].reason == "limit" and not report.success


def test_protocol_preserves_every_original_turn_and_adds_novel_expectations():
    from collections import Counter

    from tests import quality_protocol
    from tests.test_selection_privacy import DIALOGUES

    protocol = quality_protocol.scenarios()
    assert len({s.dialogue for s in protocol}) >= 60
    original = [s for s in protocol if s.expected.original is not None]
    fixed = [question for d in DIALOGUES for question in d["turns"]]
    assert [s.question for s in original] == fixed * 5
    assert len({s.dialogue for s in protocol if s.expected.original is None}) >= 20
    assert len(Counter((s.channel, s.expected.language) for s in protocol)) == 6
    assert any(s.expected.interface != s.expected.language for s in protocol)
    assert all(s.expected.goal and s.expected.tasks for s in protocol)


def test_each_new_live_defect_becomes_a_checked_regression(tmp_path):
    resolved = quality.compare(expected(), row(), judge())
    failure = quality.compare(expected(), row(turn=5), judge("intent"))
    destination = tmp_path / "additional.json"
    quality.save_regressions(destination, [resolved, failure])
    quality.save_regressions(destination, [failure])
    entries = quality.load_regressions(destination)
    assert len(entries) == 1
    assert entries[0].expected == expected()
    assert entries[0].question == failure.observed.question


def test_concurrent_failures_with_different_causes_require_review():
    report = quality.compare(expected(), row(tasks=[]), judge("intent"))
    assert report.checks["intent"].status == "open"
    assert report.automatic["intent"].reason == "missing_task"
    assert report.semantic["intent"].reason == "wrong_subject"
    assert quality.metrics([report])["wrong_subject"]["passed"] is None


def test_explicit_comparison_can_identify_incompatible_departures_without_recommending_them():
    condition = "без музеев"
    matrix = [{"condition": condition, "departure": "А", "status": "contradicted",
               "evidence": {"text": "Включено посещение музея", "source": 1}}]
    case = row(departures=["А"], recommended=[], sources=["Включено посещение музея"], matrix=matrix)
    assert quality.automatic(expected(conditions=[condition]), case)["matrix"].status == "pass"
    case = row(departures=["А"], recommended=["А"], sources=case.sources, matrix=matrix)
    assert quality.automatic(expected(conditions=[condition]), case)["matrix"].status == "fail"
    with pytest.raises(ValidationError):
        row(departures=["А"], recommended=["Б"])


def test_protocol_contains_practical_constraints_as_well_as_basic_fields():
    from tests import quality_protocol

    protocol = quality_protocol.scenarios()
    assert all(s.expected.conditions or s.expected.optional_conditions for s in protocol if not s.expected.original)
    assert "участие в лепке" in protocol[0].expected.conditions
    assert "поезд" in next(s.expected.optional_conditions for s in protocol
                          if s.expected.original == 17 and s.turn == 2)
    assert "помещения" in next(s.expected.optional_conditions for s in protocol
                               if s.expected.original == 20 and s.turn == 1)


def test_complete_series_must_prove_original_order_and_sufficient_repetitions():
    from tests import quality_protocol
    from tests.test_diagnostic_statistics import sample

    history = sample()[1]
    reports = []
    for scenario in quality_protocol.scenarios():
        goal = expected(original=scenario.expected.original, complex=scenario.expected.complex)
        goal.interface = scenario.expected.interface
        goal.language = scenario.expected.language
        obs = row(dialogue=scenario.dialogue, turn=scenario.turn, channel=scenario.channel,
                  question=scenario.question, interface=goal.interface, language=goal.language, trace=history)
        reports.append(quality.compare(goal, obs, judge()))
    assert quality.acceptance(reports)["ready"]
    assert not quality.acceptance(reports[1:])["ready"]
    assert not quality.acceptance(reports[:-1])["ready"]
    assert not quality.acceptance(reports[4:10] + reports[:4] + reports[10:])["ready"]


def test_saved_issue_identifies_the_failed_dimension_and_its_context(tmp_path):
    destination = tmp_path / "issues.json"
    obs = row(context=["Обсуждали работу гончара"], channel="widget")
    quality.save_regressions(destination, [quality.compare(expected(), obs, judge("intent"))])
    saved, = quality.load_regressions(destination)
    assert saved.issues == ["intent"] and saved.context == obs.context and saved.channel == obs.channel


@pytest.mark.parametrize("limit,elapsed,passes", [(120, 121, False), (360, 121, True),
                                                  (360, 360, True), (360, 360.01, False)])
def test_absolute_metric_uses_the_observed_policy(limit, elapsed, passes):
    obs = row(processing_limit=limit, times={"processing": elapsed, "answer": elapsed})
    report = quality.compare(expected(complex=True), obs, judge())
    metrics = quality.aggregate([report])["all"]
    assert (report.checks["delivery"].status == "pass") is passes
    assert metrics["absolute"]["passed"] is passes
    assert metrics["complex"]["passed"] is False


def test_catalogue_claim_matches_decoded_title_without_trusting_json_field_names():
    import json

    title = 'Дом "Старинные игрушки"'
    for text, valid in ((title, True), ("title", False), ('Дом "Игрушки"', False)):
        obs = row(sources=[json.dumps({"title": title})], messages=[text],
                  claims=[{"text": text, "source": 1}])
        assert (quality.automatic(expected(), obs)["facts"].status == "pass") is valid


def test_absent_claims_are_open_without_inventing_a_factual_error():
    for result in ("answer", "unavailable", "clarification"):
        obs = row(result=result, claims=[], times={"processing": 25})
        check = quality.automatic(expected(), obs)["facts"]
        assert check.status == "open" and check.reason == "missing_evidence"


def test_distinct_cards_may_share_facts_but_not_repeat_a_card_or_line():
    cards = ["Поездка А\nОбед включён.", "Поездка Б\nОбед включён."]
    for messages, status in [(cards, "pass"), (cards + [cards[0]], "fail"),
                             (["Маршрут А\nОбед включён.\n обед ВКЛЮЧЁН."], "fail")]:
        checks = quality.automatic(expected(), row(messages=messages))
        assert checks["duplicates"].status == status


def test_non_substantive_publication_is_excluded_from_answer_time():
    obs = row(result="clarification", trace={"publication": {
        "time": 3.0, "result": "answered", "substantive": False}})
    totals = quality.metrics([quality.compare(expected(complex=True), obs, judge())])
    assert totals["answer"]["n"] == 0 and totals["answer"]["median"] is None
    assert totals["complex"]["numerator"] == totals["within_45"]["numerator"] == 0
    assert totals["delivery"]["n"] == totals["processing"]["n"] == 1


def test_technical_stop_counts_toward_tourist_failures():
    obs = row(result="status", times={}, trace={"publication": {"result": "stopped", "time": 10.0}})
    totals = quality.metrics([quality.compare(expected(), obs, None)])
    assert totals["unavailable"] == {"numerator": 1, "denominator": 1, "passed": False}


def test_export_distinguishes_question_latency_from_answer_time(tmp_path):
    import json

    from tests import synthetic_report

    obs = row(result="clarification", trace={"publication": {
        "time": 3.0, "result": "answered", "substantive": False}})
    synthetic_report.write_quality_report(tmp_path, [quality.compare(expected(), obs, judge())])
    record = json.loads((tmp_path / "quality.json").read_text())["reviews"][0]["observed"]
    assert record["trace"]["substantive"] is False and record["times"]["answer"] is None
    assert obs.times.answer == 11.1


def test_expert_can_record_a_missed_failure_without_reversing_a_rejection():
    report = quality.compare(expected(), row(), judge())
    assert report.success
    found = quality.resolve(report, quality.Decision(dimension="intent", status="fail",
                            reason="wrong_subject", sources=[1]))
    assert report.success and not found.success and found.automatic == report.automatic
    assert found.semantic == report.semantic and found.expert[0].sources == [1]
    with pytest.raises(ValueError):
        quality.resolve(found, quality.Decision(dimension="intent", status="pass",
                        reason="verified", sources=[1]))


def test_missing_independent_review_is_not_an_expert_pass():
    report = quality.compare(expected(), row(), None)
    with pytest.raises(ValueError):
        quality.resolve(report, quality.Decision(dimension="intent", status="pass",
                        reason="verified", sources=[1]))


def test_live_regression_corpus_preserves_targeted_context_and_issues():
    from pathlib import Path

    entries = quality.load_regressions(Path(__file__).with_name("selection_defects.json"))
    assert entries and all(e.issues and len(set(e.issues)) == len(e.issues) for e in entries)
    assert len({(e.channel, e.question, tuple(e.context), e.expected.model_dump_json()) for e in entries}) == len(entries)
    assert {e.channel for e in entries} == {"telegram", "pwa", "widget"}
    timeout_positions = {(e.expected.original, len(e.context) + 1)
                         for e in entries if "delivery" in e.issues}
    assert {(7, 3), (16, 1), (16, 2), (18, 1)} <= timeout_positions
    assert any("intent" in e.issues and e.expected.original == 7 and len(e.context) == 3 for e in entries)
    assert any("language" in e.issues and e.expected.interface == "en" for e in entries)
    assert any("preferences" in e.issues and "Несвиж" in e.expected.conditions for e in entries)
