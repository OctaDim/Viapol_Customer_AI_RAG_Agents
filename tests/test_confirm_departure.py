from datetime import UTC, date, datetime, timedelta

import pytest

from services.api.viapol import dialogue

START = (date.today() + timedelta(days=10)).isoformat()
NEXT = (date.today() + timedelta(days=11)).isoformat()


def row(day, seats="5", cached=False):
    return {"date": day, "title": "Замки", "route": "Несвиж", "price": "180 BYN",
            "key":"45", "url": "https://viapol.by/program.htm", "seats":seats,
            "cached":cached, "checked":"2030-01-01T08:00:00+03:00"}


def graph_turn(monkeypatch, catalog, profile, text, *, booking_confirmed=False):
    monkeypatch.setattr(dialogue.catalog, "refresh", lambda db, cfg: catalog)
    return dialogue.build_graph(None).invoke({"text":text,"lang":"ru","cfg":{"itinerary":{
        "recommended_options":3, "allow_same_day":False}},
                                              "profile":profile,"case_id":1042,"booking_confirmed":booking_confirmed})


@pytest.fixture
def minsk_december_7(monkeypatch):
    class FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 12, 6, 21, 26, tzinfo=UTC).astimezone(tz)

    monkeypatch.setattr(dialogue, "datetime", FrozenDatetime)


@pytest.mark.parametrize("text", ["завтра", "8 декабря", "8 декабря 2026 года"])
def test_date_reply_starts_search_for_existing_group(monkeypatch, minsk_december_7, text):
    monkeypatch.setattr(dialogue, "consult_model", lambda turn, missing: ("Уточните дату поездки.", "primary"))
    first = graph_turn(monkeypatch, [], {}, "Хочу на экскурсию 2 человека")
    assert first["reply"] == "Уточните дату поездки."

    day = "2026-12-08"
    result = graph_turn(monkeypatch, [row(day), row("2026-12-09")], first["profile"], text)
    assert result["profile"]["people"] == 2
    assert result["profile"]["start"] == result["profile"]["end"] == day
    assert [card["date"] for card in result["cards"]] == [day]


def test_complete_request_with_tomorrow_starts_search(monkeypatch, minsk_december_7):
    monkeypatch.setattr(dialogue, "consult_model", lambda turn, missing: ("Уточните дату поездки.", "primary"))
    day = "2026-12-08"
    result = graph_turn(monkeypatch, [row(day)], {}, "Хочу на завтра на экскурсию 2 человека")
    assert result["profile"]["people"] == 2
    assert [card["date"] for card in result.get("cards", [])] == [day]


def test_two_possible_group_sizes_prefer_departure_for_both(monkeypatch):
    from services.api.viapol.routing import card_text
    from services.api.viapol.web import cards

    group = {"route": "Несвиж", "people": 2, "start": START, "end": NEXT}
    small = row(START, seats="3")
    both = row(NEXT, seats="5")
    result = graph_turn(monkeypatch, [small, both], group, "Двое едут точно, ещё двое решат завтра")

    assert (result["profile"]["start"], result["profile"]["end"]) == (START, NEXT)
    assert result["profile"]["party_sizes"] == [2, 4]
    assert [card["date"] for card in result["cards"]] == [NEXT, START]
    small_card = result["cards"][1]
    assert "Для 2" in card_text(small_card, "ru")
    assert "Для 4" in card_text(small_card, "ru")
    assert "недостаточно" in card_text(small_card, "ru")
    shown = cards(result["profile"], False)
    assert shown[1]["party_availability"] == [
        {"people": 2, "status": "available"},
        {"people": 4, "status": "unavailable"},
    ]

    only_small = graph_turn(monkeypatch, [small], result["profile"], "Покажите, что осталось")
    assert only_small["cards"][0]["party_availability"][-1]["status"] == "unavailable"
    updated = graph_turn(monkeypatch, [small, both], result["profile"], "Теперь нас 4 человека")
    assert [card["date"] for card in updated["cards"]] == [NEXT]
    assert "party_sizes" not in updated["profile"]


def test_two_group_sizes_keep_distinct_fare_estimates_and_decision_date(monkeypatch, minsk_december_7):
    from services.api.viapol.routing import summary

    profile = {"route": "Несвиж", "start": "2026-12-09"}
    departure = row("2026-12-09") | {"price_basis": "person"}
    turn = graph_turn(monkeypatch, [departure], profile,
                      "Двое едут точно, ещё двое решат завтра, бюджет 500 BYN за всех")
    card, = turn["cards"]
    first, second = card["party_availability"]
    assert (first["cost_estimate"]["amount"], first["cost_estimate"]["status"]) == ("360", "within_budget")
    assert (second["cost_estimate"]["amount"], second["cost_estimate"]["status"]) == ("720", "above_budget")
    assert turn["profile"]["party_decision_date"] == "2026-12-08"
    handoff = summary({"id": 1, "lang": "ru"}, turn["profile"] | {"chosen": card}, "Уточнить места")
    assert "2 подтвердили, ещё 2 могут присоединиться" in handoff
    assert "2026-12-08" in handoff


@pytest.mark.parametrize(("text", "expected"), [
    ("сегодня", ("2026-12-07", "2026-12-07")),
    ("2 января", ("2027-01-02", "2027-01-02")),
    ("31 февраля 2027 года", (None, None)),
    ("завтрак", (None, None)),
    ("2027-01-02 — 2027-01-03", ("2027-01-02", "2027-01-03")),
    ("ближайшие даты", ("2026-12-07", None)),
])
def test_trip_date_formats_and_boundaries(minsk_december_7, text, expected):
    profile = dialogue.understand({"text": text, "profile": {}})["profile"]
    assert (profile.get("start"), profile.get("end")) == expected


def test_disappeared_departure_cannot_book_same_program_different_date(monkeypatch):
    profile = {"route":"Несвиж", "people":4, "start":START, "end":NEXT}
    selected=graph_turn(monkeypatch,[row(START),row(NEXT)],profile,"Несвиж")
    first=selected["cards"][0]
    result=graph_turn(monkeypatch,[row(NEXT)],selected["profile"],"pick:"+first["key"])
    assert not result.get("handoff")
    assert [c["date"] for c in result["cards"]]==[NEXT]
    assert result["profile"]["unconfirmed_departure"]["date"]==START


def test_cached_insufficient_seats_remain_a_staff_question(monkeypatch):
    from services.api.viapol.routing import summary

    profile={"route":"Несвиж","people":4,"start":START,"end":NEXT,"options":[row(START)]}
    saved = row(START, seats="2", cached=True)
    result=graph_turn(monkeypatch,[saved,row(NEXT,cached=True)],profile,"pick:45")
    assert not result.get("handoff")
    assert result["cards"][0]["date"]==NEXT
    assert saved["checked"] in result["reply"]
    assert result["profile"]["unconfirmed_departure"] == saved
    staff_note = summary({"id": 1042, "lang": "ru"}, result["profile"], "Уточнить места")
    assert f"Желаемый выезд для проверки: {saved['title']} · {START} · {saved['checked']}" in staff_note


def test_open_ended_availability_must_be_confirmed(monkeypatch):
    profile={"route":"Несвиж","people":4,"start":START,"options":[row(START)]}
    result=graph_turn(monkeypatch,[row(START,seats="много")],profile,"pick:45")
    assert result["handoff"] and result["profile"]["chosen"]["seats"]=="много"
    assert "точное" in result["reply"].lower()


def test_cached_program_repeated_on_two_dates_remains_two_departures(monkeypatch):
    from datetime import datetime
    from types import SimpleNamespace

    import httpx

    from services.api.viapol import catalog
    class CachedDatabase:
        def execute(self, query, *args):
            if "nextval(" in query:
                return SimpleNamespace(fetchone=lambda: {"id": 1})
            return SimpleNamespace(fetchone=lambda: {
                "rows":[row(START),row(NEXT)],
                "checked":datetime.now(UTC)})
    def timeout(*args, **kwargs):
        raise httpx.ReadTimeout("test")
    monkeypatch.setattr("viapol_mcp.site.fetch",timeout)
    result=catalog.refresh(CachedDatabase(), {"source":{"tours":"https://viapol.by/test"},
                                               "timeouts":{"viapol_website_seconds":1}})
    assert [r["date"] for r in result]==[START,NEXT]


def test_legacy_card_can_only_resolve_to_unique_departure(monkeypatch):
    p={"route":"Несвиж","people":4,"start":START,"options":[row(START)]}
    one={**row(START),"start_time":"09:00"}
    assert graph_turn(monkeypatch,[one],p,"pick:45").get("handoff")
    other={**row(START),"start_time":"12:00"}
    assert not graph_turn(monkeypatch,[one,other],p,"pick:45").get("handoff")
    assert not graph_turn(monkeypatch, [one, other | {"cached": True}], p, "pick:45").get("handoff")


def test_selected_departure_survives_schedule_row_renumbering(monkeypatch):
    morning = row(START) | {"start_time": "09:00"}
    afternoon = row(START) | {"key": "46", "start_time": "14:00"}
    profile = {"people": 4, "route": "Несвиж", "start": START, "options": [dialogue._option(morning)]}
    updated = [afternoon | {"key": "45"}, morning | {"key": "46"}]
    result = graph_turn(monkeypatch, updated, profile, "pick:" + profile["options"][0]["key"])
    assert result["handoff"]
    assert result["profile"]["chosen"]["start_time"] == "09:00"


@pytest.mark.parametrize("accept", [True, False])
def test_price_change_offers_agreement_or_a_return_to_search(monkeypatch, accept):
    saved = row(START) | {"price_basis": "person"}
    current = saved | {"price": "200 BYN"}
    card = dialogue._option(saved)
    profile = {"people": 2, "route": "Несвиж", "start": START, "end": START, "options": [card]}
    result = graph_turn(monkeypatch, [current], profile, "pick:" + card["key"])
    assert not result.get("handoff")
    assert "180 BYN" in result["reply"] and "200 BYN" in result["reply"]
    agree, back = result["actions"]
    action = (agree if accept else back)["action"]
    next_turn = graph_turn(monkeypatch, [current], result["profile"], action)
    assert bool(next_turn.get("handoff")) is accept
    if accept:
        assert next_turn["profile"]["chosen"]["price"] == "200 BYN"
    else:
        assert next_turn["cards"][0]["price"] == "200 BYN"
        assert "chosen" not in next_turn["profile"]


def test_seasonal_schedule_reads_second_price_cell():
    from services.api.viapol.catalog import parse_page

    schedule = '''
      <tr class=tourTrcrushnewyear>
      <td class=tourTdcrushnewyear2><a id="VApublish_ahref_t10" href="/tour.htm">Holiday tour</a>
      <td class=tourTdcrushnewyear4>Minsk hotel
      <td class=tourTdcrushnewyear5>Minsk and Nesvizh
      <td class=tourTdcrushnewyear5>400 BYN
      <td class=tourTdcrushnewyear7><div id="VApublish_pldc_2032-12-31">5</div>
      <tr>'''
    row, = parse_page(schedule, "https://viapol.by/crush_newyear.htm")
    assert (row["route"], row["date"], row["price"], row["seats"]) == (
        "Minsk and Nesvizh", "2032-12-31", "400 BYN", "5")


def test_group_fare_basis_from_timetable_overrides_the_table_default():
    from services.api.viapol.catalog import parse_page
    from tests.test_mcp_sources import departures

    schedule = departures("2032-01-03", 5).replace(">180", ">480 BYN за группу")
    published, = parse_page(schedule, "https://viapol.by/belarus.htm")
    assert (published["price"], published["price_basis"]) == ("480 BYN за группу", "group")


def test_program_reads_only_published_program_blocks():
    from services.api.viapol.programs import meal_included, parse_program

    page = b"""<td class='psubtitle'>Route</td>
    <td class='ptourtextbr'>Two castles</td>
    <td class='ptextcostinclude'>Cost includes: bus &#8226; lunch</td>
    <nav>Private details outside the program</nav>"""
    result = parse_program(page)
    assert result["description"] == ["Two castles"]
    assert meal_included(result)
    assert not meal_included({"included": ["lunch costs extra"]})


def test_link_without_a_departure_answers_from_the_published_program(monkeypatch):
    from services.api.viapol import questions

    monkeypatch.setattr(questions, "stored_cards", lambda *args: [])
    monkeypatch.setattr(questions.programs, "read", lambda *args: {
        "title": "Замки Радзивиллов", "description": ["Посещение замка"], "included": ["Экскурсия"],
    })
    url = "https://viapol.by/program.htm"
    turn = {"cfg": {"transport": {"message_characters": 3900}}, "lang": "ru", "text": url}
    confirmation = questions.follow_link(None, turn, {}, url)
    assert "Замки Радзивиллов" in confirmation["reply"] and confirmation["actions"]
    result = questions.question(None, turn | {"text": "Да", "profile": confirmation["profile"]})
    assert "Замки Радзивиллов" in result["reply"] and "Посещение замка" in result["reply"]
    assert "дату" in result["reply"]
    assert result["answer_basis"] == {"program": url}


def test_catalog_uses_duration_and_reads_published_details_for_comparison(monkeypatch):
    from services.api.viapol import questions

    short = row(START) | {"duration_days": 1}
    long = row(NEXT) | {"duration_days": 2, "key": "46", "url": "https://viapol.by/other.htm"}
    profile = {"people": 2, "route": "Несвиж", "start": START, "duration_days": 2}
    result = graph_turn(monkeypatch, [short, long], profile, "Покажите выезды")
    assert [card["date"] for card in result["cards"]] == [NEXT]
    profile = result["profile"] | {"options": [short, long]}
    monkeypatch.setattr(questions.programs, "read", lambda db, url, cfg: {
        "title": url, "description": ["Посещение музея"] if url == short["url"] else ["Экскурсия по замку"],
        "included": ["Обед включён"] if url == short["url"] else ["Гостиница в Минске"],
    })
    compared = graph_turn(monkeypatch, [short, long], profile, "Сравните")
    assert "Посещение музея" in compared["reply"] and "Экскурсия по замку" in compared["reply"]
    assert "Обед включён" in compared["reply"] and "Гостиница в Минске" in compared["reply"]


def test_interpreted_preferences_survive_a_date_correction():
    from services.api.viapol import telegram_intent

    first = telegram_intent.apply(
        '{"intent":"plan","duration_days":2,"interests":["замки"],"accommodation":"гостиница в Минске"}',
        {}, date.today(), dialogue.ROUTES,
    )
    correction = telegram_intent.apply(
        f'{{"intent":"plan","date_options":[{{"start":"{NEXT}","end":"{NEXT}"}}]}}',
        first["profile"], date.today(), dialogue.ROUTES,
    )
    assert correction["profile"]["conditions"] == first["profile"]["conditions"]
    assert {k: v for k, v in correction["profile"].items() if k != "conditions"} == {
        "duration_days": 2, "interests": ["замки"], "accommodation": "гостиница в Минске",
        "start": NEXT, "end": NEXT, "date_options": [{"start": NEXT, "end": NEXT}],
    }


def test_declared_priority_can_put_budget_ahead_of_program(monkeypatch):
    costly = row(START) | {"title": "Замки", "price_basis": "person", "price": "300 BYN"}
    affordable = row(NEXT) | {"title": "Поездка", "price_basis": "person", "price": "150 BYN"}
    profile = {"people": 2, "start": START, "interests": ["замки"], "priority": "budget",
               "budget": {"amount": "200", "currency": "BYN", "basis": "person"}}
    result = graph_turn(monkeypatch, [costly, affordable], profile, "Покажите варианты")
    assert [card["title"] for card in result["cards"]] == ["Поездка", "Замки"]
    assert result["cards"][1]["cost_estimate"]["status"] == "above_budget"


def test_obsolete_conflict_button_does_not_change_the_selected_departure(monkeypatch):
    original = row(START)
    result = graph_turn(monkeypatch, [], {"chosen": original}, "keep:old-selection")
    assert result["profile"]["chosen"] == original
    assert not result.get("handoff")
    assert "больше недоступно" in result["reply"]


@pytest.mark.parametrize("text", ["Нужно перенести бронирование", "Нужно отменить бронь"])
def test_existing_booking_change_is_passed_to_staff_without_replacement_search(monkeypatch, text):
    original = row('2031-01-01')
    profile = {'people':4,'route':'Несвиж','start':original['date'],'chosen':original,'manual':True}
    request = graph_turn(monkeypatch, [row(NEXT)], profile, text, booking_confirmed=True)
    assert request['handoff'] and 'сотруднику' in request['reply'] and 'cards' not in request
    assert request['profile']['chosen'] == original and request['profile']['start'] == original['date']
    picked = graph_turn(monkeypatch, [row(NEXT)], profile, f"pick:{original['key']}", booking_confirmed=True)
    assert not picked.get('handoff') and picked['profile']['chosen'] == original
