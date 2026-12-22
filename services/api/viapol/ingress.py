"""Durable Telegram intake; network work never holds the conversation lock."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import UTC, datetime
from threading import Event, Thread, Timer
from uuid import uuid4

from psycopg.types.json import Jsonb
from viapol_mcp.timing import measure

from . import (
    case_context,
    catalog,
    catalog_progress,
    diagnostics,
    dialogue,
    failure_cycles,
    handoff_mcp,
    knowledge,
    preferences,
    reply_stream,
    routing,
    source_mcp,
    store,
    tourist_wait,
    turn_limits,
    unfinished,
)

SEARCH_FIELDS = ("route", "start", "end", "date_options", "people", "party_sizes",
                 "adults", "children", "budget", "duration_days", "interests", "priority", "accommodation",
                 "departure_city", "special_conditions", "earliest_departure")
PUBLISHED_LISTS = ("options", "previous_options")


def fields(update):
    callback = update.get("callback_query") or {}
    message = callback.get("message") or update.get("message") or {}
    chat = message.get("chat") or {}
    sender = callback.get("from") or message.get("from") or {}
    text = (callback.get("data") or message.get("text") or "").strip()
    private = chat.get("type") == "private" and sender.get("id") == chat.get("id")
    return callback, message, chat, sender, text if private else ""


def accept(db, bot, update):
    update = {key: value for key, value in update.items() if key not in {
        "diagnostics", "dialogue_limits", "dialogue_usage", "dialogue_deadline", "dialogue_data_deadline",
        "work", "preference_acknowledged", "context_stage", "context_command", "staff_handoff", "departure_proof", "deferred_search",
    }}
    seq = str(update["update_id"])
    _, message, chat, _, _ = fields(update)
    stream = str(chat.get("id", seq))
    if bot == "staff":
        stream += ":" + str(message.get("message_thread_id", ""))
    # Serialize acceptance within this chat, including creation of its first case.
    db.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", (bot + ":" + stream,))
    topic = None
    if bot == "staff" and message.get("message_thread_id") is not None:
        topic = db.execute("""
            SELECT c.id FROM topics t JOIN cases c ON c.id=t.case_id
            WHERE t.staff_id=%s AND t.thread=%s FOR KEY SHARE OF c
        """, (chat.get("id"), message["message_thread_id"])).fetchone()
    new = db.execute("""
        INSERT INTO inbox(bot,seq,event,stream_key,case_id) VALUES(%s,%s,%s,%s,%s)
        ON CONFLICT DO NOTHING RETURNING seq
    """, (bot, seq, Jsonb(update), stream, topic["id"] if topic else None)).fetchone()
    if new and bot == "public":
        # A previously accepted channel command can still change the active case.
        unbound = db.execute("""
            SELECT 1 FROM inbox WHERE bot='public' AND stream_key=%s
               AND seq!=%s AND case_id IS NULL AND NOT done LIMIT 1
        """, (stream, seq)).fetchone()
        if not unbound:
            bind_tourist_turn(db, seq, update, stream)
    return bool(new)


def bind_tourist_turn(db, seq, update, stream):
    callback, message, chat, sender, text = fields(update)
    text = routing.public_menu_text(text)
    if not text or routing.public_navigation(text):
        return
    lang = "en" if sender.get("language_code", "").startswith("en") else "ru"
    case = store.channel_case(db, "telegram", str(chat["id"]), lang)
    if callback:
        routing.queue(db, "public", chat["id"], "answerCallbackQuery", {"callback_query_id":callback["id"]})
    timestamp = message.get("date") if not callback else None
    posted_at = datetime.fromtimestamp(timestamp, UTC) if timestamp else None
    bind_turn(db, case, "public", seq, text, posted_at=posted_at)

    reference = (message.get("reply_to_message") or {}).get("message_id")
    if type(reference) is int and 0 < reference < 2**63:
        published = db.execute("""
            SELECT args->'published_card' AS card FROM outbox
            WHERE bot='public' AND target=%s AND case_id=%s AND telegram_message_id=%s
                AND status='sent' AND args ? 'published_card'
        """, (chat["id"], case["id"], reference)).fetchone()
        if published:
            db.execute("""
                UPDATE inbox SET event=jsonb_set(event,'{program_card}',%s) WHERE bot='public' AND seq=%s
            """, (Jsonb(published["card"]), seq))


def accept_web(db, case, text, lang, program_context, mode=None, *, operation=None, identity=None):
    seq = str(db.execute("SELECT nextval('web_event_sequence') AS id").fetchone()["id"])
    event = {"lang": lang, "mode": mode}
    if operation is not None:
        event["operation"] = str(operation)
    if identity is not None:
        event["identity"] = identity
    if program_context:
        event["program_context"] = program_context
    db.execute("INSERT INTO inbox(bot,seq,event,stream_key) VALUES ('web',%s,%s,%s)",
               (seq, Jsonb(event), str(case["id"])))
    bind_turn(db, case, "web", seq, text)


def bind_turn(db, case, bot, seq, text, *, posted_at=None):
    if routing.language_control(db, case, text, bot):
        db.execute("""UPDATE inbox SET done=true,case_id=%s,attempt_id=NULL,attempt_until=NULL
                      WHERE bot=%s AND seq=%s""", (case["id"], bot, seq))
        return
    posted_at = posted_at or datetime.now(UTC)
    message_id = store.message(db, case["id"], "tourist", routing.tourist_turn_text(text, case["lang"]))
    part = {"text": text, "posted_at": posted_at.isoformat(), "message_id": message_id}
    tourist_wait.accepted(db, case["id"], queued=True)
    db.execute("""
        UPDATE inbox SET case_id=%s,work_text=%s,turn_parts=%s,phase='queued',created_at=clock_timestamp(),event=event || jsonb_build_object('public_input_id',%s::bigint)
        WHERE bot=%s AND seq=%s
    """, (case["id"], text, Jsonb([part]), message_id, bot, seq))
    unfinished.save(db, {"bot": bot, "seq": seq}, unfinished.initial(case, message_id))
    if bot == "public":
        catalog_progress.wait_in_queue(db, case, seq)
    if source_mcp.enabled() or bot == "public" or case["mode"] != "ai" or text.startswith(("/", "pick:")):
        return
    # Only fold explicit trip constraints. Independent questions retain their own turn.
    probe = dialogue.understand({"text": text, "profile": {}, "posted_at": posted_at})
    facts = {key: value for key, value in probe["profile"].items()
             if key in ("people", "party_sizes", "route", "start", "end")}
    if sizes := dialogue.group_choices(text.casefold(), case["state"].get("people")):
        facts.update(people=sizes[0], party_sizes=sizes)
    if not facts or probe["intent"] != "plan" or "?" in text:
        return
    previous = db.execute("""
        SELECT * FROM inbox
        WHERE case_id=%s AND bot='web' AND NOT done AND (bot,seq)!=(%s,%s)
        ORDER BY created_at DESC,seq::numeric DESC LIMIT 1
    """, (case["id"], bot, seq)).fetchone()
    if previous and previous["failed"]:
        return
    if previous and previous["work_text"]:
        origin = dialogue.understand({"text":previous["work_text"], "profile":{}})
        if origin["intent"] != "plan" or "?" in previous["work_text"]:
            return
        # Keep one original history entry per message. Local extraction applies
        # corrections in arrival order; replacing text via concatenation could
        # make a regex select the original number instead of the corrected one.
        event = db.execute("SELECT event FROM inbox WHERE bot=%s AND seq=%s", (bot, seq)).fetchone()["event"]
        request = {key: event.get(key) for key in ("operation", "identity")}
        request["public_input_id"] = message_id
        db.execute("""
            UPDATE inbox SET turn_parts=%s,attempt_id=NULL,attempt_until=NULL,
                   next_attempt=NULL,attempts=0,phase='queued',event=event || %s
            WHERE bot=%s AND seq=%s AND NOT failed
        """, (Jsonb([*(previous["turn_parts"] or [previous["work_text"]]),part]),
              Jsonb(request),previous["bot"],previous["seq"]))
        finish_progress(db, previous)
        db.execute("UPDATE inbox SET done=true WHERE bot=%s AND seq=%s", (bot,seq))
    elif not case["state"].get("options"):
        return
    db.execute("UPDATE cases SET selection_version=selection_version+1 WHERE id=%s", (case["id"],))
    if facts.get("party_sizes") and len(facts["party_sizes"]) > 1:
        first, second = facts["party_sizes"]
        note = (f"I'll check places for both {first} and {second} people." if case["lang"] == "en"
                else f"Проверю, есть ли места для обоих составов: {first} и {second} человек.")
    elif case["lang"] == "en":
        note = (f"I've updated the group to {facts['people']}. I'll check departures for everyone."
                if "people" in facts else "I've updated your preferences. I'll check matching departures.")
    else:
        note = (f"Учёл изменение: вас {facts['people']}. Проверю места для всей группы."
                if "people" in facts else "Учёл новые пожелания. Перепроверю подходящие выезды.")
    routing.public(db,case,"ai",note)


def claim(bot, *, stream=None, case_id=None, retry_key=None):
    with store.connect() as db:
        cfg = store.config(db)["telegram_ingress"]
        # A targeted wake-up must observe a concurrent writer committing this
        # same input (e.g. a duplicate manual restart). A global sweeper can
        # skip it and make progress on an independent stream.
        lock_clause = "FOR UPDATE OF i" if stream is not None or case_id is not None else "FOR UPDATE OF i SKIP LOCKED"
        while True:
            row = db.execute("""
                SELECT i.* FROM inbox i
                WHERE ((%s::text IS NULL AND i.bot IN ('web','public')) OR i.bot=%s)
                  AND NOT i.done AND NOT i.failed
                  AND (%s::text IS NULL OR (i.seq=%s AND i.attempts=%s AND i.next_attempt=%s))
                  AND (%s::text IS NULL OR stream_key=%s)
                  AND (%s::bigint IS NULL OR case_id=%s)
                  AND (attempt_until IS NULL OR attempt_until<=now())
                  AND (next_attempt IS NULL OR next_attempt<=now())
                  AND NOT EXISTS (
                    SELECT FROM inbox p WHERE NOT p.done AND (
                        (p.bot=i.bot AND p.stream_key=i.stream_key)
                        OR (p.bot IN ('public','web') AND i.bot IN ('public','web') AND p.case_id=i.case_id)
                    ) AND (p.created_at,p.seq::numeric,p.bot)<(i.created_at,i.seq::numeric,i.bot))
                ORDER BY i.created_at,i.seq::numeric LIMIT 1
            """ + lock_clause, (bot, bot, retry_key[0] if retry_key else None,
                                   *(retry_key or (None, None, None)), stream, stream, case_id, case_id)).fetchone()
            if row is None:
                return None
            if row["attempts"] < cfg["max_processing_attempts"]:
                break
            # A process may crash on its final permitted attempt without being
            # able to call fail(). Expiry must consume that attempt as well.
            record_failure(db, row, store.config(db), exhausted=True)
        unfinished.transition(db, row, "running")
        diagnostics.begin(db, row)
        attempt = uuid4()
        reply_stream.finish(db, row)
        phase = catalog_progress.claim_phase(db, row, attempt)
        db.execute("""UPDATE inbox SET attempt_id=%s,attempt_until=now()+%s*interval '1 second',
                   attempts=attempts+1,phase=%s WHERE bot=%s AND seq=%s""",
                   (attempt,cfg["attempt_lease_seconds"],phase,row["bot"],row["seq"]))
        row.update(attempt_id=attempt, heartbeat=cfg["attempt_heartbeat_seconds"],
                   duration=cfg["attempt_lease_seconds"])
        return row


@contextmanager
def heartbeat(item):
    stop = Event()

    def renew():
        while not stop.wait(item["heartbeat"]):
            try:
                with store.connect() as db:
                    result=db.execute("""UPDATE inbox SET attempt_until=now()+%s*interval '1 second'
                        WHERE bot=%s AND seq=%s AND attempt_id=%s AND NOT done AND attempt_until>now()""",
                        (item["duration"], item["bot"],item["seq"],item["attempt_id"]))
                    if not result.rowcount:
                        return
            except Exception:  # noqa: BLE001 - never expose connection details from a background thread
                # The final transaction rechecks the lease on database time.
                return
    thread=Thread(target=renew,daemon=True)
    thread.start()
    try:
        yield
    finally:
        stop.set()
        thread.join()


def held(db,item):
    return db.execute("""SELECT * FROM inbox WHERE bot=%s AND seq=%s AND attempt_id=%s
                      AND NOT done AND attempt_until>now() FOR UPDATE""",
                      (item["bot"],item["seq"],item["attempt_id"])).fetchone()


def finish_progress(db, item):
    catalog_progress.finish(db, item)
    reply_stream.finish(db, item)


def complete(db,item):
    failure_cycles.succeeded(db,item["bot"],item["seq"])
    db.execute("""UPDATE inbox SET done=true,attempt_id=NULL,attempt_until=NULL,next_attempt=NULL,
                      event=CASE WHEN bot='staff' THEN '{}'::jsonb ELSE event END
                  WHERE bot=%s AND seq=%s AND attempt_id=%s""",
               (item["bot"],item["seq"],item["attempt_id"]))
    finish_progress(db, item)


def turn_parts(item):
    parts = item["turn_parts"] or [item["work_text"]]
    for index, part in enumerate(parts):
        latest_id = item["event"].get("public_input_id") if index == len(parts) - 1 else None
        if isinstance(part, str):
            # Older queued turns recorded only the text of each part.
            yield part, item["created_at"], latest_id
        else:
            yield part["text"], datetime.fromisoformat(part["posted_at"]), part.get("message_id", latest_id)


def assistant_free_form(case, item):
    text = item["work_text"]
    if text is None or text.startswith(("pick:", "keep:", "inspect:", "staff-question:")):
        return False
    if text.startswith("/") and not (text.lower().startswith(("/ru", "/en")) and not routing.language_hint(text)):
        return False
    if item["event"].get("callback_query"):
        return False
    if source_mcp.enabled():
        return item["event"].get("mode") != "manual"
    return item["bot"] == "public" and not case["state"].get("manual")


def preferences_changed(before, after):
    return (any(before.get(key) != after.get(key) for key in SEARCH_FIELDS)
            or preferences.active_requirements(preferences.conditions(before))
            != preferences.active_requirements(preferences.conditions(after)))


def increase_selection_version(db, case):
    case["selection_version"] = db.execute("""
        UPDATE cases SET selection_version=selection_version+1 WHERE id=%s RETURNING selection_version
    """, (case["id"],)).fetchone()["selection_version"]


def authorized_turn(db, case, item):
    return handoff_mcp.authorize(db, case, item) and bool(db.execute(
        f"SELECT 1 FROM cases c WHERE c.id=%s AND ({case_context.CASE_NOT_EXPIRED})",
        (case["id"], *case_context.retention_parameters(store.config(db))),
    ).fetchone())


def acknowledge_preferences(case, context, item, provisional, result):
    before, after = context["state"], result["profile"]
    acknowledge = (result["intent"] in ("plan", "program_availability") and result.get("same_search") is not False
                   and (before.get("options") or provisional) and preferences_changed(before, after))
    with store.connect() as db:
        current = db.execute("SELECT * FROM cases WHERE id=%s FOR UPDATE", (case["id"],)).fetchone()
        saved = held(db, item) if current else None
        if (not saved or saved["event"].get("preference_acknowledged")
                or current["mode"] == "human" or current["assignment_version"] != case["assignment_version"]
                or current["selection_version"] != case["selection_version"]
                or current["state"] != case["state"]):
            return
        if source_mcp.enabled() and not authorized_turn(db, current, saved):
            return
        values = case_context.project(after).model_dump(mode="json")["preferences"]
        changed = [key for key in case_context.Preferences.__annotations__ if before.get(key) != values.get(key)]
        if not acknowledge:
            unfinished.start(db, current, saved, result, changed)
            return
        t = {"lang": after.get("communication_lang", case["lang"])}
        sizes = after.get("party_sizes")
        if sizes and sizes != before.get("party_sizes"):
            counts = ", ".join(str(size) for size in sizes)
            note = dialogue.tr(t, f"Проверю места для составов группы: {counts}.",
                               f"I’ll check availability for these group sizes: {counts}.")
        elif after.get("people") and after["people"] != before.get("people"):
            count = after["people"]
            note = dialogue.tr(t, f"Учёл изменение: вас {count}. Проверю места для всей группы.",
                               f"I’ve updated the group to {count}. I’ll check places for everyone.")
        elif before.get("duration_days") and "duration_days" not in after:
            note = dialogue.tr(t, "Снял ограничение по длительности. Проверю выезды.",
                               "I’ve removed the duration limit. I’ll check departures.")
        elif before.get("date_options") != after.get("date_options") or before.get("start") != after.get("start"):
            note = dialogue.tr(t, "Учёл новые даты. Проверю выезды по обновлённым датам.",
                               "I’ve updated your dates. I’ll check departures on those dates.")
        else:
            note = dialogue.tr(t, "Учёл новые пожелания. Перепроверю подходящие выезды.",
                               "I’ve updated your preferences. I’ll check matching departures.")
        routing.public(db, current, "ai", note)
        increase_selection_version(db, case)
        state = {k: v for k, v in current["state"].items() if k not in case_context.Preferences.__annotations__}
        if lang := after.get("communication_lang"):
            state["communication_lang"] = lang
        case["state"] = state | values
        db.execute("UPDATE cases SET state=%s WHERE id=%s", (Jsonb(case["state"]), case["id"]))
        from .team import refresh_case
        refresh_case(db, case, store.config(db))
        unfinished.start(db, case, saved, result, changed)
        db.execute("""
            UPDATE inbox SET event=event || '{"preference_acknowledged": true}'::jsonb WHERE bot=%s AND seq=%s
        """, (item["bot"], item["seq"]))


def deferred_search(db, case):
    return db.execute("""
        SELECT bot,seq,case_id,event,work_text FROM inbox
        WHERE case_id=%s AND event ? 'deferred_search'
        ORDER BY created_at DESC,seq::numeric DESC LIMIT 1
    """, (case["id"],)).fetchone()


def clear_deferred(db, row):
    db.execute("UPDATE inbox SET event=event-'deferred_search' WHERE bot=%s AND seq=%s",
               (row["bot"], row["seq"]))


def forward_deferred(db, case, row):
    if row:
        routing.forward_to_owner(db, case, row["work_text"], message_id=row["event"].get("public_input_id"))
        diagnostics.publication(db, row, "forwarded")
        clear_deferred(db, row)


def defer_search(db, case, item, turn):
    if turn["intent"] not in ("plan", "program_availability") and not turn["profile"].get("pending_clarification"):
        return False
    next_item = db.execute("""
        SELECT bot,event,work_text FROM inbox WHERE case_id=%s AND NOT done AND attempt_id IS NULL
            AND (created_at,seq::numeric,bot)>(%s,%s::numeric,%s)
        ORDER BY created_at,seq::numeric,bot LIMIT 1
    """, (case["id"], item["created_at"], item["seq"], item["bot"])).fetchone()
    if not next_item or not assistant_free_form(case | {"state": turn["profile"]}, next_item):
        return False
    unfinished.transition(db, item, "waiting")
    diagnostics.publication(db, item, "deferred")
    result = {key: turn[key] for key in ("resume_url", "interrupted", "completed_parts", "unavailable", "reply_source", "intent", "profile", "reply", "primary_answer", "asks_tourist", "substantive", "cards", "actions", "card_evidence", "fact_candidates", "program_observation") if key in turn}
    db.execute("""
        UPDATE inbox SET event=event || jsonb_build_object('deferred_search', %s::jsonb) WHERE bot=%s AND seq=%s
    """, (Jsonb(result), item["bot"], item["seq"]))
    return True


def finish_previous(db, current, deferred, item, turn, cfg):
    earlier = deferred["event"]["deferred_search"] if deferred else None
    model_turn = assistant_free_form(current, item)
    if earlier:
        same_search = model_turn and turn["intent"] in ("plan", "program_availability") and turn.get("same_search") is not False
        if not same_search and not earlier["profile"].get("pending_clarification"):
            if preferences_changed(current["state"], earlier["profile"]):
                increase_selection_version(db, current)
            answer = routing.publish_turn(db,current,deferred["work_text"],cfg,earlier,
                                 message_id=deferred["event"].get("public_input_id"))
            diagnostics.publish(db, deferred, earlier, answer)
            current["state"] = earlier["profile"]
            if earlier["profile"].get("contact_offered"):
                turn["profile"]["contact_offered"] = True
            if earlier["profile"].get("phone"):
                turn["profile"].setdefault("phone", earlier["profile"]["phone"])
            if "cards" in turn and turn["intent"] == "plan":
                if earlier["profile"].get("options"):
                    turn["profile"]["previous_options"] = earlier["profile"]["options"]
            else:
                for field in PUBLISHED_LISTS:
                    if field in earlier["profile"]:
                        turn["profile"][field] = earlier["profile"][field]
        else:
            unfinished.transition(db, deferred, "cancelled")
            diagnostics.publication(db, deferred, "combined", successor=item["event"]["public_input_id"])
        clear_deferred(db, deferred)
    return model_turn and defer_search(db, current, item, turn)


def calculate(case, cfg, item, *, published_profile=None, on_interpretation=None, origin=None):
    parts = list(turn_parts(item))
    profile=dict(case["state"])
    installed = source_mcp.enabled()
    if installed:
        profile.pop("manual", None)
    model_messages = []
    if assistant_free_form(case, item):
        model_messages = [(text, posted_at) for text, posted_at, _ in parts]
    else:
        for text, posted_at, _ in parts[:-1]:
            profile = dialogue.understand({"text": text, "profile": profile, "posted_at": posted_at})["profile"]
    text, posted_at, message_id = parts[-1]
    if installed and (item["event"].get("mode") == "manual" or (
        item["event"].get("callback_query") and dialogue.legacy_manual_action(text)
    )):
        text = "/manual"
    with store.connect() as io:
        io.autocommit=True
        booked = case.get("booking") if installed else io.execute("SELECT 1 FROM bookings WHERE case_id=%s AND status!='cancelled'", (case["id"],)).fetchone()
        def progress(phase):
            catalog_progress.report(io, case, item, phase)
        on_reply = None
        public_generation = bool(model_messages) or item["bot"] == "web" and not text.startswith("/")
        if not installed and origin is not None and public_generation and dialogue.reply_stream_configured(cfg):
            on_reply = reply_stream.reporter(io, origin, item)
        with catalog.report_progress(progress):
            return dialogue.build_graph(io, on_interpretation=on_interpretation, on_reply=on_reply).invoke({
                "accepted_search": unfinished.accepted_search(case, item),
                "unfinished": case["snapshot"].unfinished_requests if case.get("snapshot") else [],
                "previous_program": case["snapshot"].previous_program if case.get("snapshot") else None,
                "channel": case.get("origin_channel", item["bot"]),
                "versions": {"context": case["snapshot"].context_version if case.get("snapshot") else 0,
                             "selection": case["selection_version"], "assignment": case["assignment_version"]},
                "text":text, "posted_at":posted_at, "lang":profile.get("communication_lang", case["lang"]), "profile":profile,"cfg":cfg,
                "case_id":case["id"], "case_mode":case["mode"], "booking": booked, "conversation": case.get("conversation"), "context_read": installed, "message_id":message_id,
                "program_context":item["event"].get("program_context"),
                "program_card":item["event"].get("program_card"),
                "telegram":item["bot"] == "public", "model_messages":model_messages, "booking_confirmed":bool(booked),
                "provisional_search":published_profile is not None, "published_profile":published_profile,
                "provisional_reply":on_reply is not None,
            })


def route_to_owner(db, case, deferred, item):
    forward_deferred(db, case, deferred)
    for text, _, message_id in turn_parts(item):
        if text.startswith(("staff-question:", "keep:", "/fare ", "pick:", "/move", "/cancel", "/number", "/staff")):
            body = ("A staff member is handling this conversation. Send them a message here." if case["lang"] == "en"
                    else "Диалог уже ведёт сотрудник. Напишите ему здесь.")
            routing.public(db, case, "system", body)
        else:
            routing.forward_to_owner(db, case, text, message_id=message_id)


def execute(item):
    case_id=item["case_id"]
    # Bind unfinished tourist inputs created with the previous schema.
    if case_id is None and item["bot"]=="public":
        with store.connect() as db:
            if not held(db,item):
                return False
            bind_tourist_turn(db,item["seq"],item["event"],item["stream_key"])
            row=held(db,item)
            if not row:
                return False
            case_id=row["case_id"]
            item["case_id"]=case_id
            item["work_text"]=row["work_text"]
            item["turn_parts"]=row["turn_parts"]
            item["event"]=row["event"]
            unfinished.transition(db, row, "running")
            diagnostics.begin(db, row)
    if case_id is None or item["bot"] == "staff":
        with store.connect() as db:
            if case_id is not None:
                db.execute("SELECT id FROM cases WHERE id=%s FOR UPDATE", (case_id,))
            if not held(db,item):
                return False
            restarted=routing.handle(db,item["bot"],item["event"], accepted_case=case_id)
            complete(db,item)
        if isinstance(restarted, dict):
            if check := restarted.get("kb_check"):
                knowledge.recheck(*check)
        elif restarted:
            run_stream(*restarted)
        return True
    with store.connect() as db:
        case=db.execute("SELECT * FROM cases WHERE id=%s FOR UPDATE",(case_id,)).fetchone()
        saved = held(db, item) if case else None
        if not saved:
            return False
        if source_mcp.enabled() and not authorized_turn(db, case, saved):
            diagnostics.publication(db, item, "stopped")
            complete(db, item)
            return True
        if routing.language_control(db, case, item["work_text"], item["bot"]):
            complete(db, item)
            return True
        deferred = deferred_search(db, case)
        if case["mode"]=="human":
            route_to_owner(db, case, deferred, item)
            diagnostics.publication(db, item, "forwarded")
            complete(db,item)
            return True
        settings = db.execute("SELECT value,revision FROM settings WHERE id").fetchone()
        cfg = settings["value"]
        turn_limits.begin_attempt(db, saved, cfg)
        if not saved["turn_remaining"]:
            return stop_turn(db, case, saved, "deadline")
        retry = case_context.resume(db, case, saved) if source_mcp.enabled() else None
        budget = turn_limits.Budget(cfg, saved)
        if not retry and not budget.work_seconds():
            return stop_turn(db, case, saved, "insufficient_time")
        if source_mcp.enabled():
            required = 1 if retry or item["work_text"] == "/staff" and not deferred else 2 + int(budget.booking)
            if budget.remaining_calls < required:
                return stop_turn(db, case, saved, "tool_limit")
        if (assistant_free_form(case, item) or item["event"].get("callback_query")
                or item["work_text"].startswith(("/staff", "pick:", "/fare ", "staff-question:"))
                or item["bot"] == "web" and not item["work_text"].startswith("/")):
            catalog_progress.report(db, case, item, "searching")
    with (measure("dialogue_turn") as timing, diagnostics.processing(item, settings["revision"]),
          turn_limits.scope(cfg, saved) as budget,
          catalog_progress.monitor(case, item, cfg["timeouts"], budget)):
        try:
            result = execute_dialogue(item, case, cfg, deferred, retry)
        except turn_limits.Reached as limit:
            # A timed-out write might already have committed its receipt.
            with store.connect() as db:
                current = db.execute("SELECT * FROM cases WHERE id=%s FOR UPDATE", (case_id,)).fetchone()
                saved = held(db, item) if current else None
                if not saved:
                    return False
                if source_mcp.enabled() and not authorized_turn(db, current, saved):
                    diagnostics.publication(db, saved, "stopped")
                    complete(db, saved)
                    return True
                if current["mode"] == "human":
                    route_to_owner(db, current, deferred_search(db, current), saved)
                    diagnostics.publication(db, saved, "forwarded")
                    complete(db, saved)
                    return True
                reason = str(limit) if str(limit) in ("repeat_limit", "tool_limit", "model_limit") else (
                    "insufficient_time" if budget.remaining_seconds() else "deadline")
                return stop_turn(db, current, saved, reason)
        if result is not True:
            timing.result = "refused"
        return result


def stop_turn(db, case, item, reason):
    unfinished.transition(db, item, "interrupted")
    diagnostics.action(db, item, reason)
    text = ("I couldn’t finish the checks. Your question is saved. A staff member can help."
            if case["lang"] == "en" else "Не удалось завершить проверку. Ваш вопрос сохранён. Можно обратиться к сотруднику.")
    message = routing.public(db, case, "system", text)
    diagnostics.publication(db, item, "stopped", message)
    complete(db, item)
    return True


def execute_dialogue(item, case, cfg, deferred, retry):
    case_id = case["id"]
    if retry:
        return commit_context(cfg, item, retry)
    use_context = source_mcp.enabled()
    earlier = deferred["event"]["deferred_search"] if deferred else None
    context = case
    if use_context and not earlier and item["work_text"] == "/staff":
        # Direct contact needs no profile read. The handoff tool retains it under lock.
        context = case | {"state": {}, "booking": None,
                          "lang": routing.communication_language(case)}
    elif use_context:
        sections = ["preferences", "current_selection", "previous_selection", "chosen_departure",
                    "pending_questions", "case_mode"]
        if item["work_text"].startswith("staff-question:") or assistant_free_form(case, item):
            sections.append("conversation")
        with heartbeat(item):
            snapshot = case_context.invoke(cfg, case_context.Read(
                case_id=case_id, attempt=str(item["attempt_id"]), expected_version=case_context.version(case),
                sections=sections,
            ))
        context = case | {"state": snapshot.profile(), "mode": snapshot.case_mode, "booking": snapshot.booking,
                          "conversation": snapshot.conversation, "snapshot": snapshot}
    published = context["state"]
    if earlier:
        if use_context:
            profile = snapshot.provisional.profile() if snapshot.provisional else {}
        else:
            profile = {key: value for key, value in earlier["profile"].items() if key not in PUBLISHED_LISTS}
        profile.update({key: published[key] for key in PUBLISHED_LISTS if key in published})
        if use_context and snapshot.previous_program and published.get("chosen"):
            profile["chosen"] = published["chosen"]
        context = context | {"state": profile}
    model_turn = assistant_free_form(context, item)
    with heartbeat(item), case_context.authorized_reads(case, item):
        pending = None if model_turn else knowledge.begin(cfg, context, item["work_text"])
        def on_interpretation(result):
            nonlocal pending
            if pending is None and not use_context and result["intent"] in ("program", "company"):
                pending = knowledge.begin(cfg, context | {"lang": result.get("lang", context["lang"])}, item["work_text"])
            if result["intent"] in ("plan", "program_availability") or use_context:
                acknowledge_preferences(case, context, item, earlier, result)

        turn=calculate(context,cfg,item,published_profile=published if earlier else None,
                       on_interpretation=on_interpretation, origin=case)
        if result := turn.get("knowledge_result"):
            pending, (fragment, delayed) = result
        else:
            fragment, delayed = knowledge.read_initial(cfg, pending)
        if pending and pending[0].get("_question"):
            query = pending[0]
            active = knowledge.active_departure(turn["profile"], query)
            if (query["_context"] != turn.get("versions", {}).get("context")
                    or not knowledge.same_departure(active, query)):
                pending, fragment, delayed = None, None, False
        if pending and pending[0].get("_question"):
            query, future, _ = pending
            if meal := turn.get("answer_basis", {}).get("published_meal"):
                query["_published_meal"] = meal
            if delayed:
                budget = turn_limits.active.get()
                future.review_reserved = bool(budget and not budget.finishing and not query.get("_failed") and budget.model())
                future.review_budget = budget
            elif fragment:
                fragment = knowledge.review(cfg, query, future.result(), case_id, turn["reply"])
    after_publish = None
    handoff_key = context_key = None
    with store.connect() as db:
        current = db.execute("SELECT * FROM cases WHERE id=%s FOR UPDATE", (case_id,)).fetchone()
        saved = held(db,item) if current else None
        if not saved:
            return False
        if current["mode"]=="human":
            route_to_owner(db, current, deferred, item)
            diagnostics.publication(db, item, "forwarded")
        elif (current["assignment_version"],current["selection_version"],current["mode"],current["state"]) != (
              case["assignment_version"],case["selection_version"],case["mode"],case["state"]):
            diagnostics.action(db, item, "recalculate")
            db.execute("UPDATE inbox SET attempt_id=NULL,attempt_until=NULL WHERE bot=%s AND seq=%s",
                       (item["bot"],item["seq"]))
            reply_stream.finish(db, item)
            return "recalculate" if use_context else False
        else:
            if not use_context and finish_previous(db, current, deferred, item, turn, cfg):
                complete(db,item)
                return True
            bump_selection = (item["work_text"] != "/staff" and item["bot"] == "public" and not saved["event"].get("preference_acknowledged")
                              and preferences_changed(current["state"], turn["profile"]))
            if pending and not knowledge.current_source(store.config(db), pending[0]):
                fragment, delayed, pending = None, False, None
            basis = turn.get("answer_basis", {})
            if pending and basis.get("published_meal"):
                pending[0]["_published_meal"] = basis["published_meal"]
                if fragment and not knowledge.compatible(fragment, pending[0]):
                    fragment = None
            if basis.get("staff_confirmation"):
                if pending and (fragment or delayed):
                    turn["handoff"] = True
                    turn["handoff_request"] = item["work_text"] + "\n" + basis["text"]
                    pending[0]["_staff_only"] = True
                fragment = None
            if fragment:
                excerpt = knowledge.supplemental_excerpt(fragment, pending[0])
                if not excerpt:
                    fragment = None
                elif (turn.get('handoff') and turn.get('intent') == 'program'
                        and knowledge.completes_question(item['work_text'], fragment)
                        and knowledge.subject(item['work_text']) != 'meeting'):
                    turn['reply'] = excerpt
                    turn['handoff'] = False
                elif turn.get("company_reply"):
                    # Only replace the generic company introduction. Publication
                    # appends the facts still authorized under the settings lock.
                    turn["reply"] = excerpt
                    turn["company_reply"] = False
                elif excerpt and excerpt not in turn["reply"]:
                    turn["reply"] += "\n" + excerpt
            revisions_for_staff = current["mode"] == "waiting" and routing.waiting_terms_changed(current["state"], turn["profile"])
            if source_mcp.enabled() and (turn.get("handoff") or revisions_for_staff):
                handoff_key = handoff_mcp.stage(db, current, item, turn, bump_selection, pending, fragment, delayed)
            elif use_context:
                context_key = case_context.stage(db, current, item, turn, bump_selection, pending, fragment, delayed)
            else:
                if bump_selection:
                    increase_selection_version(db, current)
                answer = routing.publish_turn(db, current, item["work_text"], cfg, turn,
                                              message_id=item["event"].get("public_input_id"))
                turn_limits.require_current_write(db, item)
                diagnostics.publish(db, item, turn, answer)
                catalog_progress.replace_answer(db, item, answer)
                after_publish = knowledge.persist(db,current,cfg,pending,fragment,delayed,answer,
                                                  item["event"].get("public_input_id"))
        if handoff_key is None and context_key is None:
            complete(db,item)
    if handoff_key is not None:
        return handoff_mcp.invoke(cfg, item, handoff_key, pending, delayed)
    if context_key is not None:
        return commit_context(cfg, item, context_key, pending, delayed)
    if after_publish:
        after_publish()
    return True


def commit_context(cfg, item, context_key, pending=None, delayed=False):
    with heartbeat(item):
        receipt = case_context.invoke(cfg, context_key)
    if receipt.status == "conflict":
        with store.connect() as db:
            if held(db, item):
                diagnostics.action(db, item, "recalculate")
                db.execute("UPDATE inbox SET attempt_id=NULL,attempt_until=NULL WHERE bot=%s AND seq=%s",
                           (item["bot"], item["seq"]))
                reply_stream.finish(db, item)
        return "recalculate"
    if pending and delayed and receipt.knowledge_query:
        from uuid import UUID
        knowledge.watch_request(cfg, UUID(receipt.knowledge_query), pending[1], pending[2])()
    return True


def fail(item):
    with store.connect() as db:
        row=held(db,item)
        if not row:
            return
        cfg=store.config(db)
        wake = record_failure(db, row, cfg, row["attempts"] >= cfg["telegram_ingress"]["max_processing_attempts"])
    if wake:
        # A second full Airflow interval may run past the save window. The
        # durable row remains eligible for normal recovery after process loss.
        delay, retry_key = wake
        bot = row["bot"]
        timer = Timer(delay, lambda: process_one(bot, retry_key=retry_key))
        timer.daemon = True
        timer.start()


def record_failure(db, row, cfg, exhausted):
    unfinished.transition(db, row, "interrupted")
    diagnostics.action(db, row, "exhausted" if exhausted else "retry")
    limits=cfg["telegram_ingress"]
    event = row["event"]
    latest = None
    if not exhausted and "dialogue_deadline" in event:
        latest = event["dialogue_deadline"] - turn_limits.save_reserve(event["dialogue_limits"])
    scheduled = db.execute("""
        UPDATE inbox SET failed=%s,attempt_id=NULL,attempt_until=NULL,
            next_attempt=least(now()+%s*interval '1 minute', to_timestamp(%s))
        WHERE bot=%s AND seq=%s
        RETURNING next_attempt, extract(epoch FROM next_attempt-clock_timestamp()) AS delay
    """, (exhausted, limits["recovery_interval_minutes"], latest, row["bot"], row["seq"])).fetchone()
    reply_stream.finish(db, row)
    if latest is not None:
        return max(0.0, float(scheduled["delay"])), (row["seq"], row["attempts"], scheduled["next_attempt"])
    if exhausted:
        catalog_progress.finish(db, row)
        failure_cycles.exhausted(db,row["bot"],row["seq"])
        if row["bot"] != "staff" and row["case_id"] and not row["delay_notified"]:
            db.execute("UPDATE inbox SET delay_notified=true WHERE bot=%s AND seq=%s",(row["bot"],row["seq"]))
            case=db.execute("SELECT * FROM cases WHERE id=%s",(row["case_id"],)).fetchone()
            waiting=db.execute("""SELECT count(*) AS n FROM inbox WHERE bot=%s AND stream_key=%s
                               AND NOT done""",(row["bot"],row["stream_key"])).fetchone()["n"]
            if case["lang"]=="en":
                text=("We've received your message. Our reply is delayed. We've saved your question."
                      if waiting==1 else "We've received your messages. Our reply is delayed. We've saved your preferences, so you can come back to this chat later.")
            else:
                text=("Мы получили ваше сообщение. Ответ задерживается. Ваш вопрос сохранён."
                      if waiting==1 else "Мы получили ваши сообщения. Ответ задерживается. Ваши пожелания сохранены — можно вернуться в этот чат позже.")
            routing.public(db,case,"system",text)


def process_one(bot, *, stream=None, case_id=None, retry_key=None):
    item = claim(bot, retry_key=retry_key) if retry_key else claim(bot, stream=stream, case_id=case_id)
    if not item:
        return {"processed": False}
    try:
        result = execute(item)
        return {"processed": result is True or result == "recalculate", "case_id": item["case_id"], "claimed": True}
    except Exception:  # noqa: BLE001 - every failed attempt must be persisted without logging the payload
        fail(item)
        return {"processed": False, "retry": True, "claimed": True}


def recover(db):
    # An Airflow invocation can recover unrelated chats in parallel. Each
    # stream still uses the usual claim, case ordering and attempt fencing.
    streams = db.execute("""
        SELECT bot,stream_key FROM inbox WHERE bot IN ('public','staff','web') AND NOT done AND NOT failed
            AND (attempt_until IS NULL OR attempt_until<=now()) AND (next_attempt IS NULL OR next_attempt<=now())
        GROUP BY bot,stream_key ORDER BY min(created_at),bot,stream_key
    """).fetchall()

    def recover_stream(stream):
        outcomes = []
        while (result := process_one(stream["bot"], stream=stream["stream_key"])).get("claimed"):
            outcomes.append(result)
        return outcomes

    with ThreadPoolExecutor(max_workers=4) as pool:
        return [outcome for outcomes in pool.map(recover_stream, streams) for outcome in outcomes]


def run_stream(bot,stream):
    while True:
        result = process_one(bot,stream=stream)
        if not result["processed"]:
            return
        if bot == "public" and result["case_id"]:
            run_case(result["case_id"])


def run_case(case_id):
    while process_one(None,case_id=case_id)["processed"]:
        pass
