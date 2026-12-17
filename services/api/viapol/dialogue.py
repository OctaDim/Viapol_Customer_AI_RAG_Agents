import hashlib
import json
import logging
from time import monotonic
from datetime import date, datetime, timedelta, timezone
import os
import re
from typing import TypedDict
from zoneinfo import ZoneInfo

from langchain_openai import ChatOpenAI
from langgraph.graph import END, START, StateGraph

from langsmith import tracing_context

from . import catalog, catalog_workflow, itinerary, pricing, privacy, questions, source_mcp, telegram_intent

ROUTES = {"несвиж": "Несвиж", "nesvizh": "Несвиж", "мир": "Мир", "mir": "Мир",
          "минск": "Минск", "minsk": "Минск", "сула": "Сула", "sula": "Сула",
          "брест": "Брест", "brest": "Брест", "гродно": "Гродно", "grodno": "Гродно"}
COUNTS = {"двое": 2, "двоих": 2, "трое": 3, "троих": 3, "четверо": 4, "четверых": 4,
          "пятеро": 5, "two": 2, "three": 3, "four": 4, "five": 5}
PHONE = re.compile(r'(?<!\w)\+\d[\d ()-]{7,}\d')
PEOPLE = re.compile(r'(?:нас|group of|there are|we are)\s+(\d+)\b|\b(\d+)\s*(?:чел|взросл|турист|people|adults|guests)', re.I)
COUNT_WORD = r"\d+|" + "|".join(COUNTS)
EXTRA_PEOPLE = re.compile(rf"\b(?:(?:ещ[её]|another)\s+(?P<suffix>{COUNT_WORD})|(?P<prefix>{COUNT_WORD})\s+more)\b")
GROUP_ALTERNATIVES = re.compile(
    rf"\b(?:нас(?:\s+будет)?|we are|there are|group of)\s+(?P<one>{COUNT_WORD})"
    rf"\s+(?:или|or)\s+(?P<two>{COUNT_WORD})\b"
)
OPTIONAL_PEOPLE = re.compile(r"\b(?:реш\w*|возможн\w*|может|могут|не точно|might|may|possibly|decide)\b")
MINSK = ZoneInfo("Europe/Minsk")
RUSSIAN_MONTHS = ("января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа",
                  "сентября", "октября", "ноября", "декабря")
TRIP_DATE = re.compile(
    r"\b(?:(?P<iso>\d{4}-\d{2}-\d{2})|(?P<day>\d{1,2})\s+(?P<month>"
    + "|".join(RUSSIAN_MONTHS) + r")\b(?:\s+(?P<year>\d{4})\b(?!-\d))?)\b"
)
DECISION_DATE = re.compile(
    r"\b(?:реш\w*|decide)\s+(?:(?:до|к|by|on)\s+)?(?P<when>" + TRIP_DATE.pattern
    + r"|сегодня|завтра|послезавтра|today|tomorrow|the day after tomorrow)\b"
)


class Turn(TypedDict, total=False):
    itinerary_move_from: dict
    case_id: int
    message_id: int | None
    program_context: dict | None
    text: str
    posted_at: datetime
    lang: str
    profile: dict
    cfg: dict
    intent: str
    reply: str
    cards: list
    chosen: dict
    handoff: bool
    handoff_request: str
    actions: list
    continue_search: bool
    primary_answer: bool
    answer_basis: dict
    telegram: bool
    model_messages: list[tuple[str, datetime]]
    clarification: str
    provisional_search: bool
    same_search: bool | None
    published_profile: dict | None
    provisional_reply: bool


def tr(t, ru, en):
    return en if t["lang"] == "en" else ru


_audit = logging.getLogger("viapol.models")

# Third-party debug logs can contain entire HTTP bodies. The service owns
# diagnostics for these clients and emits the allowlisted audit fields below.
for _namespace in ("openai", "httpx", "httpcore", "langchain_openai"):
    _client_log = logging.getLogger(_namespace)
    _client_log.addHandler(logging.NullHandler())
    _client_log.propagate = False


class _PrivateGraph:
    def __init__(self, compiled):
        self._compiled = compiled

    def invoke(self, state):
        # The unredacted state is local to the API, including when a deployment
        # accidentally enables tracing through its environment.
        with tracing_context(enabled=False):
            return self._compiled.invoke(state)



def _record(stage, model, started, result):
    _audit.info(json.dumps({"time": datetime.now(timezone.utc).isoformat(),
                            "stage": stage, "model": model,
                            "duration_seconds": monotonic() - started, "result": result}))


def _model_client(settings, role):
    connection = "primary" if role == "controller" else role
    target = settings["models"][connection]
    model = settings["models"][role]["name"]
    key = os.environ.get("VIAPOL_LLM_" + connection.upper() + "_KEY")
    timeout = "llm_privacy_controller_seconds" if role == "controller" else "llm_" + role + "_seconds"
    if model and target["url"] and key:
        return ChatOpenAI(model=model, base_url=target["url"], api_key=key,
                          timeout=settings["timeouts"][timeout], max_retries=0)


def reply_stream_configured(cfg):
    return any(cfg["models"][role]["name"] and cfg["models"][role]["url"]
               and os.environ.get(f"VIAPOL_LLM_{role.upper()}_KEY") for role in ("primary", "fallback"))


def _call_model(settings, role, instruction, content):
    model = settings["models"][role]["name"]
    started = monotonic()
    try:
        with tracing_context(enabled=False):
            client = _model_client(settings, role)
            if client is None:
                _record(role, model, started, "unconfigured")
                return None
            result = client.invoke([("system", instruction), ("user", content)]).content
        if not isinstance(result, str) or not result.strip():
            _record(role, model, started, "invalid_output")
            return None
    except Exception:
        # Provider exception text can contain the response/request body.
        _record(role, model, started, "error")
        return None
    if role == "controller":
        approved = result.strip() == "SAFE"
        _record(role, model, started, "approved" if approved else "rejected")
    else:
        _record(role, model, started, "success")
    return result.strip()


def stream_public_reply(t, report):
    # This node receives only independently verified public copy. A provider
    # cannot add a claim or disclose another prompt in any published prefix.
    approved = t.get("reply", "")
    if (t["profile"].get("manual") or t.get("handoff") or not approved
            or t["intent"] not in {"plan", "clarify", "compare"}):
        return {}
    cfg = t["cfg"]
    instruction = "Output the approved public reply exactly, with no preface or additional facts."
    for role in ("primary", "fallback"):
        model = cfg["models"][role]["name"]
        started, published = monotonic(), False
        try:
            client = _model_client(cfg, role)
            if client is None:
                continue
            text = ""
            for chunk in client.stream([("system", instruction), ("user", approved)]):
                part = chunk.content
                if not isinstance(part, str):
                    break
                text = (text + part).lstrip()
                if not approved.startswith(text):
                    break
                if part and text:
                    if not report(text):
                        return {}
                    published = True
            _record("public_reply", model, started, "success" if text == approved else "invalid_output")
            if text == approved:
                return {"reply": text}
        except Exception:
            _record("public_reply", model, started, "error")
        if published:
            # Finish with the independently verified answer after a partial attempt.
            break
    return {}


def approved_fragments(t, fragments, *, replacements=None):
    settings = t["cfg"]
    if not settings["models"]["controller"]["name"] or not settings["models"]["primary"]["url"]:
        return None
    # Construct all local fragments before the first network call. The graph
    # never serializes its state, original contact or raw source results.
    started = monotonic()
    try:
        prepared = []
        for index, text in enumerate(fragments):
            redactions = replacements[index] if replacements and index < len(replacements) else None
            prepared.append(privacy.prepare_fragment(text, t["lang"], t.get("case_id"), settings["privacy"],
                                                     ROUTES, replacements=redactions))
    except Exception:
        _record("local_privacy", "", started, "unavailable")
        return None
    check = ("Review this single fragment for unmasked sensitive data. Placeholders such as "
             "<ID: 1235>, <телефон> and <паспорт> are safe. Reply exactly SAFE or BLOCK.")
    for fragment in prepared:
        if _call_model(settings, "controller", check, fragment) != "SAFE":
            return None
    return prepared


def consult_model(t, missing):
    permitted = {"group size", "dates or flexible dates"}
    if not missing or not set(missing) <= permitted:
        return None
    profile = t["profile"]
    remembered = {field: profile[field] for field in ("route", "start", "end", "people") if field in profile}
    fragments = [t["text"]]
    if remembered:
        fragments.append(json.dumps(remembered, ensure_ascii=False))
    prepared = approved_fragments(t, fragments)
    if prepared is None:
        return None
    content = json.dumps({"language": t["lang"], "missing": missing, "fragments": prepared},
                         ensure_ascii=False)
    instruction = ("Ask about the specified missing trip parameters in the tourist's language. "
                   "Use only approved trip context. Do not quote personal data, invent prices, "
                   "availability or facts, or confirm bookings.")
    for role in ("primary", "fallback"):
        reply = _call_model(t["cfg"], role, instruction, content)
        if reply:
            return reply
    return None


def interpret_telegram(t):
    profile = t["profile"]
    fields = ("route", "start", "end", "date_options", "people", "adults", "children", "party_sizes", "budget",
              "awaiting_people")
    remembered = {field: profile[field] for field in fields if field in profile}
    for field in ("chosen", "options", "program_question", "departure_conflict"):
        if profile.get(field):
            remembered["has_" + field] = True
    messages = t["model_messages"]
    fragments = [message for message, _ in messages]
    if remembered:
        fragments.append(json.dumps(remembered, ensure_ascii=False))
    replacements = [[] for _ in messages]
    prepared = approved_fragments(t, fragments, replacements=replacements)
    if prepared is not None:
        contacts = set()
        for (message, _), local in zip(messages, replacements):
            for start, end, kind in local:
                if kind != "<телефон>":
                    continue
                candidate = message[start:end].strip()
                digits = candidate.removeprefix("+").translate(str.maketrans("", "", " ()-."))
                if 9 <= len(digits) <= 15 and digits.isascii() and digits.isdecimal():
                    contacts.add(candidate)
        callback_contact = next(iter(contacts)) if len(contacts) == 1 else None
        dates = [timestamp.astimezone(MINSK).date() for _, timestamp in messages]
        request = {"language": t["lang"], "message_dates": [day.isoformat() for day in dates],
                   "fragments": prepared, "provisional_search": t.get("provisional_search", False)}
        if source_mcp.enabled():
            request["available_tools"] = catalog_workflow.definitions(t)
        content = json.dumps(request, ensure_ascii=False)
        for role in ("primary", "fallback"):
            answer = _call_model(t["cfg"], role, telegram_intent.INSTRUCTION, content)
            if answer and (result := telegram_intent.apply(
                    answer, profile, dates[-1], ROUTES, independent_profile=t.get("published_profile"),
                    contact=callback_contact)):
                if result["intent"] == "compare" and (
                    not profile.get("options") or any(
                        result["profile"].get(key) != profile.get(key) for key in ("start", "end", "date_options")
                    )
                ):
                    result["intent"] = "plan"
                result["profile"].pop("fallback_question", None)
                return result
    return {"profile": profile, "intent": "model_unavailable"}


def trip_dates(text, today):
    dates = list(TRIP_DATE.finditer(text))
    if dates:
        endpoints = []
        try:
            for match in (dates[0], dates[-1]):
                if match['iso']:
                    day = date.fromisoformat(match['iso'])
                else:
                    month = RUSSIAN_MONTHS.index(match['month']) + 1
                    number = int(match['day'])
                    year = int(match['year']) if match['year'] else today.year + (
                        (month, number) < (today.month, today.day))
                    day = date(year, month, number)
                endpoints.append(day.isoformat())
        except ValueError:
            return None
        return tuple(endpoints)
    if re.search(r'\b(?:завтра|tomorrow)\b', text):
        tomorrow = (today + timedelta(days=1)).isoformat()
        return tomorrow, tomorrow
    if re.search(r'\b(?:сегодня|today)\b', text):
        return today.isoformat(), today.isoformat()
    if re.search(r'ближайш|любые даты|any date|next available|flexible', text):
        return today.isoformat(), None
    return None


def group_number(text):
    match = PEOPLE.search(text)
    if match:
        return int(match[1] or match[2])
    return next((n for word, n in COUNTS.items() if re.search(r'\b'+word+r'\b',text)), None)


def group_choices(text, existing):
    def number(value):
        return int(value) if value.isdecimal() else COUNTS[value]

    explicit = GROUP_ALTERNATIVES.search(text)
    if explicit:
        return sorted({number(explicit["one"]), number(explicit["two"])})
    extra = EXTRA_PEOPLE.search(text)
    if extra and OPTIONAL_PEOPLE.search(text[extra.end():]):
        minimum = group_number(text[:extra.start()]) or existing
        count = number(extra["prefix"] or extra["suffix"])
        if minimum and count:
            return [minimum, minimum + count]
    return []


def legacy_manual_action(text):
    return text.isdecimal() or text.casefold() in {"/manual", "/ai", "ближайшие даты", "next available dates"}


def understand(t):
    text = t['text'].strip()
    low = text.casefold()
    p = dict(t['profile'])
    if low in {"/manual", "/ai"}:
        p.pop("manual", None)
        return {"profile": p, "intent": "model_clarification", "clarification": "trip"}
    if low.startswith('keep:') or (p.get('departure_conflict') and questions.selected_card(
            low, [p['departure_conflict']['requested'], p['departure_conflict']['existing']])):
        return {'profile': p, 'intent': 'resolve'}
    options = group_choices(low, p.get("people"))
    count = int(low) if low.isdecimal() and p.get('awaiting_people') else group_number(low)
    if count is not None and not options:
        p["people"] = count
        p.pop("party_sizes", None)
        p.pop("party_decision_date", None)
    pricing.extract(p, text)
    if options:
        p["people"] = options[0]
        if len(options) > 1:
            p["party_sizes"] = options
        else:
            p.pop("party_sizes", None)
            p.pop("party_decision_date", None)
    phone=PHONE.search(text)
    if phone: p['phone']=phone[0].strip()
    routes=[dest for word,dest in ROUTES.items() if re.search(r'\b'+word,low)]
    if routes: p['route']=routes[0]
    move_request = re.search(r"перенес\w*|перенос\w*|поменять дату|reschedul\w*|move (?:my|the) booking|change (?:my|the) booking date",low)
    if move_request and p.get('chosen'):
        p["move_requested"] = True
        p.pop('date_options', None)
        p.pop('start', None)
        p.pop('end', None)
        p.setdefault('route', p['chosen'].get('route', ''))
        if p.get('combine'):
            same_route = [card for card in p.get('selected_departures', [])
                          if p['route'].casefold() in (card['route'] + ' ' + card['title']).casefold()]
            if len(same_route) == 1:
                p['move_from'] = same_route[0]
            else:
                p.pop('move_from', None)
    if re.search(r"добав(?:ить|ьте)|ещ[её] одн|ещ[её] и|две экскурсии|both tours|another tour|add a tour",low):
        if p.get("chosen"):
            p["combine"] = True
            p["selected_departures"] = p.get("selected_departures") or [p["chosen"]]
    posted_at = t.get('posted_at') or datetime.now(MINSK)
    today = posted_at.astimezone(MINSK).date()
    if p.get("party_sizes") and options and (decision := DECISION_DATE.search(low)):
        when = decision["when"]
        if when in {"послезавтра", "the day after tomorrow"}:
            p["party_decision_date"] = (today + timedelta(days=2)).isoformat()
        elif deadline := trip_dates(when, today):
            p["party_decision_date"] = deadline[0]
    date_text = DECISION_DATE.sub("", low) if options else low
    if dates := trip_dates(date_text, today):
        p.pop('date_options', None)
        p['start'], end = dates
        if end is None:
            p.pop('end', None)
        else:
            p['end'] = end
    if re.search(r'без предпочт|любой маршрут|any route|surprise me',low):
        p.pop('route',None)
    context = t.get('program_context')
    if not routes and context and not p.get('route'):
        p['route'] = context['route'] or context['title']
    intent='plan'
    if text.startswith('pick:'):
        intent='choose'
    elif move_request and p.get('move_requested'):
        intent='plan'
    elif re.search(r'позвон|перезвон|сотрудник|оператор|call me|staff|agent please|индивидуальн|private tour|отменить брон|cancel (?:my|the) booking|брониров|резервир|book now',low):
        intent='staff'
    elif re.search(r'сравн|compare',low) and p.get('options'):
        intent='compare'
    elif follow_up := questions.classify(text, p):
        intent = follow_up
    return {'profile':p,'intent':intent}


def clarify(t):
    p=t['profile']
    required=[]
    if not p.get('people'): required.append('group size')
    if not p.get('start'): required.append('dates or flexible dates')
    if p.get('budget') and not p["budget"]["basis"]:
        return {"reply": tr(t, "Это бюджет на человека или на всех участников?",
                             "Is this your budget per person or for the whole group?"), "profile":p}
    if not required:
        return {}
    p['awaiting_people']=not p.get('people')
    prompts={'group size':tr(t,'Сколько человек поедет?','How many people are travelling?'),
             'dates or flexible dates':tr(t,'Какие даты вам удобны? Можно написать «завтра», «8 декабря», дату в формате ГГГГ-ММ-ДД или «ближайшие».',
                                          'Which dates work for you? You can enter “tomorrow”, YYYY-MM-DD or “next available”.')}
    if t.get('model_messages') and not p.get('manual'):
        return {'reply': ' '.join(prompts[field] for field in required), 'profile': p}
    consult = not (p.get('manual') or t.get('telegram') or t.get('provisional_reply'))
    reply = consult_model(t, required) if consult else None
    if not reply and consult and reply_stream_configured(t['cfg']):
        return unavailable_reply(t)
    actions = []
    if not reply:
        reply = ' '.join(prompts[m] for m in required)
        actions.append({'text':tr(t,'Поговорить с сотрудником','Talk to Viapol staff'),'action':'/staff'})
    return {'reply':reply,'profile':p,'actions':actions}


def model_clarification(t):
    prompts = {
        "route": ("Какой маршрут вас интересует?", "Which route interests you?"),
        "group": ("Сколько человек поедет?", "How many people are travelling?"),
        "dates": ("Какие даты вам удобны?", "Which dates work for you?"),
        "trip": ("Какую поездку хотите подобрать или обсудить?", "Which trip would you like to plan or discuss?"),
    }
    p = t["profile"]
    p["awaiting_people"] = t["clarification"] == "group"
    return {"reply": tr(t, *prompts[t["clarification"]]), "profile": p}


def unavailable_reply(t):
    profile = dict(t["profile"])
    profile.pop("manual", None)
    message_id = t.get("message_id")
    if message_id is not None:
        profile["fallback_question"] = message_id
    return {
        "profile": profile,
        "reply": tr(t, "ИИ-помощник временно недоступен. Вы можете передать вопрос сотруднику Виаполя.",
                    "The AI assistant is temporarily unavailable. You can pass your question to a Viapol staff member."),
        "actions": [{"text": tr(t, "Поговорить с сотрудником", "Talk to Viapol staff"),
                     "action": f"staff-question:{message_id}" if message_id is not None else "/staff"}],
        "primary_answer": False,
    }


def _exact_seats(value):
    text = value.strip().casefold()
    if text in {"нет", "нет мест", "0", "—", "–"}:
        return 0
    count = re.match(r"^(\d+)\b", text)
    return int(count[1]) if count else None


def too_few(seats, people):
    available = _exact_seats(seats)
    return available is not None and available < people


def _identity(row):
    return (row.get("source_key", row["key"]), row["url"], row["date"], row.get("start_time", ""))


def _option(row, profile=None):
    # Callback data must stay compact; the published key alone may identify a
    # whole program. Keep the original fields for an exact recheck on selection.
    source_key, url, day, start_time = _identity(row)
    wire = json.dumps([source_key, url, day, start_time], ensure_ascii=False).encode()
    card = {**row, "source_key": source_key, "key": hashlib.sha256(wire).hexdigest()[:32]}
    if profile and (groups := profile.get("party_sizes")):
        available = _exact_seats(row["seats"])
        card["party_availability"] = [
            {"people": people, "status": "unknown" if available is None
             else "available" if available >= people else "unavailable"}
            for people in groups
        ]
    return card


def retained_departures(profile):
    departing = profile.get("move_from")
    return [card for card in profile.get("selected_departures", [])
            if departing is None or _identity(card) != _identity(departing)]


def price_card(card, profile, cfg, rates):
    card["cost_estimate"] = pricing.estimate(card, profile, cfg, rates)
    adults, children = profile.get("adults"), profile.get("children", 0)
    for group in card.get("party_availability", []):
        people = group["people"]
        group_profile = profile | {"people": people}
        if adults is not None and adults + children > people:
            group["cost_estimate"] = {"status": "unknown"}
            continue
        result = pricing.estimate(card, group_profile, cfg, rates)
        if (result and adults is not None and adults + children < people and
                result["status"] in {"within_budget", "missing_child_fare"}):
            result["status"] = "missing_participant_fare"
        group["cost_estimate"] = result


def _matching(rows, profile, limit, connection=None):
    today = datetime.now(MINSK).date().isoformat()
    dates = profile.get("date_options") or [{"start": profile["start"], "end": profile.get("end")}]
    chosen = []
    seen = set()
    selected = retained_departures(profile)
    for row in sorted(rows, key=lambda r: (r["date"], r["title"], r["key"])):
        if row["date"] < today or not any(row["date"] >= option["start"] and
                                         (option["end"] is None or row["date"] <= option["end"])
                                         for option in dates):
            continue
        route = profile.get("route", "").casefold()
        if route not in (row["route"] + " " + row["title"]).casefold():
            continue
        if too_few(row["seats"], profile["people"]) or _identity(row) in seen:
            continue
        if connection and profile.get("combine") and itinerary.conflicts(row, selected, connection):
            continue
        chosen.append(_option(row, profile))
        seen.add(_identity(row))
        if not profile.get("party_sizes") and len(chosen) >= limit:
            break
    if profile.get("party_sizes"):
        rank = {"available": 0, "unavailable": 1, "unknown": 2}
        chosen.sort(key=lambda card: rank[card["party_availability"][-1]["status"]])
    return chosen[:limit]


def reference_order(cards, reference, limit):
    from decimal import Decimal

    amount = Decimal(reference["amount"])
    groups = {-1: [], 0: [], 1: []}
    unknown = []
    for card in cards:
        matched = [fare for fare,currency in pricing.money(card["price"])
                   if currency == reference["currency"] and card.get("price_basis") == "person"]
        if len(matched) != 1:
            unknown.append(card)
            continue
        price = matched[0]
        order = -1 if price < amount else 1 if price > amount else 0
        groups[order].append(card | {"reference_price_group": order})
    leading = [items[0] for items in groups.values() if items]
    extra = [card for items in groups.values() for card in items[1:]]
    return [*leading, *extra, *unknown][:limit]


def departure_conflict_actions(requested, existing, *, legacy_groups=None):
    candidates = (requested, existing)
    comparison = [[*_identity(item), item["price"]] for item in candidates]
    fields = [comparison] if legacy_groups is None else [comparison, legacy_groups]
    return [
        {"text": questions.card_name(item), "action": "keep:" + hashlib.sha256(
            json.dumps([*fields, index], ensure_ascii=False).encode()
        ).hexdigest()[:32]}
        for index, item in enumerate(candidates)
    ]


def build_graph(db, *, on_interpretation=None, on_reply=None):
    def interpret(t):
        if t["text"].startswith("staff-question:"):
            return {"intent": "staff_question"}
        if not t.get("model_messages"):
            return understand(t)
        result = interpret_telegram(t)
        if on_interpretation:
            on_interpretation(result)
        return result

    def staff_question(t):
        profile = dict(t["profile"])
        ident = profile.get("fallback_question")
        if ident is not None and t["text"] == f"staff-question:{ident}":
            row = db.execute("""
                SELECT body FROM messages WHERE id=%s AND case_id=%s AND author='tourist' AND public
            """, (ident, t["case_id"])).fetchone()
            if row:
                profile.pop("fallback_question")
                return {
                    "profile": profile, "handoff": True, "handoff_request": row["body"], "primary_answer": False,
                    "reply": tr(t, "Передаю ваш вопрос сотруднику Виаполя.",
                                "I’m passing your question to a Viapol staff member."),
                }
        return {"reply": tr(t, "Это действие больше недоступно.", "This action is no longer available."),
                "primary_answer": False}

    def conflict_reply(t, p, card, existing):
        p["departure_conflict"] = {"requested": card, "existing": existing}
        actions = departure_conflict_actions(card, existing)
        return {"profile": p, "actions": actions, "reply": " / ".join(action["text"] for action in actions) + "\n" +
                tr(t, "Какую поездку оставить на спорную дату?", "Which trip would you like to keep on that date?")}

    def current_departures(t):
        if not source_mcp.enabled():
            return catalog.refresh(db, t["cfg"])
        catalog.phase("searching")
        result = catalog_workflow.read(t, "read_catalog", {})
        return catalog.Departures([row.model_dump() for row in result.rows], set(result.complete_sources))

    def search(t):
        p = dict(t["profile"])
        p.pop("departure_conflict", None)
        rows = current_departures(t)
        connection = t["cfg"]["itinerary"]
        limit = connection["recommended_options"]
        cards = _matching(rows, p, len(rows) if p.get("budget") or p.get("reference_price") else limit, connection)
        nearest = not cards and p.get('move_requested') and p.get('end') == p['start']
        if nearest and p.get("combine"):
            requested = _matching(rows, p, 2)
            if len(requested) == 1 and (existing := itinerary.conflicts(
                    requested[0], retained_departures(p), connection)):
                return conflict_reply(t, p, requested[0], existing)
        if nearest:
            cards = _matching(rows, p | {'end': None, 'date_options': []}, limit, t['cfg']['itinerary'])
        if p.get("budget"):
            rates = {}
            for card in cards:
                price_card(card, p, t["cfg"], rates)
            cards.sort(key=lambda card: card["cost_estimate"]["status"] == "above_budget")
            cards = cards[:limit]
        elif p.get("reference_price"):
            cards = reference_order(cards, p["reference_price"], limit)
        questions.record_list(p, cards)
        if cards and nearest:
            reply = tr(t, 'На эту дату для вашей группы подходящих мест пока нет. Вот ближайшие доступные выезды для переноса.',
                       'There are no matching places for your group on that date. Here are the next available departures.')
        elif cards:
            reply = tr(t, "Вот подходящие выезды. Какой хотите обсудить?",
                       "Here are matching departures. Which one would you like to discuss?")
        elif rows and source_mcp.enabled() and p.get("end") == p["start"]:
            day = p["start"]
            reply = tr(t, f"На {day} подходящих выездов пока нет. Попробуем другие даты?",
                       f"There are no matching departures for {day}. Shall we try other dates?")
        elif rows:
            reply = tr(t, "По этим условиям подходящих выездов пока нет. Попробуем другие даты?",
                       "No matching departures for these preferences. Shall we try other dates?")
        else:
            reply = tr(t, "Пока не удалось проверить расписание. Можно уточнить даты у сотрудника.",
                       "I could not verify the timetable. A member of staff can check the dates.")
        # Even an insufficient cached departure matters when a tourist asked for
        # that specific day: it is a separate open question, not a recommendation.
        cached_short = next((r for r in rows if r["date"] == p["start"] and r.get("cached")
                             and p.get("route", "").casefold() in (r["route"] + " " + r["title"]).casefold()
                             and too_few(r["seats"], p["people"])), None)
        if cached_short:
            p["unconfirmed_departure"] = cached_short
            reply += tr(t, " По сохранённым данным на ", " The last check on ") + cached_short["checked"]
            reply += tr(t, " мест на выбранную дату не хватало. Сотрудник может уточнить наличие.",
                        " showed too few places on the requested date. Staff can check availability.")
        return {"profile": p, "cards": cards, "reply": reply}

    def choose(t, previous=None, *, keep_existing=None):
        p = dict(t["profile"])
        p.pop("departure_conflict", None)
        key = t["text"].partition(":")[2]
        if previous is None:
            options = p.get("options", [])
            if p.get("combine"):
                options = [*options, *p.get("previous_options", [])]
            previous = next((r for r in options if r["key"] == key), None)
        if previous is None:
            return {"reply": tr(t, "Откройте актуальную подборку.", "Please open your latest shortlist.")}
        rows = current_departures(t)
        chosen_identity = _identity(previous)
        matches = [r for r in rows if _identity(r)[:3] == chosen_identity[:3]
                   and (not chosen_identity[3] or r.get("start_time") == chosen_identity[3])]
        current = matches[0] if len(matches) == 1 else None
        if current is None or too_few(current["seats"], p["people"]):
            cards = _matching(rows, p, t["cfg"]["itinerary"]["recommended_options"],t["cfg"]["itinerary"])
            if not cards and p.get('move_requested') and p.get('end') == p['start']:
                cards = _matching(rows,p | {'end': None, 'date_options': []},t['cfg']['itinerary']['recommended_options'],t['cfg']['itinerary'])
            questions.record_list(p, cards)
            p["unconfirmed_departure"] = current or previous
            reply = tr(t, "Выезд на ", "The departure on ") + previous["date"]
            if current is None and previous.get("source") in getattr(rows, "complete_sources", ()):
                reply += tr(t, " отсутствует в полученном расписании.", " is missing from the current timetable.")
            elif current is None:
                reply += tr(t, " сейчас подтвердить не удалось.", " could not be confirmed.")
            elif current.get("cached"):
                reply += tr(t, ". На момент проверки ", ". At the last check on ") + current["checked"]
                reply += tr(t, " мест на всю группу не хватало.", " there were too few places for your group.")
            else:
                reply += tr(t, " уже не вмещает всю группу.", " has too few places for your group.")
            reply += tr(t, " Можно уточнить у сотрудника.", " A member of staff can check.")
            if cards:
                reply += tr(t, " Вот другие подходящие даты.", " Here are other matching dates.")
            return {"profile": p, "cards": cards, "reply": reply}
        card = _option(current, p)
        selected = retained_departures(p)
        if p.get("combine"):
            if keep_existing is not None and previous["price"] == card["price"]:
                selected = [item for item in selected if _identity(item) != _identity(keep_existing)]
            conflict = itinerary.conflicts(card, selected, t["cfg"]["itinerary"])
            if conflict:
                return conflict_reply(t, p, card, conflict)
        if p.get("budget"):
            price_card(card, p, t["cfg"], {})
        if previous["price"] != card["price"]:
            options = p.get("options", [])
            if any(option["key"] == key for option in options):
                p["options"] = [card if option["key"] == key else option for option in options]
            else:
                questions.record_list(p, [card, *options])
            return {"profile": p, "cards": [card],
                    "reply": tr(t, "Цена изменилась: ", "The price has changed: ") + previous["price"] + " → " + card["price"]}
        p["chosen"] = card
        move_from = p.get("move_from")
        if p.get("combine"):
            p["selected_departures"] = [*selected, card]
            p.pop("move_from", None)
        p.pop("unconfirmed_departure", None)
        reply = tr(t, "Передаю выбранный выезд сотруднику. Бронь и итоговую стоимость подтвердит Виаполь.",
                   "I’m passing your chosen departure to a member of staff to confirm the booking and final price.")
        if p.get("move_requested"):
            reply += tr(t, " Исходная бронь сохраняется до подтверждения переноса сотрудником.",
                        " Your original booking remains in place until staff confirm the move.")
        if card.get("cached"):
            reply += tr(t, " Последняя проверка: ", " Last checked: ") + card["checked"] + "."
        if _exact_seats(card["seats"]) is None or card.get("cached"):
            reply += tr(t, " Актуальное точное число мест уточнит сотрудник.",
                        " Staff will verify the current exact number of places.")
        result = {"profile": p, "handoff": True, "reply": reply}
        if move_from:
            result["itinerary_move_from"] = move_from
        if p.get("move_requested"):
            result["handoff_request"] = tr(t,"Перенести оформленную бронь","Move the confirmed booking")
        return result

    def resolve(t):
        p = dict(t["profile"])
        pending = p.get("departure_conflict")
        if not pending:
            return {"reply": tr(t, "Откройте актуальную подборку.", "Please open your latest shortlist.")}
        requested, existing = pending["requested"], pending["existing"]
        text = t["text"].strip().casefold()
        if text.startswith("keep:"):
            actions = departure_conflict_actions(requested, existing)
            legacy = departure_conflict_actions(requested, existing, legacy_groups=p.get("party_sizes") or [p.get("people")])
            selected = next((card for card, action, old in zip((requested, existing), actions, legacy)
                             if text in (action["action"], old["action"])), None)
        else:
            selected = questions.selected_card(text, [requested, existing])

        def alternatives(profile, displaced):
            profile = profile | {"route": displaced["route"], "move_requested": False}
            profile.pop("departure_conflict", None)
            profile.pop("move_from", None)
            profile.pop("date_options", None)
            disputed_day, _ = itinerary.journey_dates(requested)
            next_day = (disputed_day + timedelta(days=1)).isoformat()
            profile["start"] = next_day
            if profile.get("end") and profile["end"] < next_day:
                profile.pop("end")
            return search(t | {"profile": profile})

        def keep_requested(profile):
            result = choose(t | {"profile": profile}, requested, keep_existing=existing)
            if result.get("handoff"):
                other = alternatives(result["profile"], existing)
                result["reply"] += "\n" + other["reply"]
                result["cards"] = other["cards"]
                for field in ("options", "previous_options"):
                    if field in other["profile"]:
                        result["profile"][field] = other["profile"][field]
            return result

        if pending.get("discard_requested") and selected is not None:
            original = p.get("selected_departures", [])
            p["selected_departures"] = [card for card in original if _identity(card) != _identity(requested)]
            if selected == existing:
                result = alternatives(p, requested)
                result["reply"] = (tr(t, "Оставляю эту поездку в маршруте: ", "Keeping this trip: ")
                                   + questions.card_name(existing) + "\n" + result["reply"])
                return result
            result = keep_requested(p)
            if not result.get("handoff"):
                result["profile"] = result.get("profile", p) | {
                    "selected_departures": original, "departure_conflict": pending,
                }
            return result
        if selected == requested:
            return keep_requested(p)
        if selected == existing:
            return alternatives(p, requested)
        return conflict_reply(t, p, requested, existing)

    graph=StateGraph(Turn)
    graph.add_node('understand',interpret)
    graph.add_edge(START,'understand')
    graph.add_node('program',lambda t:questions.question(db,t))
    graph.add_node('program_availability', lambda t: catalog_workflow.answer(
        t, approved_fragments, _call_model, _exact_seats, _option,
    ))
    graph.add_node('company',lambda t:questions.company(db,t))
    graph.add_node('clarify',clarify);graph.add_node('search',search);graph.add_node('choose',choose)
    graph.add_node('resolve',resolve)
    graph.add_node('model_clarification',model_clarification)
    graph.add_node('model_unavailable', unavailable_reply)
    graph.add_node('staff_question', staff_question)
    graph.add_node('staff',lambda t:{'handoff':True,'reply':tr(t,'Передаю вашу просьбу сотруднику Виаполя.','I’m passing your request to Viapol staff.')})
    graph.add_node('compare',lambda t:{'cards':t['profile']['options'],'reply':tr(t,'Сравните даты, маршруты, места и цены:','Compare routes, dates, places and prices:')})
    graph.add_conditional_edges('understand',lambda t: {'plan': 'clarify', 'clarify': 'model_clarification'}.get(t['intent'], t['intent']),
                                {k:k for k in ('clarify','choose','resolve','staff','compare','program','program_availability','company',
                                               'model_clarification','staff_question','model_unavailable')})
    final = 'public_reply' if on_reply is not None else END
    if on_reply is not None:
        graph.add_node(final, lambda t: stream_public_reply(t, on_reply))
        graph.add_edge(final, END)
    graph.add_conditional_edges('clarify',lambda t:'done' if t.get('reply') else 'search',{'done':final,'search':'search'})
    graph.add_conditional_edges('program',lambda t:'search' if t.get('continue_search') else 'done',
                                {'search':'clarify','done':END})
    for node in ('search','choose','resolve','staff','compare','program_availability','company','model_clarification','staff_question',
                 'model_unavailable'):
        graph.add_edge(node, final)
    return _PrivateGraph(graph.compile())
