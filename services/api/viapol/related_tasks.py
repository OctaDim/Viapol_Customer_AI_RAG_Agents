"""Resolve comparisons and departure-specific evidence on the dialogue agenda."""

from . import (
    catalog,
    clarifications,
    company_facts,
    competitors,
    knowledge,
    programs,
    questions,
)


def external_link(turn):
    for url in questions.references(turn["text"]):
        if not programs.program_url(url):
            return url
    return None


def bind(turn, tool, args, after=()):
    flow = turn["agenda"]
    for proposal in turn.get("tasks", ()):
        if proposal.id in flow.tasks or proposal.tool != tool or not proposal.arguments.items() <= args.items():
            continue
        if not set(proposal.depends_on) <= flow.tasks.keys():
            continue
        task = proposal.model_copy(update={"arguments": args, "depends_on": list(dict.fromkeys([
            *after, *proposal.depends_on,
        ]))})
        flow.tasks[task.id] = task
        return task
    return flow.add(tool, args, after)


def request_details(turn, cards, after=()):
    flow = turn["agenda"]
    state = flow.evidence
    for card in cards:
        url = programs.program_url(card["url"])
        if url and url not in state["programs"]:
            state["programs"][url] = bind(turn, "read_program", {"url": url}, after).id


def request_knowledge(turn, card, after=()):
    flow = turn["agenda"]
    topic = next((task.arguments.get("question") for task in turn.get("tasks", [])
                  if task.tool == "search_knowledge"), None)
    if (topic and card.get("date") and card.get("route") and turn["cfg"].get("knowledge_base")
            and knowledge.source_policy(turn["cfg"])
            and not card.get("cached") and "lookup_card" not in flow.evidence):
        flow.evidence["lookup_card"] = card
        bind(turn, "search_knowledge", {"question": topic}, after)


def prepare(turn):
    flow = turn["agenda"]
    profile = turn["profile"]
    link = external_link(turn)
    chosen = profile.get("chosen")
    flow.tasks.clear()
    state = flow.evidence
    state.update(related=True, programs={}, facts=[], cards=[], offer=None)
    if link and turn["intent"] == "compare":
        bind(turn, "read_comparison", {"url": link})
    if turn["intent"] == "compare" and profile.get("start") and (
        link or (not turn.get("referenced_cards") and any(t.tool == "read_catalog" for t in turn.get("tasks", [])))
    ):
        catalog.phase("searching")
        args = {k: profile[k] for k in ("start", "end") if profile.get(k)}
        bind(turn, "read_catalog", args)
    else:
        if turn["intent"] == "compare":
            cards = questions.comparison_cards(turn, bool(link))
            state["cards"] = cards
            request_details(turn, cards)
        if (chosen and not questions.ORDINAL.search(turn["text"])
                and (not turn.get("referenced_cards") or any(
                    questions.choice_key(card) == questions.choice_key(chosen) for card in state["cards"]))):
            request_knowledge(turn, chosen)
    bind(turn, "read_facts", {})
    return {"agenda": flow}


def execute(turn, task):
    if task.tool == "read_comparison":
        return competitors.read(task.arguments["url"], turn["cfg"])
    if task.tool == "read_facts":
        return company_facts.read(turn)
    if task.tool == "search_knowledge":
        state = turn["agenda"].evidence
        cfg = turn["cfg"]
        case = {"state": {"chosen": state["lookup_card"]}, "lang": turn["lang"]}
        pending = knowledge.begin(cfg, case, task.arguments["question"], turn=turn)
        if pending and (state.get("resolved") or state.get("question") and not knowledge.same_departure(
            turn["profile"].get("chosen") or {}, pending[0]
        )):
            pending[0]["_from_options"] = True
        return pending, knowledge.read_initial(cfg, pending)
    raise ValueError("Unexpected supplemental task")


def evaluate(turn, key, value):
    from .dialogue import _exact_seats, _matching

    flow = turn["agenda"]
    state = flow.evidence
    task = flow.tasks[key]
    if task.tool == "read_catalog":
        profile = turn["profile"]
        rows = [row.model_dump() for row in value.rows]
        flow.sources[key] = list(dict.fromkeys((r.source, r.checked) for r in value.rows))
        candidates = _matching(rows, profile | {"people": profile.get("people", 1)}, len(rows))
        cards = [card for card in candidates if not card["cached"] and
                 (_exact_seats(card["seats"]) or 0) >= profile.get("people", 1)]
        state["cards"] = cards
        state["resolved"] = True
        if len(cards) == 1:
            request_knowledge(turn, cards[0], [key])
            request_details(turn, cards, [key])
        elif cards and turn.get("intent") == "compare":
            limit = min(3, turn["cfg"]["itinerary"]["recommended_options"])
            state["cards"] = cards[:limit]
            request_details(turn, state["cards"], [key])
        elif cards:
            flow.missing.append("departure")
        else:
            state["last_check"] = max((c["checked"] for c in candidates if c["cached"]), default=None)
    elif task.tool == "read_program" and value:
        flow.sources[key] = [(value.source, value.checked_at)]
    elif task.tool == "read_comparison":
        state["offer"] = value
        if value:
            flow.sources[key] = [(value["source"], value["checked_at"])]
    elif task.tool == "read_facts":
        state["facts"] = value
    elif task.tool == "search_knowledge":
        state["knowledge"] = value
    flow.decide()
    if flow.next_step == "answer":
        flow.next_step = "combine"
    return {"agenda": flow}


def program_details(flow):
    return {
        url: program.data.model_dump() | {
            "cached": program.cached, "checked_at": program.checked_at, "source": program.source}
        for url, key in flow.evidence["programs"].items()
        if (program := flow.completed.get(key)) and program.source == url
    }


def combine(turn):
    from .dialogue import tr

    flow = turn["agenda"]
    state = flow.evidence
    cards = state["cards"]
    if flow.missing:
        choices = [questions.card_name(c) for c in cards]
        return clarifications.ask(turn, "Resolve the departure before looking up meeting details",
                                  evidence=" / ".join(choices[:6]))
    result = {"fact_candidates": state["facts"]}
    if turn["intent"] == "company":
        return result | {"company_reply": True, "reply": tr(turn,
            "Могу сравнить опубликованные программы и даты поездок.",
            "I can compare published programs and departure dates.")}
    details = program_details(flow)
    offer = state["offer"]
    reply, result["reply_source"] = questions.render_comparison(turn, cards, offer, details)
    if external_link(turn) and not offer:
        reply += tr(turn, "\nНе удалось проверить предложение по ссылке.", "\nI could not verify the linked offer.")
    if cards and turn["intent"] == "compare":
        profile = dict(turn["profile"])
        questions.remember_discussion(profile, cards)
        result["profile"] = profile
    if state.get("resolved"):
        profile = dict(result.get("profile", turn["profile"]))
        questions.record_list(profile, cards)
        result.update(profile=profile, cards=cards, card_evidence=details)
        if len(cards) == 1:
            card = cards[0]
            reply += tr(turn, f'\nНа {card["date"]} свободных мест — {card["seats"]}.',
                        f'\nAvailable places on {card["date"]} — {card["seats"]}.')
            meal = questions.official_meal(details.get(programs.program_url(card["url"]), {}))
            if meal:
                result["answer_basis"] = {"published_meal": meal}
        elif not cards:
            reply += tr(turn, "\nНаличие мест не подтверждено.", "\nAvailability is unconfirmed.")
            if stamp := state.get("last_check"):
                reply += tr(turn, " Последняя проверка — ", " Last checked on ") + stamp
    if (state.get("resolved") and len(cards) > 1
            and any(task.tool == "search_knowledge" for task in turn.get("tasks", []))
            and knowledge.source_policy(turn["cfg"])):
        choices = " / ".join(questions.card_name(card) for card in cards)
        follow_up = clarifications.ask(
            turn | {"profile": result["profile"]},
            "Ask which departure to check for the additional details only. The comparison is complete.",
            evidence=choices, prefix=reply + "\n\n")
        return result | follow_up | {"completed_parts": ["compare"]}
    lookup = state.get("knowledge")
    if "lookup_card" in state and (not lookup or not lookup[1][0]):
        reply += tr(turn, "\nДополнительные условия пока не подтверждены.",
                    "\nAdditional details have not been confirmed yet.")
    return result | {"reply": reply}
