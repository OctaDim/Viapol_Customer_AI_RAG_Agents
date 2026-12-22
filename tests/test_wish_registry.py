"""AE186–187. Stable trip conditions and checked public wording."""
import json
from datetime import date

import pytest
from psycopg.types.json import Jsonb

from services.api.viapol import (
    assessment,
    case_context,
    preferences,
    store,
    telegram_intent,
)
from tests.test_case_context import client as client  # noqa: PLC0414
from tests.test_case_context import tools as tools  # noqa: PLC0414
from tests.test_contextual_questions import install, state
from tests.test_dialogue_graph import channel_session


def apply(profile, message, *edits, **extra):
    return telegram_intent.apply(json.dumps({"intent": "plan", "condition_edits": edits, **extra}),
                                 profile, date.today(), {}, message_id=message)


def test_revision_keeps_identity_and_original_and_does_not_weaken():
    first = {"op": "add", "kind": "preferred", "description": "вывески"}
    source = apply({}, 8, first)["profile"]
    change = {"op": "replace", "target": 1, "kind": "required", "description": "старые вывески"}
    saved = apply(source, 9, change)["profile"]
    [row] = preferences.conditions(saved)
    assert row.id == 1 and row.created_by == 8 and row.changed_by == 9
    assert row.kind == "required" and row.history[-1].description == "вывески"
    assert apply(saved, 9, change)["profile"] == saved
    assert apply(saved, 10, change | {"kind": "preferred"}) is None
    assert apply(saved, 11, change | {"kind": "preferred", "explicit_relaxation": True})
    assert case_context.project(saved).profile() == saved
    assert source["conditions"][0]["kind"] == "preferred"


def test_legacy_repetitions_and_independent_wishes_use_one_registry():
    old = {"interests": ["мастер за работой"], "special_conditions": "увидеть гончара"}
    new = apply(old, 10, {"op": "add", "kind": "required", "description": "слепить чашку"})["profile"]
    preferences.reconcile(new, [{"keep": 1, "aliases": [2]}], 10)
    assert len(assessment.wishes({"profile": new})) == 2
    removed = apply(new, 11, {"op": "remove", "target": 1})["profile"]
    [wish] = assessment.wishes({"profile": removed})
    assert wish["description"] == "слепить чашку" and wish["condition_id"] == 3
    assert [r.id for r in preferences.conditions(removed) if not r.active] == [1, 2]
    assert "interests" not in removed
    with pytest.raises(ValueError):
        preferences.reconcile(removed, [{"keep": 3, "aliases": [98]}], 12)


@pytest.mark.parametrize("status", ("confirmed", "partial", "contradicted", "unknown"))
def test_public_practical_meaning_and_no_internal_labels(status):
    row = {"description": "подъём", "public_description": "подъём по лестницам", "kind": "forbidden",
           "status": status, "quote": "", "cached": False}
    [line] = assessment.lines({"matches": [row]}, "ru")
    assert "Исключить подъём по лестницам" in line
    for text in ("<данные>", "Обезличенное пожелание", "condition_id: 100", "диагноз: тест"):
        bad = row | {"public_description": text, "description": text}
        assert not list(assessment.lines({"matches": [bad]}, "ru"))
        assert not assessment.unresolved([{"matches": [bad]}], "ru")


@pytest.mark.parametrize("repair", [False, True])
def test_repair_before_publication_or_ask_without_losing_source(client, tools, monkeypatch, repair):
    ident, send = channel_session(client, "pwa", "ru")
    calls = []
    def respond(role, payload):
        if "registry" in payload:
            assert "данные" not in str(payload["registry"])
            return {"supported": True, "duplicates": []}
        calls.append(payload)
        public = "подъём по лестницам" if repair and len(calls) > 1 else "Обезличенное пожелание"
        return {"intent": "clarify", "condition_edits": [{"op": "add", "description": "лестницы",
                "kind": "forbidden", "public_description": public}],
                "clarification": {"missing": ["day"], "question": "Какой день удобен?"}}
    install(monkeypatch, respond)
    send(1, "Исключите лестницы, диагноз: тест.")
    p, answers = state(ident)
    assert len(calls) >= 2 and "correction" in calls[1]
    assert "Обезличенное" not in str(answers) and "диагноз" not in str(answers)
    if repair:
        [row] = preferences.conditions(p)
        assert row.public_description == "подъём по лестницам" and row.created_by
    else:
        assert "важно" in answers[-1] and p["unresolved_condition"]
        assert not p.get("options") and not p.get("contact_offered")


def test_semantic_duplicate_removal_with_existing_case(client, tools, monkeypatch):
    ident, send = channel_session(client, "widget", "ru")
    with store.connect() as db:
        db.execute("UPDATE cases SET state=%s WHERE id=%s", (Jsonb({"conditions": [
            {"id": i, "description": label, "kind": "required", "source": "legacy"}
            for i, label in enumerate(["старые вывески", "historic shop signs", "без шума"], 1)
        ]}), ident))
    checks = []
    def respond(role, payload):
        if "registry" in payload:
            checks.append(payload["registry"])
            return {"supported": True, "duplicates": [{"keep": 1, "aliases": [2]}]}
        return {"intent": "clarify", "condition_edits": [{"op": "remove", "target": 3}],
                "clarification": {"missing": ["day"], "question": "Какой день удобен?"}}
    install(monkeypatch, respond)
    send(1, "Шум больше не мешает, интерес к старым вывескам остаётся")
    p, _ = state(ident)
    assert len(checks) == 1 and len(assessment.wishes({"profile": p})) == 1
    assert p["special_conditions"] == "старые вывески"
    assert preferences.conditions(p)[1].alias_of == 1


def test_old_masked_condition_can_be_repaired_in_place():
    source = {"special_conditions": "Без <данные>"}
    proposal = {"op": "replace", "target": 1, "description": "без лестниц", "kind": "required"}
    saved = apply(source, 10, proposal)["profile"]
    assert saved["special_conditions"] == "без лестниц"
    assert preferences.conditions(saved)[0].history[0].description == source["special_conditions"]


def test_reopening_legacy_card_suppresses_internal_and_repeated_advantages():
    from services.api.viapol import web

    label = "Подтверждено — прогулка в парке"
    state = {"options": [{"key": "1", "price": "100 BYN", "advantages": [label, "Неизвестно — Обезличенное пожелание",
                                                      label, "Исключить <данные>"]}]}
    assert web.cards(state, False)[0]["advantages"] == [label]


def test_removed_legacy_alias_also_removes_canonical():
    source = {"special_conditions": "вывески", "interests": ["old signs"]}
    saved = apply(source, 10, {"op": "remove", "target": 2})["profile"]
    preferences.reconcile(saved, [{"keep": 1, "aliases": [2]}], 10)
    assert not assessment.wishes({"profile": saved})


def test_reject_ambiguous_edit_without_changing_pending_need(client, tools, monkeypatch):
    ident, send = channel_session(client, "pwa", "ru")
    with store.connect() as db:
        db.execute("UPDATE cases SET state=%s WHERE id=%s", (Jsonb({"special_conditions": "без лестниц"}), ident))
    def respond(role, data):
        if "registry" in data:
            return {"supported": False, "clarify": True, "duplicates": []}
        return {"intent": "plan", "condition_edits": [{"op": "remove", "target": 1}]}
    install(monkeypatch, respond)
    send(1, "Возможно, лестницы уже не помешают")
    p, replies = state(ident)
    assert p["special_conditions"] == "без лестниц" and p["unresolved_condition"]
    assert len(replies) == 1 and replies[0].endswith("?")


def test_public_match_cannot_claim_participation_from_observation(monkeypatch):
    from services.api.viapol import dialogue
    from tests.test_dialogue_graph import DAY, STAMP, URL

    monkeypatch.setattr(dialogue, "approved_fragments", lambda t, fields, **kw: fields)
    requests = []
    def answer(cfg, role, instruction, content):
        payload = json.loads(content)
        requests.append(instruction)
        if instruction == assessment.VERIFY:
            return json.dumps({"supported": False})
        return json.dumps({"results": [{"ref": payload["candidates"][0]["ref"], "condition": 1,
                           "status": "confirmed", "quote": 1}]})
    monkeypatch.setattr(dialogue, "_call_model", answer)
    card = {"url": URL, "date": DAY}
    observation = {URL: {"source": URL, "checked_at": STAMP, "cached": False}}
    turn = {"lang": "ru", "cfg": store.local_defaults(include_local=False)}
    needed = [{"description": "Лепить самому", "condition_id": 1, "kind": "required"}]
    assert assessment.evaluate(turn, [card], observation, needed, ["Мастер показывает, как лепят из глины."])
    assert assessment.VERIFY in requests
    assert card["matches"][0]["status"] == "unknown"


def test_repetition_preserves_current_matches_but_change_invalidates_them():
    from services.api.viapol import ingress

    source = apply({}, 1, {"op": "add", "kind": "required", "description": "наблюдать за гончаром"})["profile"]
    source["options"] = [{"key": "a", "matches": [{"status": "confirmed", "condition_id": 1}],
                          "advantages": ["Подтверждено — наблюдение"]}]
    repeat = apply(source, 2, {"op": "repeat", "target": 1})["profile"]
    assert repeat["options"] == source["options"]
    assert not ingress.preferences_changed(source, repeat)
    replaced = apply(repeat, 3, {"op": "replace", "kind": "required", "target": 1,
                                 "description": "самому работать за кругом"})["profile"]
    assert ingress.preferences_changed(repeat, replaced)
    assert replaced["options"] == [{"key": "a"}] and source["options"][0]["matches"]


def test_reviewed_match_binds_condition_and_evidence(client, tools, monkeypatch):
    from services.api.viapol import domain_mcp
    from tests.test_dialogue_graph import DAY, STAMP, URL, observation

    ident, send = channel_session(client, "telegram", "ru")
    proof = "Мастер показывает, как лепить из глины."
    need = "Самому лепить из глины"
    checked = []
    def propose(role, payload):
        if "registry" in payload:
            return {"supported": True, "duplicates": []}
        if "claims" in payload:
            [claim] = payload["claims"]
            [condition] = payload["conditions"]
            [statement] = claim["statements"]
            checked.append((condition["description"], condition["kind"], statement["status"],
                            statement["quote"], claim["evidence"]))
            return {"supported": False}
        if "candidates" in payload:
            return {"results": [{"ref": payload["candidates"][0]["ref"], "condition": 1,
                                 "status": "confirmed", "quote": 1}]}
        return {"intent": "plan", "people": 1, "date_options": [{"start": DAY, "end": DAY}],
                "condition_edits": [{"op": "add", "description": need, "kind": "required"}]}
    install(monkeypatch, propose)
    monkeypatch.setattr(domain_mcp, "catalog_for_period", lambda query: observation())
    monkeypatch.setattr(domain_mcp, "published_program", lambda query: domain_mcp.ProgramObservation.model_validate({
        "source": URL, "checked_at": STAMP, "cached": False,
        "data": {"title": "Мастерская", "description": [proof], "included": []}}))
    send(1, "Хочу сам лепить из глины, еду один " + DAY)
    assert checked and all(item == (need, "required", "confirmed", proof, proof) for item in checked)
    profile, replies = state(ident)
    assert profile["options"][0]["matches"][0]["status"] == "unknown"
    assert "Подтверждено" not in str(replies)


def test_assessment_cannot_forward_unscreened_presentation_metadata(monkeypatch):
    from services.api.viapol import dialogue
    from tests.test_dialogue_graph import DAY, STAMP, URL

    condition = {"kind": "preferred", "description": "прогулка", "condition_id": 7,
                 "public_description": "закрытая метка"}
    sent = []
    def approve(turn, fields, **kwargs):
        return [value.replace("закрытая метка", "<данные>") for value in fields]
    def model(cfg, role, instruction, content):
        sent.append(content)
    monkeypatch.setattr(dialogue, "approved_fragments", approve)
    monkeypatch.setattr(dialogue, "_call_model", model)
    assessment.evaluate({"lang": "ru", "cfg": store.local_defaults(include_local=False)},
                        [{"url": URL, "date": DAY}], {URL: {"checked_at": STAMP}},
                        [condition], ["Прогулка по парку."])
    assert all("закрытая метка" not in text for text in sent)


@pytest.mark.parametrize("clarify", [True, False])
def test_uncertain_wish_preserves_independent_validated_changes(client, tools, monkeypatch, clarify):
    ident, send = channel_session(client, "pwa", "en")
    with store.connect() as db:
        db.execute("UPDATE cases SET state=%s WHERE id=%s",
                   (Jsonb({"duration_days": 2, "special_conditions": "avoid stairs"}), ident))

    def respond(role, payload):
        if "registry" in payload:
            return {"supported": False, "clarify": clarify, "duplicates": []}
        return {"intent": "plan", "message_language": "en", "clear": ["duration_days"],
                "people": 3, "budget": {"amount": "215", "currency": "BYN", "basis": "person"},
                "date_options": [{"start": "2032-10-04", "end": "2032-10-04"}],
                "earliest_departure": "11:15", "condition_edits": [{"op": "remove", "target": 1}]}

    install(monkeypatch, respond)
    send(1, "Three people, 4 October 2032 after 11:15. Up to 215 BYN each, any duration. Perhaps stairs are OK.")
    profile, replies = state(ident)
    assert profile["special_conditions"] == "avoid stairs" and profile["unresolved_condition"]
    assert profile.get("people") == 3 and "duration_days" not in profile
    assert profile["budget"] == {"amount": "215", "currency": "BYN", "basis": "person"}
    assert profile["start"] == profile["end"] == "2032-10-04" and profile["earliest_departure"] == "11:15"
    assert len(replies) == 1 and replies[0].endswith("?") and not profile.get("options")


def test_wish_review_distinguishes_current_request_and_separate_filters(client, tools, monkeypatch):
    ident, send = channel_session(client, "widget", "en")
    with store.connect() as db:
        db.execute("UPDATE cases SET state=%s WHERE id=%s", (Jsonb({"people": 2, "duration_days": 1}), ident))
    question = "On 4 October 2032. We want a chance to try spinning wool."
    proposals = []
    checks = []

    def respond(role, payload):
        if "registry" in payload:
            checks.append(payload)
            if len(checks) == 1:
                return {"supported": False, "duplicates": [], "reason": "altered_meaning"}
            return {"supported": True, "duplicates": []}
        proposals.append(payload)
        description = "A spinning demonstration" if len(proposals) == 1 else "Try spinning wool ourselves"
        return {"intent": "clarify", "message_language": "en",
                "date_options": [{"start": "2032-10-04", "end": "2032-10-04"}],
                "condition_edits": [{"op": "add", "kind": "preferred", "description": description}],
                "clarification": {"missing": ["location"], "question": "Which town will you leave from?"}}

    install(monkeypatch, respond)
    send(1, question)
    assert checks[0].get("current") == [question]
    assert checks[0]["context"] and question not in checks[0]["context"]
    assert {"date_options", "duration_days", "people"} <= set(checks[0]["filters"])
    assert proposals[1]["correction"]["issue"] == "altered_meaning"
    assert len(checks) == 2
    assert preferences.conditions(state(ident)[0])[0].description == "Try spinning wool ourselves"


@pytest.mark.parametrize(("lang", "reply"), [
    ("ru", "В программе указан показ работы пряхи. Участие гостей не подтверждено."),
    ("en", "A spinning demonstration is listed. Guest participation is unconfirmed."),
])
def test_program_answer_not_an_internal_label_or_raw_evidence(lang, reply):
    turn = {"profile": {}, "lang": lang, "requested_results": ["program"]}
    [request] = assessment.wishes(turn)
    finding = request | {"status": "partial", "cached": False, "quote": "20 18. 09:15. 120 km."}
    assert not assessment.condition_label(finding, lang)
    assert list(assessment.lines({"matches": [finding | {"answer": reply}]}, lang)) == [reply]
    assert not any("120 km" in text for text in assessment.lines({"matches": [finding]}, lang))


def test_program_inquiry_is_not_a_new_or_removed_wish(monkeypatch):
    from services.api.viapol import wish_review

    previous = apply({}, 5, {"op": "add", "kind": "required", "description": "Прясть шерсть самому"})["profile"]
    question = "В этой программе я сяду за прялку сам или только посмотрю?"
    turn = {"lang": "ru", "message_id": 7, "model_messages": [(question, None)], "profile": previous}
    result = {"profile": previous.copy(), "intent": "program", "topics": ["прялку"]}
    observed = []

    def propose(t, instruction, content, validate):
        payload = json.loads(content)
        observed.append(payload)
        if payload.get("task") == "program" and payload.get("changed") == []:
            return validate('{"supported":true,"duplicates":[]}')
        return validate('{"supported":false,"duplicates":[],"reason":"omitted_need"}')

    monkeypatch.setattr(assessment, "propose", propose)
    prepared = [question, "Обсуждали валяние из шерсти"]
    assert wish_review.review(turn, result, prepared, lambda _, fields, **kw: fields) == "ok"
    assert observed[0]["current"] == [question]
    assert previous == result["profile"]
    changed = apply(previous, 7, {"op": "remove", "target": 1})["profile"]
    assert wish_review.review(turn, result | {"profile": changed}, prepared,
                              lambda _, fields, **kw: fields) == "omitted_need"
    assert observed[1]["changed"] == [1]


def test_correction_distinguishes_locally_masked_wish_from_a_missing_need(monkeypatch):
    from services.api.viapol import wish_review

    proposal = apply({}, 8, {"op": "add", "kind": "required", "description": "Место для отдыха",
                             "public_description": "Возможность присесть"})
    data = {"lang": "ru", "message_id": 8, "model_messages": [("Нужен стул", None)]}
    monkeypatch.setattr(assessment, "propose", lambda *_: pytest.fail("Unapproved field sent to review"))
    outcome = wish_review.review(data, proposal, ["Нужен стул"],
                                 lambda _, fields, **kw: [fields[0], "<данные>"])
    assert outcome == "unsafe_wording"


def test_bilingual_wish_correction_distinguishes_unchanged_and_new_terms(monkeypatch):
    from services.api.viapol import wish_review

    old = apply({}, 8, {"op": "add", "kind": "required", "description": "indoor visit"})["profile"]
    current = apply(old, 9, {"op": "add", "kind": "preferred", "description": "старинные интерьеры"})
    question = "А старинные интерьеры есть?"
    turn = {"lang": "en", "message_id": 9, "model_messages": [(question, None)], "profile": old}
    captured = []

    def review(t, instruction, content, validate):
        captured.append(json.loads(content))
        return validate('{"supported":false,"duplicates":[],"reason":"wrong_language"}')

    monkeypatch.setattr(assessment, "propose", review)
    issue = wish_review.review(turn, current | {"lang": "ru"}, [question], lambda _, fields, **kw: fields)
    assert issue == "wrong_language"
    assert captured[0]["retained"] == [1] and captured[0]["changed"] == [2]
    assert captured[0]["language"] == "ru"


def test_unresolved_wish_asks_for_the_actual_missing_distinction(client, tools, monkeypatch):
    ident, send = channel_session(client, "pwa", "ru")
    seen = []
    specific = "Нужен полностью крытый маршрут или подойдут короткие переходы по улице?"

    def respond(role, payload):
        if isinstance(payload, list):
            seen.append("checked")
            return {"supported": True, "issues": []}
        if "registry" in payload:
            return {"supported": False, "duplicates": [], "clarify": True}
        if "task" in payload:
            seen.append("asked")
            return {"missing": ["допустимость переходов на улице"], "question": specific}
        return {"intent": "plan", "condition_edits": [
            {"op": "add", "kind": "required", "description": "маршрут в помещении"}]}

    install(monkeypatch, respond)
    send(1, "Интересуют здания, если выходить, то ненадолго, но лучше совсем не выходить")
    profile, replies = state(ident)
    assert seen == ["asked", "checked"]
    assert replies == [specific]
    assert profile["pending_clarification"]["question"] == specific
    assert profile["unresolved_condition"] and not profile.get("conditions")


def test_negative_wish_review_records_only_the_validated_reason(monkeypatch):
    from services.api.viapol import diagnostics, dialogue, wish_review

    events = []
    rejection = {"supported": False, "duplicates": [], "reason": "wrong_language"}
    monkeypatch.setattr(dialogue, "_call_model", lambda *_: json.dumps(rejection))
    monkeypatch.setattr(dialogue, "_record", lambda *args, **kwargs: events.append(args[3]))
    turn = {"cfg": store.local_defaults(include_local=False), "lang": "ru", "message_id": 10,
            "model_messages": [("в помещении", None)]}
    proposal = apply({}, 10, {"op": "add", "kind": "required", "description": "indoors"})
    assert wish_review.review(turn, proposal, ["в помещении"], lambda _, fields, **kw: fields) == "wrong_language"
    assert events == ["wrong_language"]
    assert diagnostics.Step(kind="check", stage="semantic", result=events[0], duration=0, started=0).result == events[0]


def test_no_second_generic_question_when_the_first_did_not_resolve_the_need(monkeypatch):
    from services.api.viapol import agenda, clarifications, dialogue

    turn = {"cfg": {}, "profile": {"unresolved_condition": 1}, "lang": "ru", "intent": "practical_need"}
    turn["agenda"] = agenda.Agenda.start(turn)
    monkeypatch.setattr(clarifications, "ask", lambda t, _: dialogue.unavailable_reply(t))
    first = dialogue.clarify_wish(turn)
    assert first["asks_tourist"]
    second = dialogue.clarify_wish(turn | {"profile": first["profile"]})
    assert not second.get("asks_tourist") and second["reply"] != first["reply"]
    assert second["actions"][0]["action"] == "/staff"


def test_refinement_keeps_the_old_identity_and_the_more_specific_reviewed_wording():
    profile = apply({}, 4, {"op": "add", "kind": "preferred",
                            "description": "архитектура"})["profile"]
    detail = "архитектура, особенно деревянное зодчество"
    profile = apply(profile, 6, {"op": "add", "kind": "preferred", "description": detail,
                                 "public_description": detail},
                    {"op": "add", "kind": "preferred", "description": "народная музыка"})["profile"]
    preferences.reconcile(profile, [{"keep": 1, "aliases": [2], "wording_from": 2}], 6)
    first, second, independent = preferences.conditions(profile)
    assert first.active and first.id == 1 and first.description == first.public_description == detail
    assert first.created_by == 4 and first.changed_by == 6 and first.history[-1].description == "архитектура"
    assert second.alias_of == 1 and not second.active
    assert independent.active and len(assessment.wishes({"profile": profile})) == 2


@pytest.mark.parametrize("source", [3, 42])
def test_refinement_cannot_substitute_an_unrelated_condition(source):
    profile = apply({}, 5, *[{"op": "add", "kind": "preferred", "description": text}
                            for text in ("здания", "архитектура", "ручной труд")])["profile"]
    before = json.dumps(profile)
    with pytest.raises(ValueError):
        preferences.reconcile(profile, [{"keep": 1, "aliases": [2], "wording_from": source}], 5)
    assert json.dumps(profile) == before


@pytest.mark.parametrize(("lang", "prior", "translated"), [
    ("en", "Пешая часть до часа", "Walk for up to one hour"),
    ("ru", "Indoor workshop", "Мастерская в помещении"),
])
def test_retained_label_in_previous_language_requires_correction(monkeypatch, lang, prior, translated):
    from services.api.viapol import wish_review

    old = apply({}, 8, {"op": "add", "kind": "required", "description": prior})["profile"]
    turn = {"lang": lang, "message_id": 9, "model_messages": [("...", None)], "profile": old}
    current = {"profile": old.copy(), "intent": "plan", "lang": lang}
    monkeypatch.setattr(assessment, "propose",
                        lambda t, i, c, validate: validate('{"supported":true,"duplicates":[]}'))

    def review(result):
        return wish_review.review(turn, result, ["..."], lambda _, fields, **kw: fields)

    assert review(current) == "wrong_language"
    assert not assessment.condition_label(assessment.wishes(current)[0], lang)
    fixed = apply(old, 9, {"op": "replace", "target": 1, "kind": "required",
                           "description": prior, "public_description": translated})
    assert review(fixed) == "ok"
    assert assessment.condition_label(assessment.wishes(fixed)[0], lang) == translated


@pytest.mark.parametrize("destination", [None, "Полоцк", "Пинск"])
def test_interest_review_distinguishes_destination_and_departure(monkeypatch, destination):
    from services.api.viapol import wish_review

    request = "Покажите деревянную архитектуру Полоцка, отправление из Минска."
    state = {"lang": "ru", "message_id": 7, "model_messages": [(request, None)]}
    current = apply({}, 7, {"op": "add", "kind": "preferred", "description": "деревянная архитектура"},
                    departure_city="Минск", route=destination)
    screened = []

    def approve(t, fields, **kw):
        screened.extend(fields)
        return fields

    def review(t, instruction, content, validate):
        data = json.loads(content)
        assert data["locations"]["departure_city"] == "Минск" and "Минск" in screened
        if data["locations"]["route"] != "Полоцк":
            return validate('{"supported":false,"duplicates":[],"reason":"omitted_need"}')
        assert "Полоцк" in screened
        return validate('{"supported":true,"duplicates":[]}')

    monkeypatch.setattr(assessment, "propose", review)
    result = wish_review.review(state, current, [request], approve)
    assert result == ("ok" if destination == "Полоцк" else "omitted_need")


def test_location_cannot_bypass_fragment_review(monkeypatch):
    from services.api.viapol import wish_review

    current = apply({}, 7, {"op": "add", "kind": "preferred", "description": "архитектура"}, route="Полоцк")
    state = {"lang": "ru", "message_id": 7, "model_messages": [("...", None)]}
    monkeypatch.setattr(assessment, "propose", lambda *_: pytest.fail("Unapproved location"))
    assert wish_review.review(state, current, ["..."], lambda t, fields, **kw: [
        "<данные>" if f == "Полоцк" else f for f in fields]) == "unsafe_wording"
