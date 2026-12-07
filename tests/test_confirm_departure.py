from datetime import date, datetime, timedelta, timezone

import pytest

from services.api.viapol import dialogue

START = (date.today() + timedelta(days=10)).isoformat()
NEXT = (date.today() + timedelta(days=11)).isoformat()


def row(day, seats="5", cached=False):
    return {"date": day, "title": "Замки", "route": "Несвиж", "price": "180 BYN",
            "key":"45", "url": "https://viapol.by/program.htm", "seats":seats,
            "cached":cached, "checked":"2030-01-01T08:00:00+03:00"}


def graph_turn(monkeypatch, catalog, profile, text):
    monkeypatch.setattr(dialogue.catalog, "refresh", lambda db, cfg: catalog)
    return dialogue.build_graph(None).invoke({"text":text,"lang":"ru","cfg":{"itinerary":{
        "recommended_options":3, "allow_same_day":False}},
                                              "profile":profile,"case_id":1042})


@pytest.fixture
def minsk_december_7(monkeypatch):
    class FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 12, 6, 21, 26, tzinfo=timezone.utc).astimezone(tz)

    monkeypatch.setattr(dialogue, "datetime", FrozenDatetime)


@pytest.mark.parametrize("text", ["завтра", "8 декабря", "8 декабря 2026 года"])
def test_date_reply_starts_search_for_existing_group(monkeypatch, minsk_december_7, text):
    monkeypatch.setattr(dialogue, "consult_model", lambda turn, missing: "Уточните дату поездки.")
    first = graph_turn(monkeypatch, [], {}, "Хочу на экскурсию 2 человека")
    assert first["reply"] == "Уточните дату поездки."

    day = "2026-12-08"
    result = graph_turn(monkeypatch, [row(day), row("2026-12-09")], first["profile"], text)
    assert result["profile"]["people"] == 2
    assert result["profile"]["start"] == result["profile"]["end"] == day
    assert [card["date"] for card in result["cards"]] == [day]


def test_complete_request_with_tomorrow_starts_search(monkeypatch, minsk_december_7):
    monkeypatch.setattr(dialogue, "consult_model", lambda turn, missing: "Уточните дату поездки.")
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
    profile={"route":"Несвиж","people":4,"start":START,"end":NEXT,"options":[row(START)]}
    result=graph_turn(monkeypatch,[row(START,seats="2",cached=True),row(NEXT,cached=True)],profile,"pick:45")
    assert not result.get("handoff")
    assert result["cards"][0]["date"]==NEXT
    assert "2030-01-01" in result["reply"]
    assert result["profile"]["unconfirmed_departure"]["seats"]=="2"


def test_open_ended_availability_must_be_confirmed(monkeypatch):
    profile={"route":"Несвиж","people":4,"start":START,"options":[row(START)]}
    result=graph_turn(monkeypatch,[row(START,seats="много")],profile,"pick:45")
    assert result["handoff"] and result["profile"]["chosen"]["seats"]=="много"
    assert "точное" in result["reply"].lower()


def test_cached_program_repeated_on_two_dates_remains_two_departures(monkeypatch):
    import httpx
    from types import SimpleNamespace
    from datetime import datetime, timezone
    from services.api.viapol import catalog
    class CachedDatabase:
        def execute(self, query, *args):
            if "nextval(" in query:
                return SimpleNamespace(fetchone=lambda: {"id": 1})
            return SimpleNamespace(fetchone=lambda: {
                "rows":[row(START),row(NEXT)],
                "checked":datetime.now(timezone.utc)})
    def timeout(*args, **kwargs):
        raise httpx.ReadTimeout("test")
    monkeypatch.setattr(httpx,"get",timeout)
    result=catalog.refresh(CachedDatabase(), {"source":{"tours":"https://viapol.by/test"},
                                               "timeouts":{"viapol_website_seconds":1}})
    assert [r["date"] for r in result]==[START,NEXT]


def test_legacy_card_can_only_resolve_to_unique_departure(monkeypatch):
    p={"route":"Несвиж","people":4,"start":START,"options":[row(START)]}
    one={**row(START),"start_time":"09:00"}
    assert graph_turn(monkeypatch,[one],p,"pick:45").get("handoff")
    other={**row(START),"start_time":"12:00"}
    assert not graph_turn(monkeypatch,[one,other],p,"pick:45").get("handoff")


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


def test_itinerary_waits_until_the_day_after_multiday_return():
    from services.api.viapol.itinerary import compatible

    first = {"date": "2032-04-01", "duration_days": 2}
    same_return_day = {"date": "2032-04-02"}
    following_day = {"date": "2032-04-03"}
    assert not compatible(first, same_return_day, {"allow_same_day": False})
    assert compatible(first, following_day, {"allow_same_day": False})


@pytest.mark.parametrize("keep_requested", [True, False])
def test_shared_selection_preserves_both_choices_until_date_conflict_resolved(monkeypatch, keep_requested):
    later = (date.fromisoformat(NEXT) + timedelta(days=1)).isoformat()
    original = row(START) | {"title": "Несвиж"}
    conflicting = row(NEXT) | {"title": "Мир", "route": "Мир", "key": "47"}
    moved = row(NEXT) | {"title": "Несвиж"}
    alternative = row(later) | {"title": "Несвиж"}
    choices = [original, conflicting]
    profile = {"people": 2, "combine": True, "chosen": conflicting, "selected_departures": choices}
    catalog = [original, conflicting, moved, alternative]

    pending = graph_turn(monkeypatch, catalog, profile, f"Перенести Несвиж на {NEXT}")

    assert pending["profile"]["selected_departures"] == choices
    assert not pending.get("handoff")
    assert "Какую поездку оставить" in pending["reply"]
    action = pending["actions"][0 if keep_requested else 1]["action"]
    resolved = graph_turn(monkeypatch, catalog, pending["profile"], action)
    if keep_requested:
        assert resolved["handoff"]
        assert [(card["title"], card["date"]) for card in resolved["profile"]["selected_departures"]] == [
            ("Несвиж", NEXT)]
    else:
        assert resolved["profile"]["selected_departures"] == choices
        assert [card["date"] for card in resolved["cards"]] == [later]
        assert not resolved.get("handoff")


def test_conflict_confirmation_from_an_old_card_has_no_effect_on_a_new_conflict(monkeypatch):
    original = row(START) | {"title": "Несвиж"}
    requested = original | {"date": NEXT}
    mir = row(NEXT) | {"title": "Мир", "route": "Мир", "key": "47"}
    sula = row(NEXT) | {"title": "Сула", "route": "Сула", "key": "48"}
    profile = {"people": 2, "combine": True}
    catalog = [original, requested, mir, sula]
    old = graph_turn(monkeypatch, catalog, profile | {"chosen": mir, "selected_departures": [original, mir]},
                     f"Перенести Несвиж на {NEXT}")
    current = graph_turn(monkeypatch, catalog, profile | {"chosen": sula, "selected_departures": [original, sula]},
                         f"Перенести Несвиж на {NEXT}")
    stale = graph_turn(monkeypatch, catalog, current["profile"], old["actions"][0]["action"])
    assert stale["profile"]["selected_departures"] == [original, sula]
    assert stale["actions"] == current["actions"]
    assert not stale.get("handoff")


def test_moving_a_booking_asks_for_a_date_and_offers_nearest_available(monkeypatch):
    original = row('2031-01-01')
    profile = {'people':4,'route':'Несвиж','start':original['date'],'chosen':original,'manual':True}
    request = graph_turn(monkeypatch, [], profile, 'Нужно перенести бронирование')
    assert not request.get('handoff') and 'даты' in request['reply']
    offered = graph_turn(monkeypatch, [row(START,'2'),row(NEXT)], request['profile'], START)
    assert [card['date'] for card in offered['cards']] == [NEXT]
    assert offered['profile']['chosen'] == original
    picked = graph_turn(monkeypatch, [row(START,'2'),row(NEXT)], offered['profile'], 'pick:' + offered['cards'][0]['key'])
    assert picked['handoff'] and 'Исходная бронь сохраняется' in picked['reply']
