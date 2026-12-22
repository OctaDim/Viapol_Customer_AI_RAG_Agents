"""AE2 / AE165. The proposed wording survives public delivery only after API checks."""

import json
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest
from psycopg.types.json import Jsonb

from services.api.viapol import dialogue, domain_mcp, store, turn_limits
from tests.test_case_context import client as client  # noqa: PLC0414
from tests.test_case_context import tools as tools  # noqa: PLC0414
from tests.test_dialogue_graph import DAY, STAMP, URL, channel_session, observation
from tests.test_model_privacy import configure_telegram_models
from tests.test_telegram_isolation import mock_model


def install(monkeypatch, respond):
    configure_telegram_models()
    monkeypatch.setattr(dialogue.privacy, "entity_spans", lambda *args: [])

    def model(settings, role, instruction, content):
        if role == "controller":
            return "SAFE"
        response = respond(role, json.loads(content))
        if isinstance(response, turn_limits.Failure):
            return response
        return json.dumps(response, ensure_ascii=False) if response else None

    mock_model(monkeypatch, model)


def state(ident):
    with store.connect() as db:
        profile = db.execute("SELECT state FROM cases WHERE id=%s", (ident,)).fetchone()["state"]
        answers = db.execute("SELECT body FROM messages WHERE case_id=%s AND author='ai' ORDER BY id", (ident,))
        return profile, [row["body"] for row in answers]


@pytest.mark.parametrize("channel", ["telegram", "pwa", "widget"])
@pytest.mark.parametrize("lang", ["ru", "en"])
@pytest.mark.parametrize("variant", [0, 1])
def test_train_connection_and_group(client, tools, monkeypatch, channel, lang, variant):
    ident, send = channel_session(client, channel, lang)
    wording = {
        "ru": ["Во сколько успеете к месту сбора с поезда и сколько вас будет?",
               "Когда после поезда сможете присоединиться к группе и сколько вас вместе с детьми?"],
        "en": ["When can you get to the meeting point after the train and how many are travelling?",
               "How many of you will join us and when can you be there after your train?"],
    }[lang][variant]
    turns = []

    def respond(role, data):
        turns.append(data)
        if len(turns) == 1:
            return {"intent": "clarify", "route": "Несвиж", "date_options": [{"start": DAY, "end": DAY}],
                    "clarification": {"missing": ["arrival after train transfer", "party size"], "question": wording}}
        return {"intent": "plan", "people": 2, "earliest_departure": "10:00"}

    def times(query):
        result = observation()
        first = result.rows[0]
        result.rows = [first.model_copy(update={"start_time": "09:30"}),
                       first.model_copy(update={"key": "8", "start_time": "10:15"})]
        return result

    install(monkeypatch, respond)
    monkeypatch.setattr(domain_mcp, "catalog_for_period", times)
    send(1, "В Несвиж с детьми 2032-01-03, нужно успеть с поезда" if lang == "ru"
         else "Nesvizh with children on 2032-01-03 after our train")
    profile, answers = state(ident)
    assert wording in answers[-1] and len(profile["pending_clarification"]["missing"]) == 2
    send(2, "Нас двое, раньше десяти не успеем" if lang == "ru" else "Two of us, no earlier than ten")
    profile, answers = state(ident)
    assert "arrival after train" in str(turns[1]) and "pending_clarification" not in profile
    assert profile["earliest_departure"] == "10:00" and profile["route"] == "Несвиж"
    assert [card["start_time"] for card in profile["options"]] == ["10:15"]
    assert sum(wording in answer for answer in answers) == 1


@pytest.mark.parametrize("question", [
    "Сколько человек поедет?", "Сообщите паспортные данные?", "Есть ли свободные места в каталоге?",
    "Подходит цена 190 BYN?", "Вы согласны на бронирование?", "На какую дату запланирована поездка?",
])
def test_invalid_question_cannot_be_published(client, tools, monkeypatch, question):
    ident, send = channel_session(client, "pwa", "ru")
    install(monkeypatch, lambda *_: {
        "intent": "clarify", "people": 2, "date_options": [{"start": DAY, "end": DAY}],
        "clarification": {"missing": ["train connection"], "question": question}})
    send(1, "Нас двое, едем 2032-01-03 с поезда")
    profile, answers = state(ident)
    assert answers and all(question not in text for text in answers)
    assert "pending_clarification" not in profile


def test_program_answer_precedes_date_and_the_reply_resumes_it(client, tools, monkeypatch):
    ident, send = channel_session(client, "widget", "ru")
    with store.connect() as db:
        db.execute("UPDATE cases SET state=%s WHERE id=%s",
                   (Jsonb({"chosen": {"url": URL, "title": "Несвиж"}}), ident))
    wording = "Когда вы хотели бы поехать в Несвиж?"
    calls = []

    def respond(role, data):
        calls.append(role)
        if len(calls) == 1:
            return {"intent": "program_availability", "people": 2}
        if len(calls) == 2:
            assert "Admission included" in str(data)
            return turn_limits.Failure("timeout")
        if len(calls) == 3:
            return {"missing": ["travel day"], "question": wording}
        return {"intent": "plan", "date_options": [{"start": DAY, "end": DAY}]}

    install(monkeypatch, respond)
    monkeypatch.setattr(domain_mcp, "published_program", lambda q: domain_mcp.ProgramObservation.model_validate({
        "source": URL, "checked_at": STAMP, "cached": False,
        "data": {"title": "Несвиж", "included": ["Admission included"], "description": []},
    }))
    monkeypatch.setattr(domain_mcp, "catalog_for_period", lambda q: observation(q.start))
    send(1, "Что входит и есть ли места на двоих?")
    answer = state(ident)[1][-1]
    assert calls == ["primary", "primary", "fallback"]
    assert answer.index("Admission included") < answer.index(wording)
    send(2, DAY)
    profile, answers = state(ident)
    assert profile["options"][0]["date"] == DAY and wording not in answers[-1]


def test_expired_question_is_suppressed(client, tools, monkeypatch):
    ident, send = channel_session(client, "telegram", "ru")
    waiting, release = Event(), Event()
    wording = "Во сколько сможете быть у места сбора после поезда?"

    def respond(role, data):
        if not waiting.is_set():
            waiting.set()
            assert release.wait(8)
            return {"intent": "clarify", "people": 2, "date_options": [{"start": DAY, "end": DAY}],
                    "clarification": {"missing": ["train transfer"], "question": wording}}
        return {"intent": "plan", "earliest_departure": "10:00", "same_search": True}

    install(monkeypatch, respond)
    monkeypatch.setattr(domain_mcp, "catalog_for_period", lambda q: observation())
    with ThreadPoolExecutor(1) as pool:
        pending = pool.submit(send, 1, "Двое с поезда 2032-01-03")
        try:
            assert waiting.wait(8)
            send(2, "Раньше десяти не успеем")
        finally:
            release.set()
        pending.result(timeout=10)
    profile, answers = state(ident)
    assert profile["earliest_departure"] == "10:00" and all(wording not in text for text in answers)


@pytest.mark.parametrize("blocked", [False, True])
def test_privacy_denial_cannot_trigger_the_backup(client, tools, monkeypatch, blocked):
    ident, send = channel_session(client, "widget", "en")
    wording = "How much time do you need to change trains?"
    calls = []

    def model(settings, role, instruction, content):
        if role == "controller":
            return "BLOCK" if blocked and content == wording else "SAFE"
        calls.append(role)
        if not blocked:
            return turn_limits.Failure("network_error")
        return json.dumps({"intent": "clarify", "clarification": {"missing": ["transfer time"], "question": wording}})

    configure_telegram_models()
    monkeypatch.setattr(dialogue.privacy, "entity_spans", lambda *args: [])
    mock_model(monkeypatch, model)
    send(1, "We will be changing trains")
    assert calls == (["primary"] if blocked else ["primary", "fallback"])
    profile, answers = state(ident)
    assert wording not in answers[-1] and "unavailable" in answers[-1] and profile["fallback_question"]


def test_ambiguity_must_be_present_in_current_message():
    from services.api.viapol import clarifications

    proposal = clarifications.Proposal(
        missing=["group size"], question="Сколько человек поедет?", ambiguity="двое или трое")
    turn = {"lang": "ru", "profile": {"people": 2}, "text": "В итоге трое"}
    assert not clarifications.acceptable(turn, proposal)
    assert clarifications.acceptable(turn | {"text": "Не уверен, двое или трое"}, proposal)


def test_rejected_standalone_question_uses_primary_with_safe_correction(monkeypatch):
    from services.api.viapol import clarifications
    from tests.test_model_privacy import turn

    request = turn()
    request.update(intent="plan", profile={"people": 2})
    calls = []

    def model(settings, role, instruction, content):
        if role == "controller":
            return "SAFE"
        calls.append((role, content))
        if len(calls) == 1:
            return json.dumps({"missing": ["people"], "question": "Сколько человек поедет?"})
        return json.dumps({"missing": ["arrival"], "question": "К какому времени вы приедете?"})

    monkeypatch.setattr(dialogue.privacy, "entity_spans", lambda *args: [])
    mock_model(monkeypatch, model)
    result = clarifications.ask(request, "Resolve arrival after a train connection")
    assert [role for role, _ in calls] == ["primary", "primary"]
    assert json.loads(calls[1][1]) == json.loads(calls[0][1]) | {"correction": "known_parameter"}
    assert result["profile"]["pending_clarification"]["missing"] == ["arrival"]
    assert "приедете" in result["reply"]


@pytest.mark.parametrize("channel", ["telegram", "widget", "pwa"])
def test_greeting_then_undecided_traveller_gets_contextual_choices(client, tools, monkeypatch, channel):
    ident, send = channel_session(client, channel, "ru")
    proposals = [
        ("интерес к поездке", "Добрый день! Что вам интересно посмотреть?"),
        ("предпочтения", "Что предпочтёте — погулять по старинному городу или выбраться на природу?"),
    ]
    seen = []

    def respond(role, data):
        if isinstance(data, list):
            assert proposals[0][1] in str(data) and data[-1] == proposals[1][1]
            return {"supported": True}
        topic, question = proposals[len(seen)]
        seen.append(data)
        return {"intent": "clarify", "clarification": {"missing": [topic], "question": question}}

    install(monkeypatch, respond)
    send(1, "Добрый день")
    send(2, "Я бы что-то хотел, но не знаю что")
    _, replies = state(ident)
    assert all(proposal[1] in reply for proposal, reply in zip(proposals, replies, strict=True))
    assert "интерес к поездке" in str(seen[-1])
    assert all("номер для звонка" not in reply for reply in replies)


@pytest.mark.parametrize("question", [
    "Добрый день! Укажите вашу почту?", "Куда отправить, назовите электронную почту?",
    "Назовите e-mail?", "Бронь подтверждена! Когда вы приедете?",
])
def test_greeting_does_not_allow_claims_or_private_fields(question):
    from services.api.viapol import clarifications

    assert not clarifications.acceptable({"lang": "ru", "profile": {}},
                                         clarifications.Proposal(missing=["интерес"], question=question))


@pytest.mark.parametrize("channel", ["telegram", "pwa", "widget"])
@pytest.mark.parametrize("lang", ["ru", "en"])
def test_multiple_needs_and_contact_only_after_a_substantive_reply(client, tools, monkeypatch, channel, lang):
    ident, send = channel_session(client, channel, lang)
    needs = ["без ступенек", "с перерывами"] if lang == "ru" else ["step-free", "rest breaks"]
    question = "Какой день удобен?" if lang == "ru" else "What day works for you?"
    contact = "номер для звонка" if lang == "ru" else "phone number"
    responses = iter([
        {"intent": "clarify", "special_conditions": needs, "people": 2,
         "clarification": {"missing": ["dates"], "question": question}},
        {"intent": "plan", "date_options": [{"start": DAY, "end": DAY}]},
    ])
    def decide(role, payload):
        if "registry" in payload:
            assert len(payload["registry"]) == 2
            return {"supported": True, "duplicates": []}
        return next(responses, None)
    install(monkeypatch, decide)
    monkeypatch.setattr(domain_mcp, "catalog_for_period", lambda query: observation())
    send(1, ", ".join(needs))
    profile, answers = state(ident)
    assert all(item in profile["special_conditions"] for item in needs)
    assert question in answers[-1] and contact not in answers[-1] and not profile.get("contact_offered")
    send(2, DAY)
    profile, answers = state(ident)
    assert profile["options"] and profile["contact_offered"]
    assert sum(contact in answer for answer in answers) == 1
    assert contact in answers[1] and ("уточнить" if lang == "ru" else "check") in answers[1].lower()


@pytest.mark.parametrize("bad", [[], [42], ["<паспорт>"], ["a" * 120, "b" * 120], [" "], ["a"] * 6])
def test_reject_invalid_lists_of_special_conditions(bad):
    from services.api.viapol import telegram_intent

    with pytest.raises(ValueError):
        telegram_intent.Interpretation.model_validate({"intent": "plan", "special_conditions": bad}, strict=True)
