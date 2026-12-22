import pytest
from viapol_mcp.models import Program
from viapol_mcp.site import parse_program

from services.api.viapol import dialogue, questions, routing
from tests.test_confirm_departure import START, graph_turn, row


@pytest.mark.parametrize(("duration", "minutes"), [("6 ч", 360), ("8 ч 30 мин", 510), ("3 ч 30 мин", 210)])
def test_verified_calendar_duration_precedes_selection(monkeypatch, duration, minutes):
    details = parse_program(f"""<div class="psubtitle">Дудутки</div>
        <p class="ptourtextbr">Продолжительность экскурсии: {duration}.
        Отправление из Минска в 10:00. Возвращение в Минск в 18:30.</p>""")
    candidate = row(START) | {"title": "Дудутки", "route": "Дудутки", "start_time": "10:00"}
    monkeypatch.setattr(questions, "published_details", lambda *a, **kw: {candidate["url"]: details})
    for name in ("Dudutki", "Дудутки", "Дудутках"):
        profile = {"start": START, "people": 1, "duration_days": 1, "route": name,
                   "departure_city": "Minsk", "earliest_departure": "10:00"}
        result = graph_turn(monkeypatch, [candidate], profile, "Покажите выезды")
        assert len(result["cards"]) == 1
        chosen = result["cards"][0]
        assert chosen["duration_minutes"] == minutes and chosen["duration_days"] == 1
        assert chosen["end_time"] == "18:30"
        assert chosen["program_id"] == candidate["url"]


def test_minutes_alone_do_not_establish_calendar_duration():
    details = parse_program('<div class="psubtitle">Тур</div><p class="ptourtextbr">Длительность: 6 часов</p>')
    data = Program.model_validate(details).model_dump()
    assert data["duration_minutes"] == 360 and data["duration_days"] is None


def test_midnight_crossing_and_wrong_city_are_not_matches():
    profile = {"start": START, "people": 1, "departure_city": "Minsk", "duration_days": 1,
               "earliest_departure": "10:00"}
    candidate = row(START) | {"duration_days": 1, "departure_city": "Минск", "start_time": "10:00"}
    other = candidate | {"departure_city": "Брест", "route": "Минск"}
    assert not dialogue._matching([other], profile, 3)
    assert not dialogue._matching([candidate | {"start_time": "09:00"}], profile, 3)
    assert not dialogue._matching([candidate | {"duration_days": 3}], profile, 3)
    assert not dialogue._matching([candidate | {"duration_days": None, "end_time": "02:00"}], profile, 3)
    assert dialogue._matching([candidate], profile, 3)


def test_inexact_availability_stays_inexact_in_english():
    text = routing.card_text(row(START, seats="много"), "en")
    assert "много" not in text and "many" in text.lower()


@pytest.mark.parametrize(("time", "duration", "days"), [
    ("9.00", "8 час 30 мин", 1), ("22.00", "3 час 30 мин", 2),
])
def test_published_distance_and_return_location(time, duration, days):
    from services.api.viapol import programs

    details = parse_program(f"""<div class="psubtitle">Дудутки</div>
        <p class="ptourtextbr">Продолжительность экскурсии: 150 км, {duration}
        Место начала экскурсии: {time}, Минск, гостиница. Место окончания: Минск, ж/д вокзал</p>""")
    seen = programs.with_program(row(START), details)
    assert seen.get("duration_days") == days
    assert seen["departure_city"] == "Минск"
    assert not seen.get("end_time")


def test_program_start_does_not_break_schedule_identity():
    from services.api.viapol import catalog, programs

    published = row(START) | {"start_time": ""}
    enriched = programs.with_program(published, {"start_time": "10:00"})
    assert dialogue.meets_transfer(enriched, {"earliest_departure": "10:00"})
    assert catalog.matching_departures([published], enriched) == [published]


def test_missing_departure_city_is_not_a_verified_match():
    profile = {"start": START, "people": 1, "departure_city": "Minsk"}
    assert not dialogue._matching([row(START) | {"route": "Минск"}], profile, 3)
