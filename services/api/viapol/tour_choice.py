"""Keep a reservation scoped to one tour. Only the API can open a conversation."""

import re

from psycopg.types.json import Jsonb

from . import clarifications

BOOK = re.compile(r"\b(?:заброни\w*|брони\w*|закаж\w*|заказат\w*|оформ\w*|зарезерв\w*|book|reserve|order)\b", re.IGNORECASE)
BOTH = re.compile(r"\b(?:(?:оба|обе|both)(?!\s+(?:мест|билет|seat|ticket))|(?:два|две|2|two)\s+(?:тур\w*|экскурси\w*|tours?|trips?))\b", re.IGNORECASE)
EXTRA = re.compile(r"\b(?:ещ[её]|тоже|также|дополнительно|второй|отдельно|also|another|too|as well|second|additionally)\b", re.IGNORECASE)
REPLACE = re.compile(r"замен|вместо|поменя|replace|instead|switch", re.IGNORECASE)
NEGATIVE = re.compile(r"\b(?:не|нет|передумал\w*|no|not|don['’]t|never)\b", re.IGNORECASE)
HERE = re.compile(r"\b(?:здесь|тут|этом (?:чате|диалоге)|остав\w*|here|keep|this chat)\b", re.IGNORECASE)
SECOND = re.compile(r"\b(?:друг\w*|втор\w*|ещ[её] (?:один|одну)|another|other|second)\s+(?:тур\w*|экскурси\w*|tour|trip)\b", re.IGNORECASE)
CONTACT = re.compile(r"\b(?:свяж\w*|соедин\w*|позов\w*|перезвон\w*|(?:talk|speak) to|contact staff)\b", re.IGNORECASE)
UNCERTAIN = re.compile(r"\?|\b(?:если|возможно|можно ли|думаю|может быть|maybe|if|might|possibly)\b", re.IGNORECASE)
NAME = re.compile(r"(?!.*\d{5})[^\W\d_][\w '’«»()–—-]{0,99}")
ASK = ("Ask which single tour to keep in this conversation and whether to replace the previous "
       "choice or open a separate conversation for the other tour. Do not use booking terms. "
       "Ask only about the remaining ambiguity if one tour is already fixed.")


def card_name(card):
    return card.get("route") or card.get("title")


def names(profile, aliases):
    known = [profile.get("route"), card_name(profile.get("chosen", {})),
             *profile.get("tour_choice", {}).get("names", [])]
    for key in ("options", "previous_options"):
        known.extend(card_name(card) for card in profile.get(key, []))
    return aliases | {s.casefold(): s for s in known if s and NAME.fullmatch(s) and s.casefold() not in aliases}


def mentioned(text, known):
    # Longest match wins for a single itinerary whose title includes two towns.
    pattern = "|".join(map(re.escape, sorted(known, key=len, reverse=True)))
    # Case folding both inputs avoids Unicode re.IGNORECASE matching a key that does not exist.
    return list(dict.fromkeys(known[m.group()] for m in re.finditer(
        rf"(?<!\w)(?:{pattern})(?!\w)", text.casefold())))


def label(name, lang, aliases):
    if lang == "en":
        return next((k.title() for k, v in aliases.items() if v == name and k.isascii()), name)
    return name


def resolve(turn, result, aliases):
    """Validate suggestions against the actual utterance and the last explicit choice."""
    text, old = turn["text"], turn["profile"]
    prior = old.get("tour_choice", {})
    known = names(old, aliases)
    proposal = result.pop("tour_choice", None)
    if proposal:
        for value in (proposal.here, proposal.other, *proposal.tours):
            if value and NAME.fullmatch(value) and value.casefold() in text.casefold():
                known.setdefault(value.casefold(), value)
    refs = mentioned(text, known)
    chosen = card_name(old.get("chosen", {})) or card_name((turn.get("booking") or {}).get("departure", {}))
    fixed = chosen or prior.get("here")
    pending = prior.get("pending", False)
    booking = bool(BOOK.search(text))
    extra = EXTRA.search(text)
    replace = REPLACE.search(text)
    multiple = booking and (BOTH.search(text) or len(refs) > 1)
    if CONTACT.search(text) and result["intent"] == "staff":
        return result
    conflict = fixed and refs and fixed not in refs
    explicit = booking or pending or replace or (extra and (fixed or old.get("route"))) or HERE.search(text)
    needs_choice = (multiple or (booking and extra and (fixed or old.get("route")))
                    or (pending and (refs or booking)) or (replace and refs and fixed) or (booking and conflict))
    if not needs_choice and not (explicit and proposal):
        return result
    if result["intent"] in {"compare", "program", "program_availability"} and (not booking or UNCERTAIN.search(text)):
        return result
    action = proposal.action if proposal else None
    options = list(dict.fromkeys(s for s in [fixed, *prior.get("names", []), *refs] if s))
    if len(options) < 2:
        cards = [card_name(c) for k in ("options", "previous_options") for c in old.get(k, [])]
        options = list(dict.fromkeys([*options, *(s for s in cards if s in known.values())]))
    here = fixed
    other = None
    # A model suggestion alone never authorizes a new dialogue or a replacement.
    if not (NEGATIVE.search(text) or UNCERTAIN.search(text)) and (not multiple or pending or fixed):
        if extra and (booking or (action == "additional" and (pending or fixed or old.get("route")))):
            here = fixed or (old.get("route") if not pending else None)
            if HERE.search(text) and proposal and proposal.here:
                candidate = known.get(proposal.here.casefold())
                if candidate in refs and (not fixed or fixed == candidate):
                    here = candidate
            remaining = [s for s in refs or options if s != here]
            if not refs and not (SECOND.search(text) and prior.get("names")):
                remaining = []
            if here and len(remaining) == 1 and not replace:
                other = remaining[0]
        elif (replace and len(refs) == 2 and fixed in refs and not chosen
              and action == "replace" and proposal.here
              and known.get(proposal.here.casefold()) == next(s for s in refs if s != fixed)):
            here = known[proposal.here.casefold()]
            action = "selected"
        elif (len(refs) == 1 and (pending or replace or (action == "keep" and HERE.search(text)))
              and (not fixed or refs[0] == fixed or replace) and not (multiple or (chosen and chosen != refs[0]))):
            here = refs[0]
            action = "selected"
    choice = {"names": options, "pending": not other and action != "selected"}
    if here:
        choice["here"] = here
        if here not in options:
            options.append(here)
    profile = dict(old, tour_choice=choice)
    if not choice["pending"]:
        profile.pop("pending_clarification", None)
        if profile.get("route") != here:
            for field in ("fare_change", "program_question", "comparison_question", "agreed_fare_change"):
                profile.pop(field, None)
        for key in ("options", "previous_options"):
            if key in profile:
                profile[key] = [card for card in profile[key] if matches(card, here, aliases)]
        profile["route"] = here
    return {"profile": profile, "intent": "tour_choice", "additional_tour": other,
            "clarification": result.get("clarification"), "tasks": []}


def matches(card, name, aliases):
    return any(title and (name == title or name in mentioned(title, aliases))
               for title in (card.get("route"), card.get("title")))


def respond(turn):
    from .dialogue import ROUTES, tr

    choice = turn["profile"]["tour_choice"]
    if choice["pending"]:
        proposal = turn.get("clarification")
        if proposal and not clarifications.acceptable(turn, proposal):
            turn = turn | {"clarification": None}
        return clarifications.ask(turn, ASK, evidence=", ".join(choice["names"]))
    name = label(choice["here"], turn["lang"], ROUTES)
    reply = tr(turn, f"В этом диалоге продолжаем с туром «{name}».", f"We’ll continue with {name} here.")
    if turn.get("additional_tour"):
        return {"reply": reply}
    if turn.get("booking_confirmed") or turn["profile"].get("chosen"):
        return {"reply": reply + tr(turn, " Чтобы изменить переданную заявку, свяжитесь с сотрудником.",
                                    " Contact staff to change a submitted request.")}
    return {"reply": reply + tr(turn, " Укажите удобный выезд или нажмите «Хочу поехать» на его карточке.",
                                " Tell me which departure suits you or choose it on the tour card.")}


def excerpt(body, known, target):
    # Published comparisons separate programs with a blank line. Keep the
    # entire block (including the date, price and meals) under its heading.
    kept = []
    for block in re.split(r"\n\s*\n", body):
        refs = mentioned(block, known)
        if refs == [target]:
            kept.append(block)
        elif target in refs:
            parts = re.split(r"(?<=[.!?;])\s+|\n+|,\s+(?=а |but )", block)
            kept.extend(part.strip() for part in parts if mentioned(part, known) == [target])
    return "\n\n".join(kept)


def copy_history(db, case, cfg, child, target, until, known):
    from . import routing

    kind = "telegram" if case["origin_channel"] == "telegram" else "web"
    scope, params = routing.message_scope_filter(kind, case["origin_identity"], cfg)
    rows = db.execute(f"""
        SELECT m.id,m.author,m.body,m.created_at FROM messages m
        WHERE m.case_id=%s AND m.public AND m.id<=%s AND {scope}
        AND NOT EXISTS (SELECT 1 FROM combined_reply_scope s WHERE s.message_id=m.id)
        ORDER BY m.id
    """, (case["id"], until, *params))
    topic = None
    for row in rows:
        if row["author"] == "system" or row["body"].startswith(("/", "pick:", "keep:", "staff-question:")):
            continue
        body = routing.visible_message(row, case["lang"])["body"]
        refs = mentioned(body, known)
        if refs:
            topic = refs[0] if len(refs) == 1 else None
        if row["author"] == "tourist" and (BOOK.search(body) or HERE.search(body)):
            if not refs and row["id"] == until:
                topic = target
            elif not refs:
                topic = None
        if len(refs) > 1:
            body = excerpt(body, known, target)
        elif topic != target:
            continue
        if body:
            db.execute("""INSERT INTO messages(case_id,author,body,public,created_at)
                          VALUES (%s,%s,%s,true,%s)""", (child, row["author"], body, row["created_at"]))


def remember(profile, turn):
    from .case_context import Preferences

    route = profile.get("route")
    if route and turn.get("intent") in {"plan", "program", "program_availability"}:
        fields = {k: profile[k] for k in Preferences.__annotations__ if k in profile and k != "reference_price"}
        profile.setdefault("_tour_preferences", {})[route] = fields


def publish(db, cfg, case, turn, message_id):
    """Called inside update_case_context, after authorisation and version checks."""
    from . import dialogue, routing

    remember(turn["profile"], turn)
    target = turn.get("additional_tour")
    if not target:
        return
    profile = turn["profile"]
    choice = profile["tour_choice"]
    if (not NAME.fullmatch(target) or target == choice["here"] or target not in choice["names"]
            or choice["pending"] or not message_id or turn.get("handoff")):
        raise ValueError("Invalid additional tour")
    children = profile.setdefault("_tour_children", {})
    child = children.get(target)
    identity, channel = case["origin_identity"], case["origin_channel"]
    authorized = routing.channel_case_authorizer(db, channel, identity, cfg)
    if not child or not authorized(child):
        initial = profile.get("_tour_preferences", {}).get(target, {}) | {
            "route": target, "tour_choice": {"here": target, "names": [target], "pending": False},
        }
        child = db.execute("""INSERT INTO cases(lang,origin_channel,origin_identity,state)
                            VALUES (%s,%s,%s,%s) RETURNING id""",
                           (case["lang"], channel, identity, Jsonb(initial))).fetchone()["id"]
        if channel != "telegram":
            db.execute("INSERT INTO memberships VALUES ('web',%s,%s)", (identity, child))
        copy_history(db, case, cfg, child, target, message_id, names(profile, dialogue.ROUTES))
        children[target] = child
    title = f"{label(target, case['lang'], dialogue.ROUTES)} · №{child}"
    turn["reply"] += dialogue.tr(turn if "lang" in turn else case,
        f" Второй тур можно заказать в диалоге «{title}». В одном диалоге можно заказать только один тур, "
        "чтобы я правильно понял ваши пожелания и не перепутал выезды.",
        f" You can book your second tour in “{title}”. Each conversation is for one tour only "
        "so I can keep your preferences and departures separate.")
    turn["actions"] = [{"text": title, "action": f"/switch {child}"}]
