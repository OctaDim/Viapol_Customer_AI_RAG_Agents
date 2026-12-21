"""Project one tourist request status into web and transient Telegram delivery."""
from psycopg.types.json import Jsonb

from . import routing

MARKER = "catalog_progress"
SEARCH_PHASES = {"searching", "saved_schedule"}
LABELS = {"ru": "Проверяю ваш запрос…", "en": "Checking your request…"}


def current(db, case_id):
    active = db.execute("""
        SELECT bot, seq, event, phase, failed, attempt_until > now() AS running
        FROM inbox WHERE case_id=%s AND NOT done
        ORDER BY created_at, seq::numeric, bot LIMIT 1
    """, (case_id,)).fetchone()
    if not active:
        return {"phase": "idle", "operation": None, "request": None}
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


def claim_phase(db, item, attempt):
    if not item["attempts"] or item["phase"] not in SEARCH_PHASES:
        return "working"
    # Keep the original send and its cleanup tied to the new lease of this same input.
    if item["bot"] == "public":
        rebound = db.execute("""
            UPDATE outbox SET args=jsonb_set(args,'{catalog_progress,attempt}',to_jsonb(%s::text))
            WHERE case_id=%s AND bot='public' AND method='sendMessage'
                AND args->'catalog_progress'->>'bot'=%s AND args->'catalog_progress'->>'seq'=%s
                AND args->'catalog_progress'->>'phase' IS NOT NULL AND status IN ('ready','sent')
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
            AND NOT i.done AND NOT i.failed AND c.mode!='human'
            AND ((i.attempt_id=%s AND i.attempt_until>now())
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
        return phase in SEARCH_PHASES
    return False


def _status_commands(db, case_id, attempt):
    # Phase changes, completion, and the send receipt share the original outbox lock.
    return db.execute("""
        SELECT * FROM outbox WHERE case_id=%s AND bot='public' AND method='sendMessage'
            AND args->'catalog_progress'->>'attempt'=%s ORDER BY id FOR UPDATE
    """, (case_id, str(attempt))).fetchall()


def _queue_change(db, command, context, phase):
    message_id = context.get("message_id")
    if message_id is None or phase == context["phase"]:
        return
    if phase not in SEARCH_PHASES:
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
            RETURNING seq
        """, (phase, item["bot"], item["seq"], item["attempt_id"], phase)).fetchone()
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
                    "text": LABELS[case["lang"]], MARKER: context,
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
    _queue_change(db, command, context, _active_phase(db, command, context, receipt=True))
