"""Resolve follow-up questions against the published card or confirmed program."""
import re
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlsplit

from . import competitors, pricing, programs, source_mcp

CONDITIONS = {
    "pickup": re.compile(r"трансфер|забер\w*|посадк\w*|pickup|pick (?:me|us|you) up|hotel transfer", re.I),
    "meeting": re.compile(r"место сбора|время сбора|meeting point|meeting time", re.I),
}
MEAL = re.compile(r'\b(?:обед\w*|питани\w*|lunch|meal)\b', re.I)
ORDINAL = re.compile(r'\b(?:во? втором|в третьем|в первом|first|second|third|option\s+[123])\b', re.I)
URL = re.compile(r'https?://[^\s<>"\]\)]+')
AFFIRMATIVE = re.compile(r'^(?:да|верно|именно|yes|correct|that one)[.! ]*$', re.I)
NEGATIVE = re.compile(r'^(?:нет|no|другой|another)[.! ]*$', re.I)


def translated(turn, ru, en):
    return en if turn["lang"] == "en" else ru


def classify(text, profile):
    if text.startswith("inspect:"):
        return "program"
    if URL.search(text):
        return "program"
    if profile.get("program_question") and (AFFIRMATIVE.fullmatch(text) or NEGATIVE.fullmatch(text)
        or MEAL.search(text) or not any(char.isdigit() for char in text)):
        return "program"
    if MEAL.search(text) or condition_kind(text):
        return "program"
    if re.search(r'почему виаполь|о компании|about viapol|why viapol', text, re.I):
        return "company"
    return None


def record_list(profile, options):
    previous = profile.get("options", [])
    if previous and previous != options:
        profile["previous_options"] = previous
    profile["options"] = options


def compare(db, turn):
    options = turn["profile"]["options"]
    urls = list(dict.fromkeys(card["url"] for card in options if programs.program_url(card.get("url"))))

    def read(url):
        return programs.read(db, url, turn["cfg"])

    if source_mcp.enabled() and urls:
        with ThreadPoolExecutor(max_workers=len(urls)) as pool:
            evidence = dict(zip(urls, pool.map(read, urls), strict=True))
    else:
        evidence = {url: read(url) for url in urls}
    parts = [translated(turn, "Сравнение опубликованных программ", "Comparison of published programs")]
    for card in options:
        details = evidence.get(card.get("url")) or {}
        description = next(iter(details.get("description", [])), "")
        included = next(iter(details.get("included", [])), "")
        facts = "\n".join(item[:250] for item in (description, included) if item)
        heading = f"{card_name(card)} · {pricing.visible_price(card, turn['lang'])}"
        if card.get("duration_days"):
            heading += f" · {card['duration_days']} " + translated(turn, "дн.", "days")
        parts.append(heading + "\n" + (facts or translated(turn, "Условия программы уточняются.",
                                                                       "Program conditions are yet to be verified.")))
    return {"cards": options, "reply": "\n\n".join(parts)}


def card_name(card):
    return (card["title"] + " · " + card.get("date", "")).strip(" ·")


def question(db, turn):
    profile = dict(turn["profile"])
    pending = profile.get("program_question", {})
    text = turn["text"]
    match = URL.search(text)
    if match:
        return follow_link(db, turn, profile, match.group().rstrip(".,;"))
    if pending:
        selected = selected_card(text, pending.get("cards", []))
        if selected:
            profile.pop("program_question", None)
            return answer(db, turn, profile, selected, pending["text"])
        if NEGATIVE.fullmatch(text):
            profile.pop("program_question", None)
            return {"profile": profile, "reply": translated(
                turn, "Как называется нужная программа или какие места хотите посетить?",
                "What is the name of the program, or which places would you like to visit?")}
        if pending.get("unknown"):
            rows = stored_cards(db, None)
            wanted = text.casefold().strip()
            matches = [card for card in rows if wanted and wanted in (card["title"] + " " + card["route"]).casefold()]
            if len(matches) == 1:
                return confirm(turn, profile, matches, pending["text"])
            profile.pop("program_question", None)
            return handoff(turn, profile, pending["text"] + "\n" + text)
        return confirm(turn, profile, pending["cards"], pending["text"])
    options = profile.get("options", [])
    ordinal = ORDINAL.search(text)
    if ordinal:
        index = ordinal_index(ordinal.group())
        latest = options[index:index+1]
        previous = profile.get("previous_options", [])[index:index+1]
        candidates = distinct_cards([*latest, *previous])
        if len(candidates) == 1 and latest:
            return answer(db, turn, profile, candidates[0], text)
        if candidates:
            return confirm(turn, profile, candidates, text)
        return {"reply": translated(turn, "Назовите маршрут и дату нужного выезда.",
                                     "Which route and departure date did you mean?")}
    page = turn.get("program_context")
    candidates = [card for card in options if (page and card["title"] == page["title"])]
    selected = profile.get("chosen")
    if page and (not selected or selected["title"] != page["title"]):
        candidates = candidates or [card for card in stored_cards(db, None) if card["title"] == page["title"]]
        if selected:
            candidates = distinct_cards([selected, *candidates])
        if len(candidates) == 1:
            return answer(db, turn, profile, candidates[0], text)
        if candidates:
            return confirm(turn, profile, candidates, text)
    if selected:
        return answer(db, turn, profile, selected, text)
    if len(options) == 1:
        return answer(db, turn, profile, options[0], text)
    if options:
        return confirm(turn, profile, options, text)
    return {"reply": translated(turn, "О какой программе или дате вы спрашиваете?",
                                 "Which program or departure date did you mean?")}


def selected_card(text, cards):
    if text.startswith("inspect:"):
        key = text.partition(":")[2]
        return next((card for card in cards if choice_key(card) == key), None)
    if len(cards) == 1 and AFFIRMATIVE.fullmatch(text):
        return cards[0]
    lower = text.casefold().strip()
    matches = [card for card in cards if lower and
               (lower in card["title"].casefold() or card["title"].casefold() in lower
                or card.get("date") == lower)]
    return matches[0] if len(matches) == 1 else None


def ordinal_index(word):
    word = word.casefold()
    if word in {"second", "option 2"} or "втор" in word:
        return 1
    if word in {"third", "option 3"} or "трет" in word:
        return 2
    return 0


def choice_key(card):
    from .store import digest
    return digest(card["url"] + "|" + card.get("date", "") + "|" + card.get("start_time", ""))[:24]


def distinct_cards(cards):
    return list({choice_key(card): card for card in reversed(cards)}.values())[::-1]


def confirm(turn, profile, candidates, original):
    profile["program_question"] = {"cards": candidates, "text": original}
    question = translated(turn, "Вы имеете в виду ", "Did you mean ")
    names = translated(turn, " или ", " or ").join(card_name(card) for card in candidates)
    buttons = [{"text": card_name(card), "action": "inspect:" + choice_key(card)} for card in candidates]
    return {"reply": question + names + "?", "profile": profile, "actions": buttons}


def stored_cards(db, url, exact=False):
    if exact:
        rows = db.execute("""
            SELECT DISTINCT ON (j->>'url', j->>'date') j AS card
            FROM snapshots CROSS JOIN LATERAL jsonb_array_elements(rows) j
            WHERE j->>'url'=%s ORDER BY j->>'url',j->>'date',checked DESC
        """, (url,)).fetchall()
        return [row["card"] for row in rows]
    rows = db.execute("""
        SELECT DISTINCT ON (split_part(j->>'url','?',1)) j AS card
        FROM snapshots CROSS JOIN LATERAL jsonb_array_elements(rows) j
        WHERE %s::text IS NULL OR split_part(j->>'url','?',1)=%s
        ORDER BY split_part(j->>'url','?',1), checked DESC
    """, (url, url)).fetchall()
    return [row["card"] | {"date": ""} for row in rows]


def follow_link(db, turn, profile, raw):
    canonical = programs.program_url(raw)
    if not canonical:
        comparison = competitors.read(raw, turn["cfg"])
        if comparison:
            from .dialogue import ROUTES
            words = comparison["text"].casefold()
            found = list(dict.fromkeys(route for token, route in ROUTES.items()
                                        if re.search(r"\b" + token + r"\b", words)))
            if len(found) == 1 and not profile.get("route"):
                profile["route"] = found[0]
            if comparison["reference"] and not profile.get("budget"):
                profile["reference_price"] = comparison["reference"]
        if profile.get("route"):
            return {"profile": profile, "continue_search": True}
        return {"reply": translated(
            turn, "Что вам важнее в этой поездке: места, длительность или цена? Подберу похожие варианты Виаполя.",
            "What matters most about that trip: the places, the duration or the price? I can find similar Viapol tours."),
                "profile":profile}
    rows = stored_cards(db, raw, exact=True) if urlsplit(raw).query else []
    matches = rows or stored_cards(db, canonical)
    if matches:
        return confirm(turn, profile, matches, turn["text"])
    if published := programs.read(db, canonical, turn["cfg"]):
        card = {"url": canonical, "date": "", "title": published["title"], "schedule_unknown": True}
        return confirm(turn, profile, [card], turn["text"])
    profile["program_question"] = {"unknown": True, "cards": [], "text": turn["text"]}
    return {"profile": profile, "reply": translated(
        turn, "Не нашёл программу по ссылке. Как назывался тур или какие места входили в маршрут?",
        "I could not match that link. What was the tour called, or which places were on the route?")}


def handoff(turn, profile, request):
    return {"profile": profile, "handoff": True, "handoff_request": request,
            "reply": translated(turn, "Для точного ответа передаю вопрос сотруднику Виаполя.",
                                "I’ll ask a Viapol staff member to verify that for you.")}


def condition_kind(text):
    return next((kind for kind, pattern in CONDITIONS.items() if pattern.search(text)), None)


def remember_confirmation(db, case, text, message):
    if "?" in text or not re.search(r'подтверждаю|confirm(?:ed)?|сбор в|we will', text, re.I):
        return
    kind = condition_kind(text)
    if not kind:
        return
    booking = db.execute("SELECT departure FROM bookings WHERE case_id=%s AND status!='cancelled'",
                         (case["id"],)).fetchone()
    if not booking:
        return
    from psycopg.types.json import Jsonb
    state = dict(case["state"])
    state["confirmed_conditions"] = state.get("confirmed_conditions", {}) | {
        kind: {"departure": booking["departure"], "text": text, "message": message},
    }
    db.execute("UPDATE cases SET state=%s WHERE id=%s",(Jsonb(state),case["id"]))


def answer(db, turn, profile, card, text):
    condition = condition_kind(text)
    if condition and turn.get("case_id"):
        booking = db.execute("SELECT departure FROM bookings WHERE case_id=%s AND status!='cancelled'",
                             (turn["case_id"],)).fetchone()
        evidence = profile.get("confirmed_conditions", {}).get(condition)
        if booking and evidence and evidence['departure'] == booking["departure"]:
            return {"profile": profile,
                    "reply": translated(turn, "Сотрудник подтвердил: ", "A Viapol staff member confirmed: ") + evidence["text"],
                    "answer_basis": {"staff_confirmation": evidence["message"], "text": evidence["text"]}}
        return handoff(turn, profile, card_name(card) + "\n" + text)
    data = programs.read(db, card["url"], turn["cfg"])
    name = card_name(card)
    if data and MEAL.search(text) and programs.meal_included(data):
        reply = translated(turn, ": обед включён по опубликованной программе.",
                           ": lunch is included in the published program.")
        if any(term in text.casefold() for term in (
                "без молока", "безмолоч", "без мяса", "вегетариан", "аллерг", "детское меню",
                "dairy", "vegetarian", "meatless", "allerg", "children's menu")):
            return dict(handoff(turn, profile, name + "\n" + text), reply=name + reply + translated(
                turn, " Состав меню для вашего запроса уточнит сотрудник Виаполя.",
                " A Viapol staff member will check whether the menu meets your request."))
        return {"profile": profile, "reply": name + reply, "answer_basis": {"program": card["url"]}}
    if data and not MEAL.search(text):
        excerpt = next(iter(data["description"]), "") or next(iter(data["included"]), "")
        if excerpt:
            reply = name + "\n" + excerpt[:turn["cfg"]["transport"]["message_characters"]-len(name)-100]
            if card.get("schedule_unknown"):
                reply += translated(turn, "\nВ расписании пока нет даты. На какую дату хотите уточнить выезд?",
                                    "\nThere is no scheduled date yet. Which date should we ask about?")
            return {"profile": profile, "reply": reply,
                    "answer_basis": {"program": card["url"]}}
    return handoff(turn, profile, name + "\n" + text)


def company(db, turn):
    from .store import config

    facts = config(db)["company_facts"]
    paragraphs = [
        fact["text_" + turn["lang"]] for fact in facts.values()
        if fact.get("approved_for_tourists") and fact.get("scope") == "company"
    ]
    if paragraphs:
        return {"reply": "\n".join(paragraphs[:1])}
    return {"reply": translated(turn, "Могу сравнить опубликованные программы и даты поездок.",
                                "I can compare published programs and departure dates.")}
