"""Project delivery of a tourist's follow-up without adding replies to history."""
from typing import Literal

from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict, Field

from . import routing

LABELS = {
    "forwarding": ("Сообщение принято. Передаю его сотруднику, который ведёт диалог.",
                   "Message received. Forwarding it to the staff member handling this conversation."),
    "forwarded": ("Сообщение отправлено сотруднику. Ответ придёт сюда.",
                  "Message sent to the staff member. They’ll reply here."),
    "forward_unknown": ("Сообщение сохранено. Подтверждения отправки сотруднику пока нет.",
                        "Message saved. Delivery to staff has not been confirmed yet."),
    "forward_delay": ("Сообщение сохранено. Отправка сотруднику задерживается.",
                      "Message saved. Delivery to staff is delayed."),
}


class Feedback(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    request: int = Field(gt=0)
    phase: Literal["forwarding", "forwarded", "forward_unknown", "forward_delay"]
    lang: Literal["en", "ru"]


def forwarding(db, case, message_id):
    if case["origin_channel"] != "telegram":
        return
    clear_pending(db, case["id"])
    feedback = Feedback(request=message_id, phase="forwarding", lang=case["lang"])
    routing.queue(db, "public", int(case["origin_identity"]), "sendMessage",
                  payload(feedback), case["id"])


def payload(feedback):
    return {"text": LABELS[feedback.phase][feedback.lang == "en"], "delivery_feedback": feedback.model_dump()}


def clear_pending(db, case_id, request=None):
    """Remove only transient sends. Keep confirmations, failures and staff replies."""
    rows = db.execute("""
        UPDATE outbox o SET args=args-'delivery_feedback'
        WHERE o.bot='public' AND o.case_id=%s AND o.method='sendMessage' AND o.status='sent'
          AND (%s::text IS NULL OR o.args->'delivery_feedback'->>'request'=%s)
          AND o.args->'delivery_feedback'->>'phase'='forwarding' AND o.telegram_message_id IS NOT NULL
          AND NOT EXISTS (SELECT FROM outbox e WHERE e.bot='public' AND e.case_id=o.case_id
              AND e.method='editMessageText' AND e.status='sent'
              AND e.args->'delivery_feedback'->>'request'=o.args->'delivery_feedback'->>'request')
        RETURNING target,telegram_message_id
    """, (case_id, request, str(request))).fetchall()
    for row in rows:
        routing.queue(db, "public", row["target"], "deleteMessage",
                      {"message_id": row["telegram_message_id"]}, case_id)


def latest(db, case_id):
    # The original text and private notes never enter the feedback projection.
    row = db.execute("""
        SELECT m.id, o.status, o.failure_outcome, o.attempts,
            (SELECT i.event->>'operation' FROM inbox i WHERE i.case_id=c.id AND i.bot='web'
                AND i.event->>'public_input_id'=m.id::text LIMIT 1) AS operation
        FROM cases c JOIN LATERAL (
            SELECT id,author FROM messages WHERE case_id=c.id AND public AND author!='system'
            ORDER BY id DESC LIMIT 1
        ) m ON m.author='tourist'
        JOIN outbox o ON o.bot='staff' AND o.case_id=c.id AND o.target=c.owner
            AND o.args->>'forwarded_input'=m.id::text
        WHERE c.id=%s AND c.mode='human' ORDER BY o.id DESC LIMIT 1
    """, (case_id,)).fetchone()
    if not row:
        return None
    if row["status"] == "sent":
        phase = "forwarded"
    elif row["failure_outcome"] == "unknown":
        phase = "forward_unknown"
    elif row["attempts"] or row["status"] != "ready":
        phase = "forward_delay"
    else:
        phase = "forwarding"
    return {"request": row["id"], "operation": row["operation"], "phase": phase}


def still_current(db, command):
    feedback = Feedback.model_validate(command["args"]["delivery_feedback"])
    current = latest(db, command["case_id"])
    return current and current["request"] == feedback.request and db.execute("""
        SELECT 1 FROM channels h JOIN cases c ON c.id=h.case_id
        WHERE h.kind='telegram' AND h.identity=%s AND c.origin_channel=h.kind
            AND c.origin_identity=h.identity AND c.id=%s
    """, (str(command["target"]), command["case_id"])).fetchone()


def reconcile(db, command):
    """Both the public send and the staff receipt may arrive first."""
    data = command["args"]
    request = data.get("forwarded_input") or data.get("delivery_feedback", {}).get("request")
    if not request:
        return
    state = latest(db, command["case_id"])
    if not state or state["request"] != request:
        if data.get("delivery_feedback", {}).get("phase") == "forwarding":
            clear_pending(db, command["case_id"], request)
        return
    prior = db.execute("""
        SELECT * FROM outbox WHERE case_id=%s AND bot='public'
          AND args->'delivery_feedback'->>'request'=%s ORDER BY id DESC LIMIT 1 FOR UPDATE
    """, (command["case_id"], str(request))).fetchone()
    if not prior:
        return
    feedback = Feedback.model_validate(prior["args"]["delivery_feedback"])
    if state["phase"] == feedback.phase:
        return
    args = payload(Feedback(request=request, lang=feedback.lang, phase=state["phase"]))
    if prior["status"] == "ready" and not prior["lease"]:
        db.execute("UPDATE outbox SET args=args || %s WHERE id=%s", (Jsonb(args), prior["id"]))
    elif prior["status"] == "sent":
        message_id = prior["telegram_message_id"] or prior["args"].get("message_id")
        if message_id:
            routing.queue(db, "public", prior["target"], "editMessageText",
                          args | {"message_id": message_id}, prior["case_id"])
