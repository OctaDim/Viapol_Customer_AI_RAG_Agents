"""AE184–185. The subject of a question and the referenced departures are independent."""
import json
from datetime import UTC, datetime

import pytest

from services.api.viapol import (
    catalog_workflow,
    dialogue,
    domain_mcp,
    privacy,
    source_mcp,
)
from tests.test_dialogue_graph import STAMP, URL, observation
from tests.test_model_privacy import provider, turn

WHEEL = "Visitors can try the pottery wheel."
LOOM = "The weaver demonstrates the loom."
WALK = "A walk through Trinity Suburb is included."
RIDE = "The group drives through Trinity Suburb."


def graph(monkeypatch, profile, question, proposal, sources, generate, check, **extra):
    monkeypatch.setattr(privacy, "entity_spans", lambda *_: [])
    monkeypatch.setattr(source_mcp, "enabled", lambda: True)
    monkeypatch.setattr(catalog_workflow, "definitions", lambda _: [])
    catalogue = extra.pop('catalogue', None)
    reads = []
    def read(t, name, args):
        reads.append((name, args))
        if name == "read_catalog" and catalogue is not None:
            return catalogue
        assert name == "read_program"
        url = args["url"]
        lines = sources.get(url)
        if lines is None:
            raise domain_mcp.ToolResultUnavailable()
        return domain_mcp.ProgramObservation.model_validate({
            "source": url, "checked_at": STAMP, "cached": False,
            "data": {"title": "Trip", "description": lines, "included": []}})
    monkeypatch.setattr(catalog_workflow, "read", read)
    def model(body):
        data = json.loads(body["messages"][-1]["content"])
        if "claims" in data:
            response = check(data)
        elif "candidates" in data:
            response = generate(data)
        else:
            response = proposal
        return json.dumps(response)
    state = turn("en")
    state.update(text=question, context_read=True, profile=profile,
                 model_messages=[(question, datetime.now(UTC))], **extra)
    with provider(monkeypatch, answer=model):
        return dialogue.build_graph(None).invoke(state), reads


def statement(ref, line, part=1):
    return {"ref": ref, "condition": 1, "part": part, "status": "confirmed", "quote": line, "answer": line}


@pytest.mark.parametrize("subject,right,wrong", [("pottery wheel", WHEEL, LOOM), ("loom", LOOM, WHEEL)])
@pytest.mark.parametrize("prior", [False, True])
def test_supported_statement_on_wrong_topic_is_repaired(monkeypatch, subject, right, wrong, prior):
    from services.api.viapol.case_context import Message

    card = observation().rows[0].model_dump()
    profile = {"chosen": card, "people": 3, "route": "Мир"}
    requests, checks = [], []
    def generate(data):
        requests.append(data)
        ref = data["candidates"][0]["ref"]
        return {"results": [statement(ref, right if data.get("correction") else wrong)]}
    def verify(data):
        checks.append(data)
        row = data["claims"][0]["statements"][0]
        if row["answer"] == wrong:
            return {"supported": False, "issues": [{"ref": row["ref"], "condition": 1, "reason": "wrong_subject"}]}
        return {"supported": True}
    history = [Message(id=i, author="ai" if i % 2 else "tourist", body=wrong) for i in range(1, 11)]
    result, reads = graph(monkeypatch, profile, "What about the " + subject + "?",
                          {"intent": "program", "topics": [subject]}, {URL: [WHEEL, LOOM]}, generate,
                          verify, conversation=history if prior else [], message_id=11)
    assert right in result["reply"] and wrong not in result["reply"]
    assert len(reads) == 1 and len(checks) == len(requests) == 2
    assert all(d["conditions"][0]["topics"] == [subject] for d in [*requests, *checks])
    assert result["profile"]["route"] == "Мир" and result["profile"]["chosen"] == card
    assert "wrong_subject" in str(requests[1]["correction"])


@pytest.mark.parametrize("same", [True, False])
def test_compare_all_referenced_programs_before_asking(monkeypatch, same):
    first = observation().rows[0].model_dump()
    second = first | {"url": "https://viapol.by/other.htm", "title": "City tour", "key": "9"}
    profile = {"options": [first, second], "chosen": second, "people": 3}
    def generate(data):
        return {"results": [statement(c["ref"], WALK if WALK in c["evidence"] else RIDE)
                            for c in data["candidates"]]}
    def check(data):
        assert len(data["claims"]) == 2
        return {"supported": True}
    result, reads = graph(monkeypatch, profile, "Is there a walk through Trinity Suburb?",
        {"intent": "program", "topics": ["walk through Trinity Suburb"], "program_refs": [1, 2]},
        {URL: [WALK], second["url"]: [WALK if same else RIDE]}, generate, check)
    assert len(reads) == 2 and not result.get("asks_tourist")
    assert result["reply"].count(WALK) == 1 and (RIDE in result["reply"]) != same
    assert all(c["title"] in result["reply"] for c in profile["options"])
    assert result["profile"]["chosen"] == second and result["profile"]["people"] == 3
    assert set(result["answer_basis"]["programs"]) == {URL, second["url"]}


@pytest.mark.parametrize("repeat", range(3))
def test_indirect_reference_to_discussed_program_has_no_new_link_prompt(monkeypatch, repeat):
    card = observation().rows[0].model_dump()
    profile = {"discussed_programs": [card]}
    def generate(data):
        ref = data["candidates"][0]["ref"]
        return {"results": [statement(ref, WALK), {"ref": ref, "part": 2, "condition": 1,
                "quote": "", "status": "unknown", "answer": "Skipping this walk is not confirmed."}]}
    result, reads = graph(monkeypatch, profile, "Can I skip the walk through Trinity Suburb?",
        {"intent": "program", "topics": ["walk through Trinity Suburb", "skip"], "program_refs": [1]},
        {URL: [WALK]}, generate, lambda _: {"supported": True})
    assert len(reads) == 1 and WALK in result["reply"] and "Skipping" in result["reply"]
    assert not result.get("asks_tourist") and not result.get("handoff")


def test_forged_reference_does_not_authorize_lookup(monkeypatch):
    profile = {"options": [observation().rows[0].model_dump()]}
    result, reads = graph(monkeypatch, profile, "What about lunch?",
        {"intent": "program", "program_refs": [7]}, {}, lambda _: {}, lambda _: {})
    assert not reads and result.get("unavailable")


def test_unmatched_landmark_does_not_hide_visible_program(monkeypatch):
    card = observation().rows[0].model_dump()
    def generate(data):
        return {"results": [statement(data["candidates"][0]["ref"], WALK)]}
    result, reads = graph(monkeypatch, {"options": [card]}, "Can we walk through Trinity Suburb?",
        {"intent": "program", "program_name": "Trinity Suburb", "topics": ["walk through Trinity Suburb"]},
        {URL: [WALK]}, generate, lambda _: {"supported": True})
    assert WALK in result["reply"] and len(reads) == 1


def test_explicit_comparison_can_address_third_program():
    from services.api.viapol import questions

    cards = [observation().rows[0].model_dump() | {"title": str(i), "url": f"https://viapol.by/{i}.htm"}
             for i in range(3)]
    t = {"text": "Compare those alternatives", "referenced_cards": [cards[0], cards[2]],
         "profile": {"options": cards}}
    assert questions.comparison_cards(t, False) == [cards[0], cards[2]]


def test_history_does_not_supply_fabricated_topic(monkeypatch):
    profile = {"options": [observation().rows[0].model_dump()]}
    result, reads = graph(monkeypatch, profile, "What about the wheel?",
        {"intent": "program", "topics": ["loom"]}, {}, lambda _: {}, lambda _: {})
    assert not reads and result.get("unavailable")


def test_date_and_ordinal_must_be_confirmed_even_when_model_resolves_reference(monkeypatch):
    first = observation().rows[0].model_dump()
    second = first | {"date": "2032-01-04", "key": "9"}
    profile = {"options": [first, second], "previous_options": [second, first]}
    result, reads = graph(monkeypatch, profile, "Is lunch included on the second trip?",
        {"intent": "program", "topics": ["lunch"], "ordinal": 2, "program_refs": [2],
         "clarification": {"question": "Which departure did you mean?", "missing": ["departure"]}},
        {}, lambda _: {}, lambda _: {})
    assert not reads and len(result["actions"]) == 2
    assert result["profile"]["program_question"]["text"].startswith("Is lunch")


def test_multiple_subjects_without_full_coverage_do_not_publish(monkeypatch):
    profile = {"options": [observation().rows[0].model_dump()]}
    checks = []
    def verify(data):
        checks.append(data)
        row = data["claims"][0]["statements"][0]
        return {"supported": False, "issues": [{"ref": row["ref"], "condition": 1, "reason": "incomplete_answer"}]}
    result, _ = graph(monkeypatch, profile, "Is there a loom and a pottery wheel?",
        {"intent": "program", "topics": ["loom", "pottery wheel"]}, {URL: [WHEEL, LOOM]},
        lambda data: {"results": [statement(data["candidates"][0]["ref"], LOOM)]}, verify)
    assert checks and LOOM not in result["reply"]
    assert all(c["conditions"][0]["topics"] == ["loom", "pottery wheel"] for c in checks)


def test_common_response_is_impossible_when_one_program_is_missing(monkeypatch):
    first = observation().rows[0].model_dump()
    second = first | {"url": "https://viapol.by/other.htm", "title": "City tour", "key": "9"}
    result, reads = graph(monkeypatch, {"options": [first, second]}, "Is there a walk?",
        {"intent": "program", "topics": ["walk"]}, {URL: [WALK]},
        lambda data: {"results": [statement(data["candidates"][0]["ref"], WALK)]},
        lambda _: {"supported": True})
    assert len(reads) == 2 and WALK in result["reply"]
    assert "City tour" in result["reply"] and "could not verify" in result["reply"]


def test_switching_topic_preserves_search_without_explicit_changes(monkeypatch):
    profile = {"people": 2, "route": "Мир", "chosen": observation().rows[0].model_dump()}
    result, _ = graph(monkeypatch, profile, "Can one person try the loom?",
        {"intent": "program", "topics": ["loom"], "people": 1}, {URL: [LOOM]},
        lambda data: {"results": [statement(data["candidates"][0]["ref"], LOOM)]},
        lambda _: {"supported": True})
    assert result["profile"]["people"] == 2 and result["profile"]["route"] == "Мир"


def test_discussed_departure_keeps_its_identity_in_a_new_selection(monkeypatch):
    from services.api.viapol import questions

    card = observation().rows[0].model_dump()
    other = card | {"date": "2035-04-15"}
    profile = {"options": [other, card]}
    questions.remember_discussion(profile, [card])
    approved = dialogue.approved_fragments
    seen = []

    def observe(state, fragments, **kwargs):
        for fragment in fragments:
            if '"visible_programs"' in fragment:
                seen.append([row["discussed"] for row in json.loads(fragment)["visible_programs"]])
        return approved(state, fragments, **kwargs)

    monkeypatch.setattr(dialogue, "approved_fragments", observe)
    graph(monkeypatch, profile, "What about lunch?", {"intent": "program", "program_refs": [2]},
          {URL: [WALK]}, lambda _: {}, lambda _: {})
    assert seen == [[False, True]]


def test_compared_links_remain_visible_without_replacing_the_selection(monkeypatch):
    from services.api.viapol import questions

    prior = observation().rows[0].model_dump()
    profile = {"options": [prior], "chosen": prior}
    links = ["https://viapol.by/lake.htm", "https://viapol.by/park.htm"]
    monkeypatch.setattr(questions, "stored_cards", lambda db, t, url: [{"title": "Park", "url": url}])
    monkeypatch.setattr(questions, "published_details", lambda *args: {})
    monkeypatch.setattr(questions.company_facts, "read", lambda t: [])
    t = {"lang": "en", "text": "Compare these trips", "linked_comparison": True}
    result = questions.compare_links(None, t, profile, links)
    updated = result.get("profile", profile)
    assert [c["url"] for c in updated.get("discussed_programs", [])] == links
    assert updated["options"] == [prior] and updated["chosen"] == prior


@pytest.mark.parametrize("intent", ["compare", "program"])
def test_explicit_destination_overrides_unrelated_visible_references(monkeypatch, intent):
    old = observation().rows[0].model_dump()
    profile = {"options": [old], "chosen": old, "route": old["route"]}
    catalogue = observation()
    urls = ["https://viapol.by/lake.htm", "https://viapol.by/park.htm"]
    catalogue.rows.extend([catalogue.rows[0].model_copy(update={
        "title": title, "route": "Витебск", "url": url, "key": str(i)})
        for i, (title, url) in enumerate(zip(["Lake", "Park"], urls, strict=True))])
    def generate(data):
        return {"results": [statement(c["ref"], LOOM) for c in data["candidates"]]}
    result, reads = graph(monkeypatch, profile, "What about the loom in Vitebsk?",
        {"intent": intent, "program_destination": "Витебск", "topics": ["loom in Vitebsk"], "program_refs": [1]},
        {url: [LOOM] for url in urls}, generate, lambda _: {"supported": True}, catalogue=catalogue)
    assert {args["url"] for name, args in reads if name == "read_program"} == set(urls)
    assert "Lake" in result["reply"] and "Park" in result["reply"]
    assert result["profile"]["route"] == old["route"] and result["profile"]["chosen"] == old
    assert {c["url"] for c in result["profile"]["discussed_programs"]} == set(urls)


def test_named_comparison_does_not_discard_the_new_subject():
    from services.api.viapol import telegram_intent

    parsed = telegram_intent.apply(json.dumps({"intent": "compare", "program_name": "Город над рекой"}),
                                   {"route": "Брест"}, datetime.now(UTC).date(), {})
    assert parsed["program_name"] == "Город над рекой" and parsed["profile"]["route"] == "Брест"


def test_new_destination_requires_a_current_topic(monkeypatch):
    card = observation().rows[0].model_dump()
    result, reads = graph(monkeypatch, {"options": [card]}, "What about admission?",
        {"intent": "program", "program_destination": card["route"]},
        {URL: [LOOM]}, lambda _: {}, lambda _: {})
    assert not reads and result.get("unavailable")


def test_comparing_a_different_pair_does_not_query_the_chosen_trip(monkeypatch):
    from services.api.viapol import agenda, related_tasks

    state = turn("en")
    prior = observation().rows[0].model_dump()
    pair = [prior | {"url": f"https://viapol.by/trip{i}.htm"} for i in range(2)]
    state.update(intent="compare", referenced_cards=pair, profile={"chosen": prior},
                 agenda=agenda.Agenda.start(state))
    reads = []
    monkeypatch.setattr(related_tasks, "request_knowledge", lambda t, card: reads.append(card))
    related_tasks.prepare(state)
    assert state["agenda"].evidence["cards"] == pair and not reads


@pytest.mark.parametrize("intent", ["program", "compare"])
def test_common_qualified_statement_has_support_in_each_program(monkeypatch, intent):
    first = observation().rows[0].model_dump()
    second = first | {"url": "https://viapol.by/another.htm", "title": "Second tour", "key": "9"}
    from services.api.viapol import company_facts

    monkeypatch.setattr(company_facts, "read", lambda _: [])
    wording = "The weaver demonstrates the loom, but trying it yourself is not confirmed."

    def generate(data):
        return {"results": [statement(c["ref"], LOOM) | {"status": "partial", "answer": wording}
                            for c in data["candidates"]]}

    def validate(data):
        assert len(data["claims"]) == 2
        assert all(LOOM in c["evidence"] for c in data["claims"])
        return {"supported": True}

    result, reads = graph(monkeypatch, {"options": [first, second]}, "Can we use the loom ourselves?",
                          {"intent": intent, "topics": ["loom"], "program_refs": [1, 2]},
                          {URL: [LOOM], second["url"]: [LOOM]}, generate, validate)
    assert len([r for r in reads if r[0] == "read_program"]) == 2
    assert result["reply"].count(wording) == 1
    assert first["title"] in result["reply"] and second["title"] in result["reply"]


def test_technical_failure_during_correction_keeps_original_question_for_staff(monkeypatch):
    from services.api.viapol import assessment, turn_limits

    first = observation().rows[0].model_dump()
    second = first | {"url": "https://viapol.by/b.htm", "title": "Park", "key": "b"}
    attempts = []
    original = dialogue._call_model

    def answer(settings, role, instruction, content):
        if instruction == assessment.EXPLAIN:
            attempts.append(role)
            if len(attempts) > 1:
                return turn_limits.Failure("rate_limit")
        return original(settings, role, instruction, content)

    def generate(data):
        return {"results": [statement(c["ref"], WALK) for c in data["candidates"]]}

    def reject(data):
        ref = data["claims"][0]["statements"][0]["ref"]
        return {"supported": False, "issues": [{"ref": ref, "condition": 1, "reason": "wrong_subject"}]}

    monkeypatch.setattr(dialogue, "_call_model", answer)
    result, _ = graph(monkeypatch, {"options": [first, second]}, "How long is the walk?",
                      {"intent": "program", "topics": ["walk"], "program_refs": [1, 2]},
                      {URL: [WALK], second["url"]: [WALK]}, generate, reject, message_id=77)
    assert attempts == ["primary", "primary", "fallback"]
    assert result.get("unavailable") and result["profile"]["fallback_question"] == 77
    assert result["actions"][0]["action"] == "staff-question:77"
    assert WALK not in result["reply"]


def test_recovery_after_both_providers_fail_cannot_start_a_new_pair():
    from services.api.viapol import turn_limits

    cfg = turn("en")["cfg"]
    event = {"diagnostics": {"attempts": [{"started": 0.0, "steps": [
        {"kind": "action", "stage": "semantic", "result": "both_failed", "started": 1.0, "duration": 0.0}
    ]}]}}
    restored = turn_limits.Budget(cfg, {"event": event, "work_text": "Travel"})
    assert not restored.model()
    assert turn_limits.Budget(cfg).model()
