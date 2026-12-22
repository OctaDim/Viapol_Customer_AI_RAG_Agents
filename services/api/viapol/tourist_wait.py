"""R23. A waiting period belongs to one delivered question in its original case."""

from pydantic import BaseModel, ConfigDict, PositiveInt, ValidationError

from .contacts import Contact, phone_number, telegram_login
from .delivery import CASE_NOT_EXPIRED, retention_parameters


class Policy(BaseModel):
    model_config = ConfigDict(strict=True, hide_input_in_errors=True)
    tourist_inactivity_minutes: PositiveInt
    inactivity_allow_phone: bool
    inactivity_allow_telegram_username: bool


class Question(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)
    message: PositiveInt
    minutes: PositiveInt


def accepted(db, case_id, *, queued):
    db.execute("""
        UPDATE cases SET last_tourist=CASE WHEN %s THEN clock_timestamp() ELSE now() END,
            inactivity_due_at=NULL,state=state-'_open_question' WHERE id=%s
    """, (queued, case_id))


def answered_after(db, case_id, message_id):
    return db.execute("""
        SELECT FROM messages WHERE case_id=%s AND author='tourist' AND id>%s LIMIT 1
    """, (case_id, message_id)).fetchone() is not None


def publish(db, case, turn, cfg, reply_id, input_id):
    profile = turn["profile"]
    profile.pop("_open_question", None)
    profile.pop("_inactivity_contact", None)
    db.execute("UPDATE cases SET inactivity_due_at=NULL WHERE id=%s", (case["id"],))
    if not turn.get("asks_tourist") or turn.get("handoff"):
        return
    if input_id and answered_after(db, case["id"], input_id):
        return
    question = Question(message=reply_id, minutes=cfg["handoff"]["tourist_inactivity_minutes"])
    profile["_open_question"] = question.model_dump()
    # Web publication makes the question visible atomically. Telegram has a
    # separate acknowledgement and an unbounded delay before the first send.
    db.execute("""
        UPDATE cases c SET inactivity_due_at=m.created_at+%s*interval '1 minute'
        FROM messages m WHERE c.id=%s AND m.id=%s AND c.origin_channel IN ('pwa','widget')
    """, (question.minutes, case["id"], reply_id))


def sent(db, case_id, message_id, delivered_at):
    db.execute("""
        UPDATE cases SET inactivity_due_at=%s::timestamptz+
            (state#>>'{_open_question,minutes}')::int*interval '1 minute'
        WHERE id=%s AND mode='ai' AND origin_channel='telegram' AND inactivity_due_at IS NULL
            AND state#>>'{_open_question,message}'=%s
    """, (delivered_at, case_id, str(message_id)))


def current(db, case):
    if case["origin_channel"] == "telegram":
        # Intake takes this lock before binding a case. Never wait for it
        # while holding the case row in the opposite order.
        stream = case["origin_identity"]
        if not db.execute("""
            SELECT pg_try_advisory_xact_lock(hashtextextended(%s,0)) AS acquired
        """, ("public:" + stream,)).fetchone()["acquired"]:
            return None
        if db.execute("""
            SELECT FROM inbox WHERE bot='public' AND stream_key=%s AND case_id IS NULL AND NOT done LIMIT 1
        """, (stream,)).fetchone() is not None:
            return None
    row = db.execute("""
        SELECT m.id,m.body,m.created_at FROM messages m
        WHERE m.case_id=%s AND m.primary_answer AND m.public AND m.author='ai'
        ORDER BY m.id DESC LIMIT 1
    """, (case["id"],)).fetchone()
    if not row or answered_after(db, case["id"], row["id"]):
        return None
    state = case["state"]
    if "_open_question" in state:
        question = Question.model_validate(state["_open_question"])
        return row["body"] if row["id"] == question.message else None
    pending = state.get("pending_clarification")
    if isinstance(pending, dict) and case["last_tourist"] <= row["created_at"]:
        text = pending.get("question")
        if isinstance(text, str) and text and text in row["body"]:
            return text
    return None


def run(db, cfg):
    from .routing import handoff

    initial = Policy.model_validate(cfg["handoff"])
    if not initial.inactivity_allow_phone and not initial.inactivity_allow_telegram_username:
        return 0
    candidates = db.execute(f"""
        SELECT c.* FROM cases c WHERE mode='ai' AND inactivity_due_at<=now()
            AND ({CASE_NOT_EXPIRED})
        ORDER BY c.id FOR UPDATE SKIP LOCKED
    """, retention_parameters(cfg)).fetchall()
    if not candidates:
        return 0
    policy = db.execute("SELECT value->'handoff' AS policy FROM settings WHERE id FOR SHARE").fetchone()["policy"]
    limits = Policy.model_validate(policy)
    if not limits.inactivity_allow_phone and not limits.inactivity_allow_telegram_username:
        return 0
    count = 0
    for case in candidates:
        state = case["state"]
        try:
            question = current(db, case)
        except ValidationError:
            continue
        if not question:
            continue
        phone = limits.inactivity_allow_phone and bool(phone_number(state.get("phone")))
        username = telegram_login(db, case) if limits.inactivity_allow_telegram_username else None
        try:
            contact = Contact(phone=phone, username=username)
        except ValidationError:
            contact = Contact(phone=phone)
        if not (contact.phone or contact.username):
            continue
        profile = state | {"_inactivity_contact": contact.model_dump()}
        profile.pop("_open_question", None)
        label = "Awaiting a reply to " if case["lang"] == "en" else "Ждём ответ на вопрос «"
        request = label + question + ("" if case["lang"] == "en" else "»")
        handoff(db, case, profile, request)
        count += 1
    return count
