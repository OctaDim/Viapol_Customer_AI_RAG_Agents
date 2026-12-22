"""Replay the audited tourist messages through the deployed RU and EN recognizers."""
import json
import re
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from services.api.viapol import dialogue, privacy
from tests.test_model_privacy import audit_results, provider, turn

DIALOGUES = json.loads(Path(__file__).with_name("selection_dialogues.json").read_text())
PRIVATE = {
    "ru": "Меня зовут Ирина Соколова, домашний адрес: ул. Речная 42, ",
    "en": "My name is Alice Smith, home address: 42 River Lane, ",
}
CONTACT = "alice@example.org, +375291234567, passport AB1234567, token: synthetic-private"
PRIVATE_WORDS = ("ирина", "соколов", "речная", "alice", "smith", "river", "42", "example.org",
                 "291234567", "1234567", "synthetic-private")


@pytest.fixture
def recognizers(monkeypatch):
    # The language packages ship with the API, not the root development environment.
    for packages in Path("services/api/.venv/lib").glob("python*/site-packages"):
        monkeypatch.syspath_prepend(str(packages.absolute()))
    return turn()["cfg"]["privacy"]


def test_actual_bilingual_recognizers_preserve_travel_context(recognizers):
    assert len(DIALOGUES) == 8
    assert sum(len(d["turns"]) for d in DIALOGUES) == 38
    failures = []
    for d in DIALOGUES:
        lang = d["language"]
        for index, text in enumerate(d["turns"]):
            for prefix in ("", PRIVATE[lang] + CONTACT + "; "):
                safe = privacy.prepare_fragment(prefix + text, lang, 9, recognizers, dialogue.ROUTES)
                # The API binds links to cards locally. Only compare the travel text.
                expected = re.split(" https://", text)[0]
                if expected not in safe:
                    failures.append((d["number"], index, bool(prefix), "meaning"))
                if any(word in safe.lower() for word in PRIVATE_WORDS) or "https://" in safe:
                    failures.append((d["number"], index, bool(prefix), "privacy"))
    assert not failures, failures


def test_sensitive_public_homonyms_stay_private(recognizers):
    for lang, text in [("en", "My name is Minsk, address: Trinity Suburb, 42"),
                       ("ru", "Меня зовут Мир, домашний адрес: Минск, ул. Речная 42")]:
        safe = privacy.prepare_fragment(text, lang, 9, recognizers, dialogue.ROUTES)
        assert not any(word in safe for word in ("Мир", "Минск", "Minsk", "Trinity", "Речная"))


@pytest.mark.parametrize(("lang", "name", "text"), [
    ("ru", "Иван Иванов", "С нами поедет Иван Иванов."),
    ("en", "Alice Smith", "Tour for Alice Smith and me."),
], ids=["ru", "en"])
def test_companion_matching_a_whole_catalog_title_stays_private(monkeypatch, recognizers, lang, name, text):
    assert any(text[a:b] == name and kind == "PERSON"
               for a, b, kind in privacy.entity_spans(text, lang, recognizers))
    t = turn(lang)
    t.update(profile={}, model_messages=[(text, datetime.now(UTC))],
             program_card={"title": name, "url": "https://viapol.by/1.htm"})
    with provider(monkeypatch, primary_ok=False, answer='{"intent":"plan"}') as calls:
        assert dialogue.interpret_telegram(t)["intent"] == "plan"
    assert [body["model"] for _, _, body in calls] == ["privacy", "privacy", "dialogue", "reserve"]
    for _, _, body in calls:
        payload = body["messages"][-1]["content"]
        assert all(part.casefold() not in payload.casefold() for part in name.split())
    assert "<ID: 1042>" in privacy.prepare_fragment(text, lang, t["case_id"], recognizers, dialogue.ROUTES,
                                                   titles=[name])


def test_real_screening_at_http_boundary(monkeypatch, recognizers, caplog):
    t = turn()
    now = datetime(2026, 12, 21, tzinfo=UTC)
    t.update(case_id=9, profile={}, message_id=2, model_messages=[(DIALOGUES[0]["turns"][0], now)],
             conversation=[SimpleNamespace(author="tourist", id=1, body=PRIVATE["ru"] + CONTACT)])
    with provider(monkeypatch, primary_ok=False, answer='{"intent":"plan"}') as calls:
        assert dialogue.interpret_telegram(t)["intent"] == "plan"
    assert [b["model"] for _, _, b in calls[-2:]] == ["dialogue", "reserve"]
    payloads = [b["messages"][-1]["content"] for _, _, b in calls]
    assert payloads[-1] == payloads[-2]
    assert "Хотим в Дудутки" in payloads[-1]
    assert not any(word in p.lower() for p in payloads for word in PRIVATE_WORDS)
    assert "Дудутки" not in caplog.text


@pytest.mark.parametrize(("fields", "code"), [
    ('"adults":2,"children":1,"people":1', "business_rejected"),
    ('"tasks":[{"id":"a","tool":"unknown","arguments":{}}]', "tool_rejected"),
    ('"unknown":0', "extra_field"),
])
def test_rejection_reason_at_model_boundary(monkeypatch, caplog, fields, code):
    monkeypatch.setattr(privacy, "entity_spans", lambda *_: [])
    t = turn()
    t.update(profile={}, model_messages=[(t["text"], datetime.now(UTC))])
    with provider(monkeypatch, answer='{"intent":"plan",' + fields + '}'):
        assert dialogue.interpret_telegram(t)["intent"] == "model_unavailable"
    assert audit_results(caplog) == [
        "received", "approved", "received", code, "repair", "received", code, "repeat_limit",
    ]


@pytest.mark.parametrize(("lang", "personal", "need", "public", "hidden"), [
    ("ru", "Имя: Марк Ветров, дата рождения 03.05.1987, диагноз: астма",
     "трудно долго ходить, не нужны лестницы", "музей Марка Шагала",
     ("Ветров", "1987", "астма")),
    ("en", "My name is Marc Bell, born on 1987-05-03, diagnosed with asthma",
     "no stairs, short walks only", "Marc Chagall Museum",
     ("Bell", "1987", "asthma")),
    ("ru", "Моё имя Mark Vetrov, код доступа: 468921, диагноз: артрит",
     "без длительных переходов", "Marc Chagall Museum",
     ("Vetrov", "468921", "артрит")),
], ids=["ru", "en", "mixed"])
def test_public_object_homonym_and_health_at_http_boundary(
        monkeypatch, recognizers, lang, personal, need, public, hidden):
    t = turn(lang)
    trip = "Выезд в 08:30, ребёнку 7 лет" if lang == "ru" else "Depart at 08:30, child aged 7"
    text = f"{personal}; {need}; {trip}; {public}."
    t.update(profile={}, model_messages=[(text, datetime.now(UTC))],
             program_card={"title": public, "url": "https://viapol.by/1.htm"})
    with provider(monkeypatch, primary_ok=False, answer='{"intent":"plan"}') as calls:
        assert dialogue.interpret_telegram(t)["intent"] == "plan"
    assert [body["model"] for _, _, body in calls] == ["privacy", "privacy", "dialogue", "reserve"]
    for _, _, body in calls:
        fragment = body["messages"][-1]["content"]
        assert not any(word.casefold() in fragment.casefold() for word in hidden)
        assert public in fragment
        assert fragment.count("Marc" if public.startswith("Marc") else "Марк") == fragment.count(public)
        if body["model"] != "privacy" or "referenced_program" not in fragment:
            assert need in fragment and trip in fragment


def test_diagnosis_alone_never_adds_a_requirement(recognizers):
    for lang, text, diagnosis in [("en", "Diagnosis: migraine", "migraine"), ("ru", "Диагноз: мигрень", "мигрень")]:
        safe = privacy.prepare_fragment(text, lang, 5, recognizers, dialogue.ROUTES)
        assert diagnosis not in safe.lower()
        assert not any(word in safe.lower() for word in ("walk", "stairs", "лестниц", "ходить"))


@pytest.mark.parametrize("title", ["Linden", "Alice Smith"])
def test_ambiguous_object_is_bound_only_to_checked_card(monkeypatch, title):
    t = turn("en")
    t.update(profile={}, model_messages=[(f"Tour of {title}", datetime.now(UTC))],
             program_card={"title": title, "url": "https://viapol.by/1.htm"})

    def detect(text, *_):
        return [(m.start(), m.end(), "PERSON") for m in re.finditer(title, text)]

    def respond(body):
        fragments = json.loads(body["messages"][-1]["content"])["fragments"]
        reference = fragments[0].split()[-1]
        return json.dumps({"intent": "program", "program_name": reference})

    monkeypatch.setattr(privacy, "entity_spans", detect)
    with provider(monkeypatch, answer=respond) as calls:
        result = dialogue.interpret_telegram(t)
    assert all(title not in body["messages"][-1]["content"] for _, _, body in calls)
    assert result.get("program_name") == title


def test_partial_person_match_does_not_release_the_rest_of_a_name(monkeypatch, recognizers):
    title = "Иван Иванов"
    text = f"{title} едет со мной."
    monkeypatch.setattr(privacy, "entity_spans", lambda *_: [(0, 4, "PERSON")])
    assert privacy.prepare_fragment(text, "ru", 9, recognizers, dialogue.ROUTES, titles=[title]) == (
        "<ID: 9> едет со мной."
    )


def test_declined_object_preserves_meeting_and_masks_private_names(recognizers):
    title = "Музей Марка Шагала"
    text = ("Со мной едет Марк Ветров; сбор в музее Марка Шагала в 09:15; "
            "для попутчика с диагнозом астма, обязательно без ступенек")
    safe = privacy.prepare_fragment(text, "ru", 9, recognizers, dialogue.ROUTES, titles=[title])
    assert "музее Марка Шагала в 09:15" in safe
    assert "обязательно без ступенек" in safe
    assert not any(value in safe for value in ("Марк ", "Ветров", "астма"))


def test_financial_identifiers_and_private_login_in_history(recognizers):
    text = ("Телеграм @sample_user; IBAN: BY45TEST1234ABCD000011112222; "
            "CVV: 432; встреча в 07:40, не позже, бюджет 220 BYN")
    safe = privacy.prepare_fragment(text, "ru", 5, recognizers, dialogue.ROUTES)
    assert not any(value in safe for value in ("sample_user", "TEST", "ABCD", "432"))
    assert "07:40, не позже, бюджет 220 BYN" in safe


@pytest.mark.parametrize("lang,text,need", [
    ("ru", "Диагноз: артрит, исключите лестницы", "лестницы"),
    ("en", "Diagnosed with arthritis, please avoid stairs", "stairs"),
])
@pytest.mark.parametrize("reserve,block", [(False, False), (True, False), (False, True)])
def test_real_recognizers_and_review_of_practical_condition(monkeypatch, recognizers, lang, text, need, reserve, block):
    from services.api.viapol import turn_limits

    t = turn(lang)
    t.update(profile={}, text=text, model_messages=[(text, datetime.now(UTC))], message_id=1)
    def model(body):
        if "registry" in json.loads(body["messages"][-1]["content"]):
            return json.dumps({"supported": True, "duplicates": []})
        return json.dumps({"intent": "plan", "condition_edits": [
            {"op": "add", "description": need, "public_description": need, "kind": "forbidden"}]})
    def guard(body):
        return "BLOCK" if block and body["messages"][-1]["content"] == need else "SAFE"
    with provider(monkeypatch, verdict=guard, primary_ok=not reserve, answer=model) as calls, turn_limits.scope(t["cfg"]):
        result = dialogue.interpret_telegram(t)
    for _, _, body in calls:
        payload = body["messages"][-1]["content"].lower()
        assert "артрит" not in payload and "arthritis" not in payload
    if block:
        assert calls[-1][2]["model"] == "privacy" and result["intent"] == "model_unavailable"
        assert not result["profile"].get("conditions")
    else:
        assert result["profile"]["conditions"][0]["public_description"] == need
        assert calls[-1][2]["model"] == ("reserve" if reserve else "dialogue")


@pytest.mark.parametrize("place", ["Дудутки", "Ирина Соколова"])
def test_wish_review_preserves_public_travel_fields_only(monkeypatch, recognizers, place):
    from services.api.viapol import assessment, wish_review
    from tests.test_wish_registry import apply

    t = turn()
    t["cfg"]["timeouts"]["llm_privacy_controller_seconds"] = 60
    t.update(message_id=7, model_messages=[("Хотим на прогулку из Минска", None)])
    result = apply({}, 7, {"op": "add", "kind": "preferred", "description": "прогулка"},
                   departure_city="Минск", route=place)
    public = place == "Дудутки"
    reviews = []

    def review(state, instruction, content, validate):
        assert public
        reviews.append(json.loads(content)["locations"])
        return validate('{"supported":true,"duplicates":[]}')

    monkeypatch.setattr(assessment, "propose", review)
    with provider(monkeypatch) as calls:
        outcome = wish_review.review(t, result, ["Хотим на прогулку из Минска"], dialogue.approved_fragments)
    assert outcome == ("ok" if public else "unsafe_wording")
    contents = [body["messages"][-1]["content"] for _, _, body in calls]
    assert all("Ирина" not in value and "Соколова" not in value for value in contents)
    if public:
        assert reviews == [{"route": place, "departure_city": "Минск"}]
        assert place in contents and "Минск" in contents


def test_english_review_uses_the_screened_city_before_route_translation(monkeypatch, recognizers):
    from services.api.viapol import assessment, wish_review
    from tests.test_wish_registry import apply

    t = turn("en")
    t["cfg"]["timeouts"]["llm_privacy_controller_seconds"] = 60
    text = "A city tour of Minsk with an indoor visit."
    t.update(message_id=8, model_messages=[(text, None)], profile={})
    proposal = apply({}, 8, {"op": "add", "kind": "preferred", "description": "indoor visit"},
                     route="Минск", departure_city="Minsk")

    def validate_review(state, instruction, content, validate):
        assert json.loads(content)["locations"] == {"route": "Minsk", "departure_city": "Minsk"}
        return validate('{"supported":true,"duplicates":[]}')

    monkeypatch.setattr(assessment, "propose", validate_review)
    with provider(monkeypatch) as calls:
        prepared = dialogue.approved_fragments(t, [text])
        assert prepared == [text]
        outcome = wish_review.review(t, proposal, prepared, dialogue.approved_fragments)
    assert outcome == "ok" and proposal["profile"]["route"] == "Минск"
    approved = [body["messages"][-1]["content"] for _, _, body in calls]
    assert "Minsk" in approved and "Минск" not in approved


@pytest.mark.parametrize("phrase", ["Троицкому предместью", "ТРОИЦКОМУ ПРЕДМЕСТЬЮ"])
def test_official_landmark_survives_inflection_in_program_but_not_home_address(recognizers, phrase):
    itinerary = f"Во время пешеходной прогулки по живописному {phrase} вы увидите старый город."
    address = f"Мой домашний адрес: {phrase}"
    # Official program excerpts and tourist data are separate fragments.
    safe = privacy.prepare_fragment(itinerary, "en", 9, recognizers, dialogue.ROUTES)
    assert safe == itinerary
    assert phrase not in privacy.prepare_fragment(address, "en", 9, recognizers, dialogue.ROUTES)
    private = privacy.prepare_fragment(itinerary + "; " + address, "en", 9, recognizers, dialogue.ROUTES)
    assert phrase not in private.split(";")[-1]


def test_location_reference_bound_to_current_program_question(monkeypatch, recognizers):
    from services.api.viapol import programs

    text = "Is admission included at the museum in Zaslavl or do we pay separately?"
    t = turn("en")
    t["cfg"]["timeouts"].update(llm_primary_seconds=60, llm_privacy_controller_seconds=60)
    t.update(message_id=8, text=text, model_messages=[(text, datetime.now(UTC))], profile={})

    def answer(body):
        content = json.loads(body["messages"][-1]["content"])
        token = re.search(r"place_[a-f0-9]{12}", content["fragments"][0])
        assert token
        return json.dumps({"intent": "program", "program_destination": token[0],
                           "topics": ["admission", token[0]]})

    with provider(monkeypatch, answer=answer) as calls:
        result = dialogue.interpret_telegram(t)
    assert result["intent"] == "program"
    assert programs.matches_route({"route": "Заславль"}, result["program_destination"])
    assert not programs.matches_route({"route": "Минск"}, result["program_name"])
    assert "Zaslavl" not in str(result["profile"]) and "place_" not in str(result["profile"])
    assert all("Zaslavl" not in body["messages"][-1]["content"] for _, _, body in calls)


@pytest.mark.parametrize("city", ["Мире", "Несвиже"])
def test_verified_city_forms_in_context_but_never_in_private_clause(recognizers, city):
    text = f"Сравните программы в {city}."
    assert privacy.prepare_fragment(text, "ru", 7, recognizers, dialogue.ROUTES) == text
    address = f"Мой домашний адрес в {city}."
    assert city not in privacy.prepare_fragment(address, "ru", 7, recognizers, dialogue.ROUTES)


def test_landmark_in_short_inclusion_and_ambiguous_person_are_distinct(recognizers):
    service = "Экскурсия по Троицкому предместью"
    assert privacy.prepare_fragment(service, "en", 9, recognizers, dialogue.ROUTES) == service
    person = "Меня зовут Троицкий, хочу на экскурсию."
    assert "Троицкий" not in privacy.prepare_fragment(person, "ru", 9, recognizers, dialogue.ROUTES)


def test_numbered_program_is_screened_in_the_same_form_as_the_model_sees(monkeypatch, recognizers):
    from services.api.viapol import assessment

    url = "https://viapol.by/travel.htm"
    details = {url: {"source": url, "checked_at": "2026-12-23T00:00:00Z",
                     "description": ["Катание на пролетках", "Обед в национальном стиле",
                                     "Продолжительность экскурсии: 120 км, 6 часов"]}}
    t = turn()
    t["cfg"]["timeouts"]["llm_privacy_controller_seconds"] = 60
    t.update(profile={}, text="Есть ли обед?")
    checked = []

    def verify(turn, candidates, payload, cards, details):
        checked.append(payload["candidates"][0]["evidence"])
        return candidates[0]["evidence"]

    monkeypatch.setattr(assessment, "checked_answer", verify)
    with provider(monkeypatch) as calls:
        evidence = assessment.explain(t, [{"url": url}], details, t["text"])
    assert "Обед в национальном стиле" in evidence.splitlines()
    assert "[2] Обед в национальном стиле" in checked[0]
    assert checked[0] in [body["messages"][-1]["content"] for _, _, body in calls]
