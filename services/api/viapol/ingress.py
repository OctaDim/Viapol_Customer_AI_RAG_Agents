"""Durable Telegram intake; network work never holds the conversation lock."""
from contextlib import contextmanager
from datetime import datetime, timezone
from threading import Event, Thread
from uuid import uuid4

from psycopg.types.json import Jsonb

from . import catalog, dialogue, failure_cycles, knowledge, routing, store


def fields(update):
    callback = update.get("callback_query") or {}
    message = callback.get("message") or update.get("message") or {}
    chat = message.get("chat") or {}
    sender = callback.get("from") or message.get("from") or {}
    text = (callback.get("data") or message.get("text") or "").strip()
    private = chat.get("type") == "private" and sender.get("id") == chat.get("id")
    return callback, message, chat, sender, text if private else ""


def accept(db, bot, update):
    seq = str(update["update_id"])
    _, message, chat, _, _ = fields(update)
    stream = str(chat.get("id", seq))
    if bot == "staff":
        stream += ":" + str(message.get("message_thread_id", ""))
    # Serialize acceptance within this chat, including creation of its first case.
    db.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", (bot + ":" + stream,))
    new = db.execute("""
        INSERT INTO inbox(bot,seq,event,stream_key) VALUES(%s,%s,%s,%s)
        ON CONFLICT DO NOTHING RETURNING seq
    """, (bot, seq, Jsonb(update), stream)).fetchone()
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
    if not text or routing.public_navigation(text):
        return
    lang = "en" if sender.get("language_code", "").startswith("en") else "ru"
    case = store.channel_case(db, "telegram", str(chat["id"]), lang)
    if callback:
        routing.queue(db, "public", chat["id"], "answerCallbackQuery", {"callback_query_id":callback["id"]})
    timestamp = message.get("date") if not callback else None
    posted_at = datetime.fromtimestamp(timestamp, timezone.utc) if timestamp else None
    bind_turn(db, case, "public", seq, text, posted_at=posted_at)


def accept_web(db, case, text, lang, program_context, mode=None):
    seq = str(db.execute("SELECT nextval('web_event_sequence') AS id").fetchone()["id"])
    event = {"lang": lang, "mode": mode}
    if program_context:
        event["program_context"] = program_context
    db.execute("INSERT INTO inbox(bot,seq,event,stream_key) VALUES ('web',%s,%s,%s)",
               (seq, Jsonb(event), str(case["id"])))
    bind_turn(db, case, "web", seq, text)


def bind_turn(db, case, bot, seq, text, *, posted_at=None):
    posted_at = posted_at or datetime.now(timezone.utc)
    part = {"text": text, "posted_at": posted_at.isoformat()}
    message_id = store.message(db, case["id"], "tourist", routing.tourist_turn_text(text, case["lang"]))
    db.execute("UPDATE cases SET last_tourist=clock_timestamp() WHERE id=%s", (case["id"],))
    db.execute("""
        UPDATE inbox SET case_id=%s,work_text=%s,turn_parts=%s,phase='queued',created_at=clock_timestamp(),event=event || jsonb_build_object('public_input_id',%s::bigint)
        WHERE bot=%s AND seq=%s
    """, (case["id"], text, Jsonb([part]), message_id, bot, seq))
    if case["mode"] != "ai" or text.startswith(("/", "pick:")):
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
        SELECT bot,seq,work_text,turn_parts,failed FROM inbox
        WHERE case_id=%s AND bot IN ('public','web') AND NOT done AND (bot,seq)!=(%s,%s)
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
        db.execute("""
            UPDATE inbox SET turn_parts=%s,attempt_id=NULL,attempt_until=NULL,
                   next_attempt=NULL,attempts=0,phase='queued',event=event || jsonb_build_object('public_input_id',%s::bigint) WHERE bot=%s AND seq=%s AND NOT failed
        """, (Jsonb([*(previous["turn_parts"] or [previous["work_text"]]),part]),
              message_id,previous["bot"],previous["seq"]))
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


def claim(bot, *, stream=None, case_id=None):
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
            """ + lock_clause, (bot,bot,stream,stream,case_id,case_id)).fetchone()
            if row is None:
                return None
            if row["attempts"] < cfg["max_processing_attempts"]:
                break
            # A process may crash on its final permitted attempt without being
            # able to call fail(). Expiry must consume that attempt as well.
            record_failure(db, row, store.config(db), exhausted=True)
        attempt = uuid4()
        db.execute("""UPDATE inbox SET attempt_id=%s,attempt_until=now()+%s*interval '1 second',
                   attempts=attempts+1,phase='working' WHERE bot=%s AND seq=%s""",
                   (attempt,cfg["attempt_lease_seconds"],row["bot"],row["seq"]))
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
            except Exception:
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


def complete(db,item):
    failure_cycles.succeeded(db,item["bot"],item["seq"])
    db.execute("""UPDATE inbox SET done=true,attempt_id=NULL,attempt_until=NULL,next_attempt=NULL
                  WHERE bot=%s AND seq=%s AND attempt_id=%s""",
               (item["bot"],item["seq"],item["attempt_id"]))


def turn_parts(item):
    for part in item["turn_parts"] or [item["work_text"]]:
        if isinstance(part, str):
            # Older queued turns recorded only the text of each part.
            yield part, item["created_at"]
        else:
            yield part["text"], datetime.fromisoformat(part["posted_at"])


def calculate(case, cfg, item):
    parts = list(turn_parts(item))
    profile=dict(case["state"])
    mode = item["event"].get("mode") if item["bot"] == "web" else None
    if mode and cfg["conversation"]["allow_mode_switch"]:
        profile["manual"] = mode == "manual"
    for text, posted_at in parts[:-1]:
        profile = dialogue.understand({"text": text, "profile": profile, "posted_at": posted_at})["profile"]
    text, posted_at = parts[-1]
    with store.connect() as io:
        io.autocommit=True
        def progress(phase):
            io.execute("UPDATE inbox SET phase=%s WHERE bot=%s AND seq=%s AND attempt_id=%s",
                       (phase,item["bot"],item["seq"],item["attempt_id"]))
        with catalog.report_progress(progress):
            return dialogue.build_graph(io).invoke({
                "text":text, "posted_at":posted_at, "lang":case["lang"], "profile":profile,"cfg":cfg,
                "case_id":case["id"], "program_context":item["event"].get("program_context"),
            })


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
            item["work_text"]=row["work_text"]
            item["turn_parts"]=row["turn_parts"]
            item["event"]=row["event"]
    if case_id is None:
        with store.connect() as db:
            if not held(db,item):
                return False
            restarted=routing.handle(db,item["bot"],item["event"])
            complete(db,item)
        if isinstance(restarted, dict):
            if check := restarted.get("kb_check"):
                knowledge.recheck(*check)
        elif restarted:
            run_stream(*restarted)
        return True
    with store.connect() as db:
        case=db.execute("SELECT * FROM cases WHERE id=%s FOR UPDATE",(case_id,)).fetchone()
        if not case or not held(db,item):
            return False
        requested_lang = item["event"].get("lang") if item["bot"] == "web" else None
        if item["work_text"].lower() in ("/ru","/en"):
            requested_lang = item["work_text"][1:].lower()
        if requested_lang and requested_lang != case["lang"]:
            case["lang"] = requested_lang
            db.execute("UPDATE cases SET lang=%s WHERE id=%s", (requested_lang,case_id))
        if case["mode"]=="human":
            for text, _ in turn_parts(item):
                routing.forward_to_owner(db,case,text)
            complete(db,item)
            return True
        cfg=store.config(db)
    pending = knowledge.begin(cfg, case, item["work_text"])
    with heartbeat(item):
        turn=calculate(case,cfg,item)
        fragment, delayed = knowledge.read_initial(cfg, pending)
    after_publish = None
    with store.connect() as db:
        current=db.execute("SELECT * FROM cases WHERE id=%s FOR UPDATE",(case_id,)).fetchone()
        if not current or not held(db,item):
            return False
        if current["mode"]=="human":
            for text, _ in turn_parts(item):
                routing.forward_to_owner(db,current,text)
        elif (current["assignment_version"],current["selection_version"],current["state"]) != (
              case["assignment_version"],case["selection_version"],case["state"]):
            db.execute("UPDATE inbox SET attempt_id=NULL,attempt_until=NULL WHERE bot=%s AND seq=%s",
                       (item["bot"],item["seq"]))
            return False
        else:
            if pending and not knowledge.current_source(store.config(db), pending[0]):
                fragment, delayed, pending = None, False, None
            if turn.get("answer_basis", {}).get("staff_confirmation"):
                fragment, delayed, pending = None, False, None
            if fragment:
                excerpt = knowledge.public_excerpt(fragment)
                if (excerpt and turn.get('handoff') and turn.get('intent') == 'program'
                        and knowledge.completes_question(item['work_text'], fragment)
                        and knowledge.subject(item['work_text']) != 'meeting'):
                    turn['reply'] = excerpt
                    turn['handoff'] = False
                elif excerpt and excerpt not in turn["reply"]:
                    turn["reply"] += "\n" + excerpt
            answer = routing.publish_turn(db,current,item["work_text"],cfg,turn)
            after_publish = knowledge.persist(db,current,cfg,pending,fragment,delayed,answer,
                                              item["event"].get("public_input_id"))
        complete(db,item)
    if after_publish:
        after_publish()
    return True


def fail(item):
    with store.connect() as db:
        row=held(db,item)
        if not row:
            return
        cfg=store.config(db)
        record_failure(db, row, cfg, row["attempts"]>=cfg["telegram_ingress"]["max_processing_attempts"])


def record_failure(db, row, cfg, exhausted):
    limits=cfg["telegram_ingress"]
    db.execute("""UPDATE inbox SET failed=%s,attempt_id=NULL,attempt_until=NULL,
               next_attempt=now()+%s*interval '1 minute' WHERE bot=%s AND seq=%s""",
               (exhausted,limits["recovery_interval_minutes"],row["bot"],row["seq"]))
    if exhausted:
        failure_cycles.exhausted(db,row["bot"],row["seq"])
        if row["case_id"] and not row["delay_notified"]:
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


def process_one(bot, *, stream=None, case_id=None):
    item=claim(bot,stream=stream,case_id=case_id)
    if not item:
        return {"processed": False}
    try:
        result = execute(item)
        return {"processed": result, "case_id": item["case_id"], "claimed": True}
    except Exception:
        fail(item)
        return {"processed": False, "retry": True, "claimed": True}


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
