import hashlib
import json
import logging
from time import monotonic
from datetime import datetime, timezone
import os
import re
from datetime import date
from typing import TypedDict

from langchain_openai import ChatOpenAI
from langgraph.graph import END, START, StateGraph

from langsmith import tracing_context

from . import catalog, privacy

ROUTES = {"несвиж": "Несвиж", "nesvizh": "Несвиж", "мир": "Мир", "mir": "Мир",
          "минск": "Минск", "minsk": "Минск", "сула": "Сула", "sula": "Сула",
          "брест": "Брест", "brest": "Брест", "гродно": "Гродно", "grodno": "Гродно"}
COUNTS = {"двое": 2, "двоих": 2, "трое": 3, "троих": 3, "четверо": 4, "четверых": 4,
          "пятеро": 5, "two": 2, "three": 3, "four": 4, "five": 5}
PHONE = re.compile(r'(?<!\w)\+\d[\d ()-]{7,}\d')
PEOPLE = re.compile(r'(?:нас|group of|there are|we are)\s+(\d+)\b|\b(\d+)\s*(?:чел|взросл|турист|people|adults|guests)', re.I)


class Turn(TypedDict, total=False):
    case_id: int
    text: str
    lang: str
    profile: dict
    cfg: dict
    intent: str
    reply: str
    cards: list
    chosen: dict
    handoff: bool
    primary_answer: bool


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


def _call_model(settings, role, instruction, content):
    connection = "primary" if role == "controller" else role
    target = settings["models"][connection]
    model = settings["models"][role]["name"]
    key = os.environ.get("VIAPOL_LLM_" + connection.upper() + "_KEY")
    timeout = "llm_privacy_controller_seconds" if role == "controller" else "llm_" + role + "_seconds"
    started = monotonic()
    if not model or not target["url"] or not key:
        _record(role, model, started, "unconfigured")
        return None
    try:
        with tracing_context(enabled=False):
            client = ChatOpenAI(model=model, base_url=target["url"], api_key=key,
                                timeout=settings["timeouts"][timeout], max_retries=0)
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


def consult_model(t, missing):
    settings = t["cfg"]
    if not settings["models"]["controller"]["name"] or not settings["models"]["primary"]["url"]:
        return None
    permitted = {"group size", "dates or flexible dates"}
    if not missing or not set(missing) <= permitted:
        return None
    # Construct all local fragments before the first network call. The graph
    # never serializes its state, original contact or raw source results.
    profile = t["profile"]
    remembered = {field: profile[field] for field in ("route", "start", "end", "people") if field in profile}
    fragments = [t["text"]]
    if remembered:
        fragments.append(json.dumps(remembered, ensure_ascii=False))
    started = monotonic()
    try:
        prepared = [privacy.prepare_fragment(text, t["lang"], t.get("case_id"),
                                              settings["privacy"], ROUTES) for text in fragments]
    except Exception:
        _record("local_privacy", "", started, "unavailable")
        return None
    check = ("Review this single fragment for unmasked sensitive data. Placeholders such as "
             "<ID: 1235>, <телефон> and <паспорт> are safe. Reply exactly SAFE or BLOCK.")
    for fragment in prepared:
        if _call_model(settings, "controller", check, fragment) != "SAFE":
            return None
    content = json.dumps({"language": t["lang"], "missing": missing, "fragments": prepared},
                         ensure_ascii=False)
    instruction = ("Ask about the specified missing trip parameters in the tourist's language. "
                   "Use only approved trip context. Do not quote personal data, invent prices, "
                   "availability or facts, or confirm bookings.")
    for role in ("primary", "fallback"):
        reply = _call_model(settings, role, instruction, content)
        if reply:
            return reply
    return None


def understand(t):
    text = t['text'].strip()
    low = text.casefold()
    p = dict(t['profile'])
    count=PEOPLE.search(low)
    if count:
        p['people']=int(count[1] or count[2])
    elif low.isdecimal() and p.get('awaiting_people'):
        p['people']=int(low)
    else:
        for word,n in COUNTS.items():
            if re.search(r'\b'+word+r'\b',low): p['people']=n
    phone=PHONE.search(text)
    if phone: p['phone']=phone[0].strip()
    routes=[dest for word,dest in ROUTES.items() if re.search(r'\b'+word,low)]
    if routes: p['route']=routes[0]
    days=re.findall(r'\b\d{4}-\d{2}-\d{2}\b',text)
    if days:
        try:
            p['start']=date.fromisoformat(days[0]).isoformat()
            p['end']=date.fromisoformat(days[-1]).isoformat()
        except ValueError: pass
    if re.search(r'ближайш|любые даты|any date|next available|flexible',low):
        p['start']=date.today().isoformat(); p.pop('end',None)
    if re.search(r'без предпочт|любой маршрут|any route|surprise me',low):
        p.pop('route',None)
    if 'параметр' in low or low=='/manual': p['manual']=True
    if low=='/ai': p['manual']=False
    intent='plan'
    if text.startswith('pick:'):
        intent='choose'
    elif re.search(r'позвон|перезвон|сотрудник|оператор|call me|staff|agent please|индивидуальн|private tour|брониров|резервир|book now',low):
        intent='staff'
    elif re.search(r'сравн|compare',low) and p.get('options'):
        intent='compare'
    return {'profile':p,'intent':intent}


def clarify(t):
    p=t['profile']
    required=[]
    if not p.get('people'): required.append('group size')
    if not p.get('start'): required.append('dates or flexible dates')
    if not required:
        return {}
    p['awaiting_people']=not p.get('people')
    prompts={'group size':tr(t,'Сколько человек поедет?','How many people are travelling?'),
             'dates or flexible dates':tr(t,'Какие даты вам удобны? Напишите дату в формате ГГГГ-ММ-ДД или «ближайшие».','Which dates work for you? Enter YYYY-MM-DD or “next available”.')}
    reply = None if p.get('manual') else consult_model(t, required)
    if not reply:
        reply = ' '.join(prompts[m] for m in required)
        reply += ' ' + tr(t, 'Можно продолжить подбор по параметрам или передать ваш вопрос сотруднику.',
                          'You can continue by choosing parameters or ask a member of staff to help.')
    return {'reply':reply,'profile':p}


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


def _option(row):
    # Callback data must stay compact; the published key alone may identify a
    # whole program. Keep the original fields for an exact recheck on selection.
    source_key, url, day, start_time = _identity(row)
    wire = json.dumps([source_key, url, day, start_time], ensure_ascii=False).encode()
    return {**row, "source_key": source_key, "key": hashlib.sha256(wire).hexdigest()[:32]}


def _matching(rows, profile, limit):
    earliest = max(profile["start"], date.today().isoformat())
    chosen = []
    titles = set()
    for row in sorted(rows, key=lambda r: (r["date"], r["title"], r["key"])):
        if row["date"] < earliest or (profile.get("end") and row["date"] > profile["end"]):
            continue
        route = profile.get("route", "").casefold()
        if route not in (row["route"] + " " + row["title"]).casefold():
            continue
        if too_few(row["seats"], profile["people"]) or row["title"] in titles:
            continue
        titles.add(row["title"])
        chosen.append(_option(row))
        if len(chosen) >= limit:
            break
    return chosen


def build_graph(db):
    def search(t):
        p = dict(t["profile"])
        rows = catalog.refresh(db, t["cfg"])
        cards = _matching(rows, p, t["cfg"]["itinerary"]["recommended_options"])
        p["options"] = cards
        if cards:
            reply = tr(t, "Вот подходящие выезды. Какой хотите обсудить?",
                       "Here are matching departures. Which one would you like to discuss?")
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

    def choose(t):
        p = dict(t["profile"])
        key = t["text"].partition(":")[2]
        previous = next((r for r in p.get("options", []) if r["key"] == key), None)
        if previous is None:
            return {"reply": tr(t, "Откройте актуальную подборку.", "Please open your latest shortlist.")}
        rows = catalog.refresh(db, t["cfg"])
        chosen_identity = _identity(previous)
        matches = [r for r in rows if _identity(r)[:3] == chosen_identity[:3]
                   and (not chosen_identity[3] or r.get("start_time") == chosen_identity[3])]
        current = matches[0] if len(matches) == 1 else None
        if current is None or too_few(current["seats"], p["people"]):
            cards = _matching(rows, p, t["cfg"]["itinerary"]["recommended_options"])
            p["options"] = cards
            p["unconfirmed_departure"] = current or previous
            reply = tr(t, "Выезд на ", "The departure on ") + previous["date"]
            if current is None:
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
        card = _option(current)
        if previous["price"] != card["price"]:
            p["options"] = [card if r["key"] == key else r for r in p["options"]]
            return {"profile": p, "cards": [card],
                    "reply": tr(t, "Цена изменилась: ", "The price has changed: ") + previous["price"] + " → " + card["price"]}
        p["chosen"] = card
        p.pop("unconfirmed_departure", None)
        reply = tr(t, "Передаю выбранный выезд сотруднику. Бронь и итоговую стоимость подтвердит Виаполь.",
                   "I’m passing your chosen departure to a member of staff to confirm the booking and final price.")
        if card.get("cached"):
            reply += tr(t, " Последняя проверка: ", " Last checked: ") + card["checked"] + "."
        if _exact_seats(card["seats"]) is None or card.get("cached"):
            reply += tr(t, " Актуальное точное число мест уточнит сотрудник.",
                        " Staff will verify the current exact number of places.")
        return {"profile": p, "handoff": True, "reply": reply}
    graph=StateGraph(Turn)
    graph.add_node('understand',understand);graph.add_edge(START,'understand')
    graph.add_node('clarify',clarify);graph.add_node('search',search);graph.add_node('choose',choose)
    graph.add_node('staff',lambda t:{'handoff':True,'reply':tr(t,'Передаю вашу просьбу сотруднику Виаполя.','I’m passing your request to Viapol staff.')})
    graph.add_node('compare',lambda t:{'cards':t['profile']['options'],'reply':tr(t,'Сравните даты, маршруты, места и цены:','Compare routes, dates, places and prices:')})
    graph.add_conditional_edges('understand',lambda t:'clarify' if t['intent']=='plan' else t['intent'],{k:k for k in ('clarify','choose','staff','compare')})
    graph.add_conditional_edges('clarify',lambda t:'done' if t.get('reply') else 'search',{'done':END,'search':'search'})
    for node in ('search','choose','staff','compare'):graph.add_edge(node,END)
    return _PrivateGraph(graph.compile())
