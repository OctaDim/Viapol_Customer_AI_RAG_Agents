"""Project one tourist request status into web and transient Telegram delivery."""
from contextlib import contextmanager
from threading import Event, Thread
from time import monotonic

from psycopg.types.json import Jsonb

from . import diagnostics, routing

MARKER = "catalog_progress"
UPDATES = {
    "checking": {"ru": "Проверка продолжается…", "en": "Still checking…"},
    "checking_program": {"ru": "Проверяю программу поездки…", "en": "Checking the itinerary…"},
    "checking_catalog": {"ru": "Сверяю расписание…", "en": "Checking the schedule…"},
    "checking_privacy": {"ru": "Проверяю данные запроса…", "en": "Checking the request details…"},
    "checking_answer": {"ru": "Готовлю ответ…", "en": "Preparing your reply…"},
    "still_checking": {"ru": "Проверка занимает больше времени…", "en": "This check is taking longer…"},
}
SEARCH_PHASES = {"searching", "saved_schedule", *UPDATES}
LABELS = {"ru": "Проверяю ваш запрос…", "en": "Checking your request…"}


def checkpoint(db, case, item, timeouts, elapsed, stage):
    if elapsed >= timeouts["dialogue_wait_seconds"]:
        phase = "still_checking"
    elif elapsed >= timeouts["dialogue_detail_seconds"]:
        phase = {"read_program": "checking_program", "read_catalog": "checking_catalog",
                 "controller": "checking_privacy", "privacy": "checking_privacy"}.get(stage, "checking_answer")
    elif elapsed >= timeouts["dialogue_progress_seconds"]:
        phase = "checking"
    else:
        return
    report(db, case, item, phase)


@contextmanager
def monitor(case, item, timeouts, budget):
    stop = Event()
    start = budget.deadline - min(timeouts["dialogue_turn_seconds"], 120)
    offsets = [timeouts[k] for k in ("dialogue_progress_seconds", "dialogue_detail_seconds", "dialogue_wait_seconds")]

    def update():
        for offset in offsets:
            if stop.wait(max(0, start + offset - monotonic())) or not budget.work_seconds():
                return
            try:
                with diagnostics.diagnostic_connection() as db:
                    row = db.execute("""
                        SELECT event#>>'{diagnostics,attempts,-1,steps,-1,stage}' AS stage
                        FROM inbox WHERE bot=%s AND seq=%s AND attempt_id=%s
                            AND phase=ANY(%s) AND NOT done
                    """, (item["bot"], item["seq"], item["attempt_id"], list(SEARCH_PHASES))).fetchone()
                    if not row:
                        return
                    checkpoint(db, case, item, timeouts, monotonic() - start, row["stage"])
            except Exception:  # noqa: BLE001 - a transient indicator must not interrupt publication
                return

    worker = Thread(target=update, daemon=True)
    worker.start()
    try:
        yield
    finally:
        stop.set()
        worker.join(timeout=0.1)


def current(db, case_id):
    active = db.execute("""
        SELECT bot, seq, event, phase, failed, attempt_until > now() AS running
        FROM inbox WHERE case_id=%s AND bot IN ('public','web') AND NOT done
        ORDER BY created_at, seq::numeric, bot LIMIT 1
    """, (case_id,)).fetchone()
    if not active:
        from . import tourist_feedback
        return tourist_feedback.latest(db, case_id) or {"phase": "idle", "operation": None, "request": None}
    bot, seq, event = active["bot"], active["seq"], active["event"]
    operation = event.get("operation") if bot == "web" else None
    phase = "queued"
    if active["failed"]:
        phase = "delayed"
    elif active["running"] or active["phase"] in SEARCH_PHASES:
        phase = active["phase"] or "working"
    return {"phase": phase, "operation": operation or f"{bot}:{seq}", "request": event.get("public_input_id")}


def is_command(command):
    return command["bot"] == "public" and MARKER in command["args"]


def wait_in_queue(db, case, seq):
    if db.execute("""
        SELECT 1 FROM inbox WHERE case_id=%s AND bot='public' AND seq<>%s AND NOT done
        LIMIT 1
    """, (case["id"], seq)).fetchone():
        context = {"bot": "public", "seq": seq, "attempt": None, "phase": "queued", "lang": case["lang"]}
        label = ("Message received. It’s in the queue." if case["lang"] == "en"
                 else "Сообщение принято. Оно в очереди на обработку.")
        routing.queue(db, "public", int(case["origin_identity"]), "sendMessage",
                      {"text": label, MARKER: context}, case["id"])


def claim_phase(db, item, attempt):
    if item["bot"] == "public" and item["phase"] == "queued":
        db.execute("""
            UPDATE outbox SET args=jsonb_set(args,'{catalog_progress,attempt}',to_jsonb(%s::text))
            WHERE case_id=%s AND bot='public' AND method='sendMessage'
                AND args->'catalog_progress'->>'seq'=%s AND args->'catalog_progress'->>'phase'='queued'
        """, (str(attempt), item["case_id"], item["seq"]))
    if not item["attempts"] or item["phase"] not in SEARCH_PHASES:
        return "working"
    if item["bot"] == "public":
        rebound = db.execute("""
            UPDATE outbox SET args=jsonb_set(args,'{catalog_progress,attempt}',to_jsonb(%s::text))
            WHERE case_id=%s AND bot='public' AND method='sendMessage'
                AND args->'catalog_progress'->>'bot'=%s AND args->'catalog_progress'->>'seq'=%s
                AND args->'catalog_progress'->>'phase' IS NOT NULL
                AND (status IN ('ready','sent') OR (status='expired' AND failure_outcome='unknown'))
        """, (str(attempt), item["case_id"], item["bot"], item["seq"]))
        if not rebound.rowcount:
            return "working"
    return item["phase"]


def _active_phase(db, command, context, *, receipt=False):
    row = db.execute("""
        SELECT i.phase FROM inbox i JOIN cases c ON c.id=i.case_id
        JOIN channels h ON h.case_id=c.id AND h.kind='telegram' AND h.identity=%s
        WHERE c.origin_channel='telegram' AND c.origin_identity=h.identity
            AND i.bot=%s AND i.seq=%s AND i.case_id=%s
            AND NOT i.done AND NOT i.failed AND (c.mode!='human' OR i.phase='queued')
            AND ((i.attempt_id IS NULL AND i.phase='queued')
                 OR (i.attempt_id=%s AND i.attempt_until>now())
                 OR (%s AND (i.attempt_id IS NULL OR i.attempt_id=%s)))
    """, (str(command["target"]), context["bot"], context["seq"], command["case_id"],
          context["attempt"], receipt, context["attempt"])).fetchone()
    return row["phase"] if row else None


def may_deliver(db, command):
    if not is_command(command) or command["method"] == "deleteMessage":
        return True
    context = command["args"][MARKER]
    phase = _active_phase(db, command, context)
    if command["method"] == "sendMessage":
        return phase in SEARCH_PHASES or phase == "queued"
    return command["method"] == "editMessageText" and phase in SEARCH_PHASES and phase == context["phase"]


def _status_commands(db, case_id, attempt):
    # Phase changes, completion, and the send receipt share the original outbox lock.
    return db.execute("""
        SELECT * FROM outbox WHERE case_id=%s AND bot='public' AND method='sendMessage'
            AND args->'catalog_progress'->>'attempt'=%s ORDER BY id FOR UPDATE
    """, (case_id, str(attempt))).fetchall()


def _queue_change(db, command, context, phase):
    message_id = context.get("message_id")
    if phase == context["phase"]:
        return
    if phase in SEARCH_PHASES and (context["phase"] == "queued" or phase in UPDATES):
        label = UPDATES.get(phase, LABELS)[context["lang"]]
        if message_id:
            routing.queue(db, "public", command["target"], "editMessageText", {
                "text": label, "message_id": message_id,
                MARKER: context | {"phase": phase, "origin": command["id"]},
            }, command["case_id"])
        elif not command["lease"]:
            db.execute("UPDATE outbox SET args=args || %s WHERE id=%s", (Jsonb({"text": label}), command["id"]))
        else:
            return
    elif message_id is None:
        return
    elif phase not in SEARCH_PHASES:
        db.execute("UPDATE outbox SET status='ready' WHERE id=%s AND status='held'", (context["cleanup"],))
        db.execute("SELECT pg_notify('viapol_delivery','')")
    db.execute(
        "UPDATE outbox SET args=args || %s WHERE id=%s",
        (Jsonb({MARKER: context | {"phase": phase}}), command["id"]),
    )


def report(db, case, item, phase):
    if phase not in SEARCH_PHASES:
        return
    with db.transaction():
        db.execute("SELECT id FROM cases WHERE id=%s FOR KEY SHARE", (case["id"],))
        active = db.execute("""
            UPDATE inbox SET phase=%s WHERE bot=%s AND seq=%s AND attempt_id=%s
                AND NOT done AND attempt_until>now() AND phase IS DISTINCT FROM %s
                AND (%s OR NOT (phase=ANY(%s)))
            RETURNING seq
        """, (phase, item["bot"], item["seq"], item["attempt_id"], phase,
              phase in UPDATES, list(UPDATES))).fetchone()
        if not active:
            return
        channels = db.execute("""
            SELECT h.identity FROM channels h JOIN cases c ON c.id=h.case_id
            WHERE h.kind='telegram' AND c.id=%s AND c.origin_channel='telegram' AND c.origin_identity=h.identity
        """, (case["id"],)).fetchall()
        if not channels:
            return
        commands = _status_commands(db, case["id"], item["attempt_id"])
        existing = {command["target"]: command for command in commands}
        context = {"bot": item["bot"], "seq": item["seq"], "attempt": str(item["attempt_id"]),
                   "phase": phase, "lang": case["lang"]}
        for channel in channels:
            target = int(channel["identity"])
            if command := existing.get(target):
                _queue_change(db, command, command["args"][MARKER], phase)
            else:
                routing.queue(db, "public", target, "sendMessage", {
                    "text": UPDATES.get(phase, LABELS)[case["lang"]], MARKER: context,
                }, case["id"])


def finish(db, item):
    if not item["attempt_id"] or not item["case_id"]:
        return
    for command in _status_commands(db, item["case_id"], item["attempt_id"]):
        if command["status"] == "ready":
            db.execute("UPDATE outbox SET status='superseded' WHERE id=%s", (command["id"],))
        _queue_change(db, command, command["args"][MARKER], None)


def acknowledge(db, command, message_id):
    if not is_command(command) or command["method"] != "sendMessage" or message_id is None:
        return
    # Persist cleanup with the receipt so completion can activate it without taking a new case lock.
    cleanup = routing.queue(db, "public", command["target"], "deleteMessage", {
        "message_id": message_id, MARKER: {"origin": command["id"]},
    }, command["case_id"])
    db.execute("UPDATE outbox SET status='held' WHERE id=%s", (cleanup,))
    context = command["args"][MARKER] | {"message_id": message_id, "cleanup": cleanup}
    db.execute("UPDATE outbox SET args=args || %s WHERE id=%s", (Jsonb({MARKER: context}), command["id"]))
    phase = _active_phase(db, command, context, receipt=True)
    if context["phase"] != "queued" or phase != "working":
        _queue_change(db, command, context, phase)


def replace_answer(db, item, answer_id):
    """Reuse the confirmed status only when this text is next in conversation order."""
    if item["bot"] != "public":
        return
    request = item["event"].get("public_input_id")
    for status in _status_commands(db, item["case_id"], item["attempt_id"]):
        context = status["args"][MARKER]
        if status["status"] != "sent" or not context.get("phase") or not context.get("message_id"):
            continue
        target = db.execute("""
            SELECT o.id FROM outbox o WHERE o.public_message=%s AND o.case_id=%s AND o.target=%s
                AND o.bot='public' AND o.method='sendMessage' AND o.status='ready' AND o.lease IS NULL
                AND o.selection_version IS NULL AND NOT (o.args ? 'published_card')
                AND NOT EXISTS (SELECT FROM messages m WHERE m.case_id=o.case_id AND m.public
                    AND m.id>%s AND m.id<>o.public_message)
                AND NOT EXISTS (SELECT FROM outbox newer WHERE newer.bot='public' AND newer.target=o.target
                    AND newer.id>%s AND newer.id<o.id AND newer.method='sendMessage')
            FOR UPDATE
        """, (answer_id, item["case_id"], status["target"], request, status["id"])).fetchone()
        if not target or not request:
            continue
        db.execute("UPDATE outbox SET method='editMessageText',args=args || %s WHERE id=%s", (
            Jsonb({"message_id": context["message_id"], "replaces_progress": context["cleanup"]}), target["id"]))
        # Finish must not delete the message that now carries the actual reply.
        db.execute("UPDATE outbox SET args=args || %s WHERE id=%s",
                   (Jsonb({MARKER: context | {"phase": None}}), status["id"]))
        db.execute("UPDATE outbox SET status='superseded' WHERE id=%s AND status='held'", (context["cleanup"],))


def fallback_text(db, command, *, gone=False):
    """An explicit refusal to edit leaves the original reply safe to send."""
    cleanup = command["args"]["replaces_progress"]
    if not gone:
        db.execute("UPDATE outbox SET status='ready' WHERE id=%s AND status='superseded'", (cleanup,))
    db.execute("""
        UPDATE outbox SET method='sendMessage', args=args-'message_id'-'replaces_progress',
            lease=NULL, reported_lease=lease, send_started=false, deadline=NULL, failure_outcome=NULL
        WHERE id=%s
    """, (command["id"],))
    db.execute("SELECT pg_notify('viapol_delivery','')")
