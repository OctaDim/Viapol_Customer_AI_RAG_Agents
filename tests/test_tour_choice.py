"""AE5, AE91. One booking per conversation, including after a comparison."""

import pytest
from psycopg.types.json import Jsonb

from services.api.viapol import store, turn_limits
from tests.test_case_context import client as client  # noqa: PLC0414
from tests.test_case_context import tools as tools  # noqa: PLC0414
from tests.test_contextual_questions import install, state
from tests.test_dialogue_graph import channel_session


@pytest.mark.parametrize("channel", ["telegram", "pwa", "widget"])
@pytest.mark.parametrize("lang", ["ru", "en"])
def test_two_tours_need_a_choice_then_a_private_conversation(client, tools, monkeypatch, channel, lang):
    ident, send = channel_session(client, channel, lang)
    ru = lang == "ru"
    question = ("Какой тур оставить в этом диалоге и хотите ли вы заменить прежний выбор?" if ru
                else "Which tour should we keep here and would you like to replace your earlier choice?")
    with store.connect() as db:
        db.execute("UPDATE cases SET state=%s WHERE id=%s", (Jsonb({"route": "Несвиж", "people": 5}), ident))
        store.message(db, ident, "tourist", "Мир" if ru else "Mir")
        for n in range(13):
            store.message(db, ident, "tourist", f"museum {n}")
        store.message(db, ident, "staff", "private note", public=False)
        store.message(db, ident, "staff", "museum entrance")
        store.message(db, ident, "tourist", "Несвиж" if ru else "Nesvizh")
        store.message(db, ident, "tourist", "castle only")
        store.message(db, ident, "ai", "Мир — park. Несвиж — lake." if ru else "Mir — park. Nesvizh — lake.")
    answers = iter([
        {"intent": "staff", "clarification": {"missing": ["tour to keep"], "question": question}},
        {"intent": "staff", "tour_choice": {"action": "keep", "here": "Несвиж"}},
        *[{"intent": "staff", "tour_choice": {"action": "additional", "other": "Мир"}}] * 2,
    ])
    install(monkeypatch, lambda *_: next(answers))
    send(1, "Забронируйте Мир и Несвиж" if ru else "Book both tours, Mir and Nesvizh")
    assert question in state(ident)[1][-1]
    send(2, "Здесь Несвиж" if ru else "Keep Nesvizh here")
    assert state(ident)[0]["route"] == "Несвиж"
    for n in (3, 4):
        send(n, "Хочу заказать ещё и Мир" if ru else "I'd also like to book Mir")
        profile, replies = state(ident)
        action, = profile["actions"]
        assert action["action"].startswith("/switch ")
        child = int(action["action"].split()[1])
        assert str(child) in replies[-1] and ("один тур" if ru else "one tour") in replies[-1]
        assert profile["route"] == "Несвиж"
    with store.connect() as db:
        rows = db.execute("SELECT * FROM cases WHERE origin_identity=(SELECT origin_identity FROM cases WHERE id=%s)",
                          (ident,)).fetchall()
        assert len(rows) == 2 and all(row["mode"] == "ai" and row["origin_channel"] == channel for row in rows)
        assert not db.execute("SELECT 1 FROM transfers WHERE case_id IN (%s,%s)", (ident, child)).fetchone()
        messages = [r["body"] for r in db.execute("SELECT body FROM messages WHERE case_id=%s ORDER BY id", (child,))]
        assert messages[1:14] == [f"museum {n}" for n in range(13)]
        assert "museum entrance" in messages and "park" in str(messages)
        assert not any(word in str(messages) for word in ("castle only", "private", "lake", "Несвиж", "Nesvizh"))
        other = state(child)[0]
        assert other["route"] == "Мир" and "people" not in other and "chosen" not in other


def test_replace_keeps_one_tour_without_opening_another(client, tools, monkeypatch):
    ident, send = channel_session(client, "pwa", "ru")
    roles = []

    def respond(role, data):
        roles.append(role)
        if role == "primary":
            return turn_limits.Failure("timeout")
        if len(roles) == 2:
            return {"intent": "staff"}
        if len(roles) == 4:
            assert "replace" in data["task"]
            return {"missing": ["tour"], "question": "Какой тур выберем здесь, хотите заменить текущий?"}
        return {"intent": "plan", "tour_choice": {"action": "replace", "here": "Мир"}}

    install(monkeypatch, respond)
    send(1, "Хочу забронировать оба тура, Несвиж и Мир")
    assert "заменить" in state(ident)[1][-1]
    assert roles == ["primary", "fallback"] * 2
    send(2, "Замените на Мир")
    profile, replies = state(ident)
    assert "Мир" in replies[-1] and profile["route"] == "Мир"
    assert "_tour_children" not in profile and not profile["tour_choice"]["pending"]


@pytest.mark.parametrize("text", ["Сравните Мир и Несвиж", "Не хочу заказывать ещё и Мир", "Заказать два места в Несвиж"])
def test_suggestion_alone_does_not_open_a_case(client, tools, monkeypatch, text):
    ident, send = channel_session(client, "widget", "ru")
    with store.connect() as db:
        db.execute("UPDATE cases SET state=%s WHERE id=%s", (Jsonb({"route": "Несвиж"}), ident))
    install(monkeypatch, lambda *_: {"intent": "clarify", "tour_choice": {"action": "additional", "other": "Брест"},
                                   "clarification": {"missing": ["preferences"], "question": "Какие у вас пожелания?"}})
    send(1, text)
    assert "_tour_children" not in state(ident)[0]
    with store.connect() as db:
        assert db.execute("SELECT count(*) AS n FROM cases").fetchone()["n"] == 1


def test_split_rolls_back_then_replays_once(tools, monkeypatch):
    from services.api.viapol import case_context, domain_mcp, routing
    from tests.test_case_context import incoming

    item = incoming()
    ident = item["case_id"]
    turn = {"intent": "tour_choice", "profile": {"route": "Несвиж",
            "tour_choice": {"here": "Несвиж", "names": ["Несвиж", "Мир"], "pending": False}},
            "additional_tour": "Мир", "reply": "Несвиж"}
    with store.connect() as db:
        case = db.execute("SELECT * FROM cases WHERE id=%s", (ident,)).fetchone()
        args = case_context.stage(db, case, item, turn, True, None, None, False).model_dump()

    def fail(*args, **kwargs):
        raise RuntimeError("interrupted before publication")

    with monkeypatch.context() as patch:
        patch.setattr(routing, "public", fail)
        with pytest.raises(domain_mcp.ToolResultUnavailable):
            tools("update_case_context", args)
    with store.connect() as db:
        assert db.execute("SELECT count(*) AS n FROM cases").fetchone()["n"] == 1
    assert tools("update_case_context", args).status == "applied"
    assert tools("update_case_context", args).status == "already_applied"
    with store.connect() as db:
        assert db.execute("SELECT count(*) AS n FROM cases").fetchone()["n"] == 2
        assert len(state(ident)[1]) == 1


@pytest.mark.parametrize("channel", ["pwa", "widget"])
def test_second_tour_switch_is_session_scoped(client, tools, monkeypatch, channel):
    from uuid import uuid4

    from tests.test_web_journey import new_session

    ident, headers = new_session(client, channel)
    _, foreign = new_session(client, channel)
    profile = {"route": "Несвиж", "tour_choice": {"here": "Несвиж", "names": ["Несвиж", "Мир"]},
               "_tour_preferences": {"Мир": {"people": 3, "route": "Мир"}}}
    with store.connect() as db:
        db.execute("UPDATE cases SET state=%s WHERE id=%s", (Jsonb(profile), ident))
        store.message(db, ident, "tourist", "В Мир хотим втроём")
    install(monkeypatch, lambda *_: {"intent": "staff", "tour_choice": {"action": "additional"}})
    assert client.post("/v1/messages", headers=headers, json={
        "case": ident, "lang": "ru", "operation": str(uuid4()), "text": "Хочу заказать ещё и другой тур",
    }).is_success
    original = client.get("/v1/history", headers=headers).json()
    assert original["case"] == ident
    child = int(original["actions"][0]["action"].split()[1])
    assert client.post(f"/v1/cases/{child}", headers=foreign).status_code == 403
    assert client.post(f"/v1/cases/{child}", headers=headers).is_success
    opened = client.get("/v1/history", headers=headers).json()
    assert opened["case"] == child and opened["messages"][0]["body"] == "В Мир хотим втроём"
    assert state(child)[0]["people"] == 3
    with store.connect() as db:
        db.execute("UPDATE cases SET last_tourist=now()-interval '9999 days' WHERE id=%s", (child,))
    assert client.post(f"/v1/cases/{child}", headers=headers).status_code == 410


def test_replace_and_do_not_confuse_extra_seats_with_a_second_tour():
    from services.api.viapol import dialogue, telegram_intent, tour_choice

    original = {"route": "Несвиж", "tour_choice": {"here": "Несвиж", "names": ["Мир", "Несвиж"]}}
    proposal = telegram_intent.TourChoice(action="replace", here="Мир")
    choice = tour_choice.resolve({"text": "Замените Несвиж на Мир", "profile": original},
                                 {"intent": "plan", "tour_choice": proposal}, dialogue.ROUTES)
    assert choice["profile"]["route"] == "Мир" and not choice["additional_tour"]
    result = tour_choice.resolve({"text": "Забронируйте ещё два места", "profile": original},
                                 {"intent": "staff"}, dialogue.ROUTES)
    assert not result.get("additional_tour")


def test_mixed_comparison_transfers_the_complete_second_program_only():
    from services.api.viapol import dialogue, tour_choice

    body = ("Сравнение опубликованных программ\n\nНесвиж · 2032-01-03\nМаршрут: Несвиж\nЦена: 70 BYN\n"
            "Включено: экскурсия по замку\n\nМир · 2032-01-04\nМаршрут: Мир\nЦена: 80 BYN\nВключено: обед")
    excerpt = tour_choice.excerpt(body, dialogue.ROUTES, "Мир")
    assert excerpt == body.split("\n\n")[-1]


def test_ambiguous_other_is_not_selected_from_three_tours():
    from services.api.viapol import dialogue, telegram_intent, tour_choice

    original = {"route": "Несвиж", "tour_choice": {"here": "Несвиж", "names": ["Мир", "Несвиж", "Брест"]}}
    result = tour_choice.resolve({"text": "Хочу заказать ещё и другой тур", "profile": original},
                                 {"intent": "staff", "tour_choice": telegram_intent.TourChoice(
                                     action="additional", other="Мир")}, dialogue.ROUTES)
    assert result["profile"]["tour_choice"]["pending"] and not result["additional_tour"]


@pytest.mark.parametrize("text", ["Какие ещё туры в Мир можно заказать?", "Можно ли заказать ещё Мир?",
                                  "Не надо бронировать ещё Мир", "Can I also book Mir?"])
def test_a_question_or_refusal_is_not_an_order(text):
    from services.api.viapol import dialogue, telegram_intent, tour_choice

    profile = {"route": "Несвиж", "tour_choice": {"here": "Несвиж", "names": ["Мир", "Несвиж"]}}
    result = tour_choice.resolve({"text": text, "profile": profile}, {
        "intent": "staff", "tour_choice": telegram_intent.TourChoice(action="additional", other="Мир")
    }, dialogue.ROUTES)
    assert not result.get("additional_tour") and result["intent"] != "staff"
