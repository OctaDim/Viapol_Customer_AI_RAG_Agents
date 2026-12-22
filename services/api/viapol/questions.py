"""Resolve follow-up questions against the published card or confirmed program."""
import re
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from datetime import date
from urllib.parse import urlsplit

from . import (
    assessment,
    clarifications,
    company_facts,
    competitors,
    pricing,
    programs,
    source_mcp,
)

CONDITIONS = {
    "pickup": re.compile(r"трансфер|забер\w*|посадк\w*|pickup|pick (?:me|us|you) up|hotel transfer", re.IGNORECASE),
    "meeting": re.compile(r"место сбора|время сбора|meeting point|meeting time", re.IGNORECASE),
}
MEAL = re.compile(r'\b(?:обед\w*|питани\w*|lunch|meal)\b', re.IGNORECASE)
ORDINAL = re.compile(r'\b(?:во? втором|в третьем|в первом|first|second|third|option\s+[123])\b', re.IGNORECASE)
URL = re.compile(r'https?://[^\s<>"\]\)]+')
SIMILAR = re.compile(r"\b(?:похож\w*|аналог\w*|similar|equivalent)\b", re.IGNORECASE)
AFFIRMATIVE = re.compile(r'^(?:да|верно|именно|yes|correct|that one)[.! ]*$', re.IGNORECASE)
NEGATIVE = re.compile(r'^(?:нет|no|другой|another)[.! ]*$', re.IGNORECASE)


def translated(turn, ru, en):
    return en if turn["lang"] == "en" else ru


def classify(text, profile):
    if text.startswith("inspect:"):
        return "program"
    if URL.search(text) or SIMILAR.search(text):
        return "program"
    if (profile.get("program_question") or profile.get("comparison_question")) and (AFFIRMATIVE.fullmatch(text) or NEGATIVE.fullmatch(text)
        or MEAL.search(text) or re.fullmatch(r"\d{4}-\d{2}-\d{2}", text) or not any(char.isdigit() for char in text)):
        return "program"
    if MEAL.search(text) or condition_kind(text):
        return "program"
    if re.search(r'почему виаполь|о компании|about viapol|why viapol', text, re.IGNORECASE):
        return "company"
    return None


def record_list(profile, options):
    previous = profile.get("options", [])
    if previous and previous != options:
        profile["previous_options"] = previous
    profile["options"] = options


def published_details(db, turn, options, *, scheduled_cards=False):
    urls = list(dict.fromkeys(url for card in options if (url := programs.program_url(card.get("url")))))

    def read(url):
        if scheduled_cards and not source_mcp.enabled():
            if db is None:
                return None
            saved = programs.observation(db, url, turn["cfg"], allow_fetch=False)
            if not saved:
                return None
            return saved["data"] | {k: saved[k] for k in ("source", "checked_at", "cached")}
        return programs.read(db, url, turn["cfg"])

    if source_mcp.enabled() and urls:
        with ThreadPoolExecutor(max_workers=min(len(urls), turn["cfg"]["programs"]["parallel_requests"])) as pool:
            tasks = {url: pool.submit(copy_context().run, read, url) for url in urls}
            return {url: task.result() for url, task in tasks.items()}
    return {url: read(url) for url in urls}


def comparison_lines(turn, card, details, answer=None):
    unknown = translated(turn, "не указано", "not stated")
    duration = programs.duration_label(programs.with_program(card, details), turn["lang"])
    services = details.get("included") or []
    if turn.get("model_messages") and turn["lang"] == "en":
        services = [s for s in services if not re.search("[а-яё]", s, re.IGNORECASE)]
    description = details.get("description") or []
    heading = card_name(card, turn["lang"])
    route = card.get("route") or unknown
    meal = official_meal(details)
    lines = [
        heading, *([answer] if answer else []), translated(turn, "Маршрут: ", "Route: ") + route,
        translated(turn, "Длительность: ", "Duration: ") + (duration or unknown),
        translated(turn, "Цена: ", "Price: ") + (pricing.visible_price(card, turn["lang"]) if card.get("price") else unknown),
    ]
    if services or not details.get("included"):
        lines.append(translated(turn, "Включено: ", "Included: ") + (" · ".join(services)[:360] or unknown))
    if meal == "extra":
        lines.append(translated(turn, "Обед оплачивается отдельно.", "Lunch is paid separately."))
    if description and answer is None and not (turn["lang"] == "en" and re.search("[а-яё]", description[0], re.IGNORECASE)):
        lines.append(description[0][:220])
    if details.get("cached") and details.get("checked_at"):
        lines.append(translated(turn, "Последняя проверка программы: ", "Program last checked: ") + details["checked_at"])
    return "\n".join(lines)


def comparison_reference(turn, offer):
    unknown = translated(turn, "не указано", "not stated")
    duration = offer.get("duration_days")
    meal = {"extra": translated(turn, "оплачивается отдельно", "paid separately"),
            "included": translated(turn, "включён", "included")}.get(offer.get("meal"), unknown)
    price = offer.get("reference")
    basis = (translated(turn, " за группу", " per group") if price and price["basis"] == "group"
             else translated(turn, " с человека", " per person"))
    price_text = f"{price['amount']} {price['currency']}" + basis if price else unknown
    return "\n".join([
        offer.get("title") or translated(turn, "Предложение по ссылке", "Linked offer"), offer["source"],
        translated(turn, "Маршрут: ", "Route: ") + (", ".join(offer_routes(offer)) or unknown),
        translated(turn, "Длительность: ", "Duration: ") + (str(duration) + translated(turn, " дн.", " days") if duration else unknown),
        translated(turn, "Включённые услуги: ", "Included services: ") + (offer.get("included") or unknown),
        translated(turn, "Обед: ", "Lunch: ") + meal,
        translated(turn, "Цена: ", "Price: ") + price_text,
    ])


def comparison_cards(turn, offer):
    if not offer and turn.get("referenced_cards") and not turn.get("linked_comparison"):
        return turn["referenced_cards"]
    options = turn["profile"].get("options") or []
    selected = turn["profile"].get("chosen")
    named = [card for card in options if card["title"].casefold() in turn["text"].casefold()
             or card.get("date") and card["date"] in turn["text"]]
    return ([selected] if selected else options[:1]) if offer else (named if len(named) > 1 else options)[:2]


def question_state(turn):
    flow = turn.get("agenda")
    return flow.evidence if flow and flow.evidence.get("question") else None


def question_program(db, turn, url):
    if state := question_state(turn):
        from . import related_tasks

        canonical = programs.program_url(url)
        if canonical and canonical not in state["programs"]:
            flow = turn["agenda"]
            related_tasks.request_details(turn, [{"url": canonical}], list(flow.completed))
            flow.next_step = "dispatch"
            return None
        return related_tasks.program_details(turn["agenda"]).get(canonical)
    return programs.read(db, url, turn["cfg"])


def question_offer(turn, url):
    if state := question_state(turn):
        return state["offers"].get(url)
    return competitors.read(url, turn["cfg"])


def compare(db, turn, offer=None):
    cards = comparison_cards(turn, offer)
    if state := question_state(turn):
        from . import related_tasks

        related_tasks.request_details(turn, cards)
        if turn["agenda"].ready():
            turn["agenda"].next_step = "dispatch"
            return {"agenda": turn["agenda"]}
        details = related_tasks.program_details(turn["agenda"])
        facts = state["facts"]
    else:
        details = published_details(db, turn, cards)
        facts = company_facts.read(turn)
    reply, source = render_comparison(turn, cards, offer, details)
    return {"reply": reply, "reply_source": source, "fact_candidates": facts}


def render_comparison(turn, cards, offer, evidence):
    parts = [translated(turn, "Сравнение опубликованных программ", "Comparison of published programs")]
    rows = [evidence.get(programs.program_url(card.get("url"))) or {} for card in cards]
    if (cards and turn.get("model_messages") and turn.get("context_read") and not offer
            and any(rows) and (turn.get("linked_comparison") or turn.get("intent") == "compare")):
        answers = assessment.explain(turn, cards, evidence, turn["text"])
        if answers:
            lines, source = answers
            if ((flow := turn.get("agenda")) and flow.evidence.get("shared_answer")
                    and len(cards) > 1 and len(lines) == len(cards) and len(set(lines)) == 1):
                common = translated(turn, "Во всех сравниваемых программах", "Across the compared programs")
                sections = [comparison_lines(turn, card, data, "") for card, data in zip(cards, rows, strict=True)]
                return "\n\n".join([common + "\n" + lines[0], *sections]), source
            return "\n\n".join(comparison_lines(turn, card, data, answer)
                                  for card, data, answer in zip(cards, rows, lines, strict=True)), source
        else:
            parts = [translated(turn, "Не удалось проверить все условия сравнения.",
                                "I could not verify all comparison criteria.")]
    parts.extend(comparison_lines(turn, card, details) for card, details in zip(cards, rows, strict=True))
    if offer:
        parts.append(comparison_reference(turn, offer))
        if rows and official_meal(rows[0]) == "included" and offer.get("meal") == "extra":
            parts.append(translated(turn, "У Виаполя обед входит в опубликованную стоимость.",
                                    "Viapol’s published fare includes lunch."))
    return "\n\n".join(parts), "api"


DAYS_RU = ("понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье")
DAYS_EN = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")


def card_name(card, lang=None):
    day = card.get("date", "")
    if day and lang:
        days = DAYS_EN if lang == "en" else DAYS_RU
        day += " · " + days[date.fromisoformat(day).weekday()]
    return " · ".join(filter(None, (card["title"], day, programs.start_time(card))))


def offer_routes(offer):
    from .dialogue import ROUTES
    return list(dict.fromkeys(route for token, route in ROUTES.items()
                              if re.search(r"\b" + token + r"\b", offer["text"], re.IGNORECASE)))


def official_meal(program):
    text = ". ".join(program.get("included", []) + program.get("description", []))
    match = competitors.meal_condition(text)
    return match or ("included" if programs.meal_included(program) else None)


def request_detail(turn, profile, task, offline_ru, offline_en):
    if turn.get("context_read") or turn.get("model_messages"):
        routes = profile.get("comparison_question", {}).get("routes", [])
        return clarifications.ask(turn | {"profile": profile}, task, evidence=", ".join(routes))
    return {"asks_tourist": True, "profile": profile, "reply": translated(turn, offline_ru, offline_en)}


def named_cards(turn):
    """Resolve a title within visible options without changing the chosen departure."""
    from .tour_choice import mentioned

    profile = turn["profile"]
    cards = [*profile.get("options", []), *profile.get("previous_options", [])]
    if profile.get("chosen"):
        cards.append(profile["chosen"])
    titles = {}
    for card in cards:
        title = card.get("title", "").strip().casefold()
        for key in (title, title.partition(",")[0].strip()):
            if key:
                titles.setdefault(key, []).append(card)
    if not titles:
        return []
    names = mentioned(turn.get("text", ""), {name: name for name in titles})
    return distinct_cards([card for name in names for card in titles[name]])


def visible_programs(profile):
    cards = [*profile.get("options", []), *profile.get("discussed_programs", []),
             profile.get("chosen"), *profile.get("previous_options", [])]
    return distinct_cards([card for card in cards if card and card.get("title")
                           and programs.program_url(card.get("url"))])


def remember_discussion(profile, cards):
    recent = distinct_cards([*cards, *profile.get("discussed_programs", [])])
    profile["discussed_programs"] = [
        {key: card[key] for key in ("title", "url", "date", "start_time", "route", "cached") if key in card}
        for card in recent[:12]
    ]


def program_section(turn, name, text, data):
    reply = name + "\n" + text
    if data.get("cached"):
        reply += translated(turn, "\nПоследняя проверка — ", "\nLast checked on ") + data["checked_at"]
    return reply


def applicable(db, turn, profile, cards, text):
    if len(cards) == 1:
        return answer(db, turn, profile, cards[0], text)
    if not turn.get("model_messages") or not question_state(turn):
        return confirm(turn, profile, cards, text)
    from . import related_tasks
    from .dialogue import unavailable_reply

    flow = turn["agenda"]
    related_tasks.request_details(turn, cards, list(flow.completed))
    if flow.ready():
        flow.next_step = "dispatch"
        return {"agenda": flow}
    details = related_tasks.program_details(flow)
    urls = [programs.program_url(card["url"]) for card in cards]
    known = [card for card, url in zip(cards, urls, strict=True)
             if assessment.evidence_lines(card, details.get(url))]
    lines = {}
    source = "api"
    if known:
        checked = assessment.explain(turn, known, details, text)
        if checked:
            answers, source = checked
            lines = {choice_key(card): line for card, line in zip(known, answers, strict=True)}
        elif flow.budget.both_failed or not flow.budget.semantic_rejected or flow.budget.privacy_blocked:
            return unavailable_reply(turn)
    names = [card_name(card, turn["lang"]) for card in cards]
    if (len(lines) == len(cards) and len(set(lines.values())) == 1 and flow.evidence.get("shared_answer")
            and not any(data.get("cached") for data in details.values())):
        reply = " / ".join(names) + "\n" + next(iter(lines.values()))
    else:
        gap = translated(turn, "В программе нет подтверждения.", "I could not verify this in the program.")
        sections = []
        for card, name, url in zip(cards, names, urls, strict=True):
            sections.append(program_section(turn, name, lines.get(choice_key(card), gap), details.get(url) or {}))
        reply = "\n\n".join(sections)
    if len(lines) < len(cards):
        reply += translated(turn, "\nНедостающие сведения можно уточнить у сотрудника.",
                            "\nStaff can help check the missing details.")
    remember_discussion(profile, cards)
    return {"reply": reply, "profile": profile, "answer_basis": {"programs": urls},
            "substantive": bool(lines), "reply_source": source}


def references(text):
    return list(dict.fromkeys(url.rstrip(".,;") for url in URL.findall(text)))


def question(db, turn):
    profile = dict(turn["profile"])
    pending = profile.get("program_question", {})
    text = turn["text"]
    links = references(text)
    if len(links) == 2 and (turn.get("linked_comparison") or (
            not turn.get("model_messages") and re.search(r"сравн|compare|разниц|difference", text, re.IGNORECASE))):
        return compare_links(db, turn, profile, links)
    if links:
        return follow_link(db, turn, profile, links[0])
    if not turn.get("model_messages") and (comparison := profile.pop("comparison_question", None)):
        match = re.search(r"замк|дворц|castle|palace|\b(?:оба|both)\b", text, re.IGNORECASE)
        routes = offer_routes({"text": text})
        if routes or (match and comparison.get("routes")):
            profile.setdefault("route", (routes or comparison["routes"])[0])
        if re.search(r"один день|одноднев|one day|single day", text, re.IGNORECASE):
            profile["duration_days"] = 1
        if profile.get("route") or profile.get("interests"):
            return {"profile": profile, "continue_search": True}
        return request_detail(
            turn, profile, "Identify the preferred route after a failed match",
            "Не нахожу такой тур. Подберу поездку Виаполя по вашим пожеланиям. Какой маршрут вам интересен?",
            "I could not find that tour. I can suggest a Viapol trip. Which route would you like?",
        )
    if direct := turn.get("program_card"):
        return answer(db, turn, profile, direct, text)
    ordinal = turn.get("ordinal")
    if not ordinal and (position := ORDINAL.search(text)):
        ordinal = ordinal_index(position.group()) + 1
    if turn.get("program_destination") and not ordinal:
        pending = {}
        profile.pop("program_question", None)
    if not pending and not ordinal and not turn.get("program_destination") and (named := named_cards(turn)):
        return applicable(db, turn, profile, named, text)
    if not pending and not ordinal and (refs := turn.get("referenced_cards")):
        return applicable(db, turn, profile, refs, text)
    if not pending and not ordinal and (subject := turn.get("program_name")) and question_state(turn):
        catalogue = stored_cards(db, turn, None)
        matching = [card for card in catalogue if programs.matches_route(card, subject)
                    and programs.matches_route(card, turn.get("program_destination"))]
        exact = [card for card in matching
                 if programs.normalized_name(card["title"]) == programs.normalized_name(subject)]
        matching = exact or matching
        if len(matching) == 1:
            return answer(db, turn, profile, matching[0], text)
        if matching:
            return applicable(db, turn, profile, matching[:3], text)
        return request_detail(turn, profile, "Resolve an unidentified program name",
                              "Уточните название программы.", "Which program did you mean?")
    if pending:
        selected = selected_card(text, pending.get("cards", []))
        if selected:
            profile.pop("program_question", None)
            return answer(db, turn, profile, selected, pending["text"])
        if NEGATIVE.fullmatch(text):
            profile["program_question"] = {"unknown": True, "cards": [], "text": pending["text"]}
            return request_detail(
                turn, profile, "Resolve the rejected program identification",
                "Как называется нужная программа или какие места хотите посетить?",
                "What is the name of the program, or which places would you like to visit?",
            )
        if pending.get("unknown"):
            rows = stored_cards(db, turn, None)
            wanted = text.casefold().strip()
            matches = [card for card in rows if wanted and wanted in (card["title"] + " " + card["route"]).casefold()]
            if matches:
                return confirm(turn, profile, matches, pending["text"])
            profile.pop("program_question", None)
            return handoff(turn, profile, pending["text"] + "\n" + text)
        return confirm(turn, profile, pending["cards"], pending["text"])
    if not turn.get("model_messages") and SIMILAR.search(text):
        routes = offer_routes({"text": text})
        if len(routes) > 1 and not profile.get("duration_days") and not profile.get("interests"):
            profile["comparison_question"] = {"routes": routes}
            return request_detail(
                turn, profile, "Determine priorities for the itinerary",
                "Что важнее: посетить все названные места или уложиться в один день?",
                "Is visiting all the named places or fitting the trip into one day more important?",
            )
        if profile.get("route") or profile.get("interests"):
            return {"profile": profile, "continue_search": True}
        profile["comparison_question"] = {"routes": routes}
        return request_detail(
            turn, profile, "Identify the trip to match",
            "Как назывался тур или какие места и длительность вам понравились?",
            "What was the tour called, or which places and duration appealed to you?",
        )
    options = profile.get("options", [])
    if ordinal:
        index = ordinal - 1
        latest = shown_cards(db, turn, options)[index:index+1]
        previous = shown_cards(db, turn, profile.get("previous_options", []))[index:index+1]
        candidates = distinct_cards([*latest, *previous])
        if len(candidates) == 1 and latest:
            return answer(db, turn, profile, candidates[0], text)
        if candidates:
            return confirm(turn, profile, candidates, text)
        return request_detail(
            turn, profile, "Resolve the ambiguous departure",
            "Назовите маршрут и дату нужного выезда.",
            "Which route and departure date did you mean?",
        )
    page = turn.get("program_context")
    candidates = [card for card in options if (page and card["title"] == page["title"])]
    selected = profile.get("chosen")
    if page and (not selected or selected["title"] != page["title"]):
        candidates = candidates or [card for card in stored_cards(db, turn, None) if card["title"] == page["title"]]
        if selected:
            candidates = distinct_cards([selected, *candidates])
        if len(candidates) == 1:
            return answer(db, turn, profile, candidates[0], text)
        if candidates:
            return confirm(turn, profile, candidates, text)
    if selected:
        if (not page and turn.get("model_messages") and options
                and all(choice_key(card) != choice_key(selected) for card in options)):
            return applicable(db, turn, profile, distinct_cards([*options, selected]), text)
        return answer(db, turn, profile, selected, text)
    if len(options) == 1:
        return answer(db, turn, profile, options[0], text)
    if options:
        return applicable(db, turn, profile, options, text)
    if turn.get("model_messages") and profile.get("discussed_programs"):
        return applicable(db, turn, profile, profile["discussed_programs"], text)
    return request_detail(
        turn, profile, "Identify which program the traveller refers to",
        "О какой программе или дате вы спрашиваете?",
        "Which program or departure date did you mean?",
    )


def selected_card(text, cards):
    if text.startswith("inspect:"):
        key = text.partition(":")[2]
        return next((card for card in cards if choice_key(card) == key), None)
    if len(cards) == 1 and AFFIRMATIVE.fullmatch(text):
        return cards[0]
    lower = re.sub(r"^(?:про|about|поездку в)\s+", "", text.casefold().strip()).strip(" .!?")
    matches = [card for card in cards if lower and
               (lower in card["title"].casefold() or card["title"].casefold() in lower
                or card.get("route", "").casefold() == lower or card.get("date") == lower)]
    return matches[0] if len(matches) == 1 else None


def shown_cards(db, turn, cards):
    if turn.get("context_read") or not turn.get("telegram") or not turn.get("case_id"):
        return cards
    return [card for card in cards if "_telegram_version" not in card or db.execute("""
        SELECT 1 FROM outbox WHERE bot='public' AND case_id=%s AND selection_version=%s
            AND args->'published_card'->>'key'=%s
            AND (status='sent' OR failure_outcome='unknown' OR send_started)
        LIMIT 1
    """, (turn["case_id"], card["_telegram_version"], card["key"])).fetchone()]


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
    names = translated(turn, " или ", " or ").join(card_name(card, turn["lang"]) for card in candidates)
    buttons = [{"text": card_name(card, turn["lang"])[:64], "action": "inspect:" + choice_key(card)} for card in candidates]
    if turn.get("context_read") or turn.get("model_messages"):
        return clarifications.ask(turn | {"profile": profile}, "Confirm which program the tourist means",
                                  evidence=names, actions=buttons)
    return {"asks_tourist": True, "reply": question + names + "?", "profile": profile, "actions": buttons}


def stored_cards(db, turn, url, exact=False):
    if source_mcp.enabled():
        from .catalog_workflow import read

        rows = state.get("catalogue", []) if (state := question_state(turn)) else read(turn, "read_catalog", {}).rows
        if exact:
            return [row.model_dump() for row in rows if row.url == url]
        by_url = {programs.program_url(row.url): row.model_dump() | {"date": ""} for row in rows}
        return [card for canonical, card in by_url.items() if canonical and (not url or canonical == url)]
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


def compare_links(db, turn, profile, links):
    if not any(programs.program_url(url) for url in links):
        return follow_link(db, turn, profile, links[0])
    cards = []
    offer = None
    for url in links:
        canonical = programs.program_url(url)
        if not canonical:
            offer = question_offer(turn, url)
            if not offer:
                return follow_link(db, turn, profile, url)
            continue
        known = [profile.get("chosen") or {}, *profile.get("options", [])]
        identified = next((card for card in known if card.get("url") == url and card.get("date")), None)
        if not identified:
            observations = stored_cards(db, turn, url, exact=True) if urlsplit(url).query else []
            if observations:
                identified = observations[0]
            else:
                observations = stored_cards(db, turn, canonical)
                if observations:
                    identified = {k: v for k, v in observations[0].items() if k not in {"price", "price_basis"}}
        if identified is None:
            data = question_program(db, turn, canonical)
            if not data:
                return follow_link(db, turn, profile, url)
            identified = {"url": canonical, "title": data["title"]}
        cards.append(identified)
    if cards:
        context = profile | {"options": cards}
        context.pop("chosen", None)
        result = compare(db, turn | {"profile": context}, offer)
        if "reply" in result:
            remember_discussion(profile, cards)
            result["profile"] = profile
        return result
    return follow_link(db, turn, profile, links[0])


def follow_link(db, turn, profile, raw):
    canonical = programs.program_url(raw)
    original = profile.get("program_question", {}).get("text") or turn["text"]
    if not canonical:
        offer = question_offer(turn, raw)
        compare_requested = re.search(r"сравн|compare|разниц|difference", turn["text"], re.IGNORECASE)
        if offer and compare_requested and (profile.get("options") or profile.get("chosen")):
            return compare(db, turn | {"profile": profile}, offer)
        routes = offer_routes(offer) if offer else []
        if offer and offer["reference"]:
            profile["reference_price"] = offer["reference"]
        if len(routes) == 1 and not profile.get("route"):
            profile["route"] = routes[0]
        if profile.get("route") or profile.get("interests"):
            return {"profile": profile, "continue_search": True}
        profile["comparison_question"] = {"routes": routes}
        if len(routes) > 1:
            return request_detail(
                turn, profile, "Resolve tradeoffs in the comparison",
                "Вам важно посетить оба замка или уложиться в один день?",
                "Is visiting both castles or fitting the trip into one day more important?",
            )
        return request_detail(
            turn, profile, "Determine what matters about the reference trip",
            "Что понравилось в этой поездке: места, длительность или цена?",
            "What appealed to you about the trip: the places, the duration or the price?",
        )
    rows = stored_cards(db, turn, raw, exact=True) if urlsplit(raw).query else []
    chosen = profile.get("chosen")
    if not rows:
        rows = [card for card in profile.get("options", []) if card.get("url") == raw and card.get("date")]
    if not rows and chosen and chosen.get("date") and programs.program_url(chosen.get("url")) == canonical:
        rows = [chosen]
    matches = rows or stored_cards(db, turn, canonical)
    if matches:
        return confirm(turn, profile, matches, original)
    if published := question_program(db, turn, canonical):
        card = {"url": canonical, "date": "", "title": published["title"], "schedule_unknown": True}
        return confirm(turn, profile, [card], original)
    if question_state(turn) and turn["agenda"].next_step == "dispatch":
        return {"agenda": turn["agenda"]}
    profile["program_question"] = {"unknown": True, "cards": [], "text": original + "\n" + raw if raw not in original else original}
    return request_detail(
        turn, profile, "Identify the unmatched program",
        "Не нашёл программу по ссылке. Как назывался тур или какие места входили в маршрут?",
        "I could not match that link. What was the tour called, or which places were on the route?",
    )


def handoff(turn, profile, request):
    return {"profile": profile, "handoff": True, "handoff_request": request,
            "reply": translated(turn, "Для точного ответа передаю вопрос сотруднику Виаполя.",
                                "I’ll ask a Viapol staff member to verify that for you.")}


def condition_kind(text):
    return next((kind for kind, pattern in CONDITIONS.items() if pattern.search(text)), None)


def remember_confirmation(db, case, text, message):
    if "?" in text or not re.search(r'подтверждаю|confirm(?:ed)?|сбор в|we will', text, re.IGNORECASE):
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
    if state := question_state(turn):
        from . import related_tasks

        flow = turn["agenda"]
        if "lookup_card" not in state:
            related_tasks.request_knowledge(turn, card, list(flow.completed))
            if flow.ready():
                related_tasks.request_details(turn, [card], list(flow.completed))
                flow.next_step = "dispatch"
                return {"agenda": flow}
    condition = condition_kind(text)
    if condition and turn.get("case_id"):
        booking = turn.get("booking") if source_mcp.enabled() else db.execute("SELECT departure FROM bookings WHERE case_id=%s AND status!='cancelled'",
                             (turn["case_id"],)).fetchone()
        evidence = profile.get("confirmed_conditions", {}).get(condition)
        if booking and evidence and evidence['departure'] == booking["departure"]:
            return {"profile": profile,
                    "reply": translated(turn, "Сотрудник подтвердил: ", "A Viapol staff member confirmed: ") + evidence["text"],
                    "answer_basis": {"staff_confirmation": evidence["message"], "text": evidence["text"]}}
        return handoff(turn, profile, card_name(card) + "\n" + text)
    data = question_program(db, turn, card["url"])
    if question_state(turn) and turn["agenda"].next_step == "dispatch":
        return {"agenda": turn["agenda"]}
    name = card_name(card, turn["lang"])
    meal = official_meal(data) if data else None
    if data and turn.get("model_messages") and question_state(turn) and not card.get("schedule_unknown"):
        from .dialogue import unavailable_reply

        url = programs.program_url(card["url"])
        answers = assessment.explain(turn, [card], {url: data}, text)
        if not answers:
            budget = turn["agenda"].budget
            if budget.semantic_rejected and not (budget.privacy_blocked or budget.both_failed):
                gap = translated(turn, "Эту деталь программы подтвердить не удалось. Уточнить у сотрудника?",
                                 "I could not verify this detail in the program. Would you like staff to check?")
                return {"profile": profile, "reply": name + "\n" + gap, "reply_source": "api",
                        "asks_tourist": True, "primary_answer": False, "substantive": False,
                        "actions": [{"action": "/staff", "text": translated(turn, "Уточнить у сотрудника", "Ask staff")}]}
            return unavailable_reply(turn)
        lines, source = answers
        remember_discussion(profile, [card])
        reply = program_section(turn, name, lines[0], data)
        basis = {"program": card["url"]}
        if meal:
            basis["published_meal"] = meal
        return {"profile": profile, "reply": reply, "answer_basis": basis, "reply_source": source}
    if meal == "extra" and MEAL.search(text):
        return {"profile": profile, "answer_basis": {"program": card["url"], "published_meal": meal},
                "reply": name + translated(turn, ": обед оплачивается отдельно по опубликованной программе.",
                                            ": lunch is paid separately according to the published program.")}
    if meal == "included" and MEAL.search(text):
        reply = translated(turn, ": обед включён по опубликованной программе.",
                           ": lunch is included in the published program.")
        if any(term in text.casefold() for term in (
                "без молока", "безмолоч", "без мяса", "вегетариан", "аллерг", "детское меню",
                "dairy", "vegetarian", "meatless", "allerg", "children's menu")):
            return dict(handoff(turn, profile, name + "\n" + text), reply=name + reply + translated(
                turn, " Состав меню для вашего запроса уточнит сотрудник Виаполя.",
                " A Viapol staff member will check whether the menu meets your request."))
        return {"profile": profile, "reply": name + reply, "answer_basis": {"program": card["url"], "published_meal": meal}}
    if data and not MEAL.search(text):
        detail = turn.get("program_detail", "").casefold()
        if detail and detail in text.casefold() and not card.get("schedule_unknown"):
            paragraphs = [*data.get("description", []), *data.get("included", [])]
            limit = turn["cfg"]["transport"]["message_characters"] - len(name) - 100
            sentence = next((line for paragraph in paragraphs for line in re.split(r"(?<=[.!?])\s+|\n", paragraph)
                             if detail in line.casefold() and len(line) <= limit), None)
            if sentence:
                reply = name + "\n" + sentence
            else:
                reply = name + translated(turn, "\nПо опубликованной программе подтвердить эту деталь не удалось.",
                                          "\nI could not confirm that detail in the published program.")
            return {"profile": profile, "reply": reply, "answer_basis": {"program": card["url"]}}
        excerpt = next(iter(data["description"]), "") or next(iter(data["included"]), "")
        if excerpt:
            reply = name + "\n" + excerpt[:turn["cfg"]["transport"]["message_characters"]-len(name)-100]
            if card.get("schedule_unknown"):
                if turn.get("context_read") or turn.get("model_messages"):
                    return clarifications.ask(turn | {"profile": profile}, "Resolve timing for an unscheduled program",
                                              evidence=reply, prefix=reply + "\n")
                reply += translated(turn, "\nВ расписании пока нет даты. На какую дату хотите уточнить выезд?",
                                    "\nThere is no scheduled date yet. Which date should we ask about?")
            return {"profile": profile, "reply": reply,
                    "answer_basis": {"program": card["url"]}}
    return handoff(turn, profile, name + "\n" + text)


def company(db, turn):
    return {"reply": translated(turn, "Могу сравнить опубликованные программы и даты поездок.",
                                "I can compare published programs and departure dates."),
            "fact_candidates": company_facts.read(turn), "company_reply": True}
