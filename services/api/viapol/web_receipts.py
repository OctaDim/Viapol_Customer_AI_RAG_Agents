"""Store the first visible rendering per browser interface, and update one staff status."""
from datetime import timedelta, timezone
from zoneinfo import ZoneInfo

from psycopg.types.json import Jsonb

from . import routing, store


def caption(channels):
    if channels == {"widget", "pwa"}:
        return "Показано в виджете и PWA"
    return "Показано в виджете" if "widget" in channels else "Показано в PWA"


def current_rows(db, ident):
    return db.execute("SELECT * FROM web_receipts WHERE message=%s ORDER BY channel", (ident,)).fetchall()


def update_args(ident, label):
    return {"text": label, "reply_markup": {"inline_keyboard": [[{
        "text": "Показать дату и время", "callback_data": f"/shown {ident}",
    }]]}}


def refresh_card(db, ident, case, recipient):
    if not recipient or not db.execute(
        "SELECT 1 FROM topics WHERE case_id=%s AND staff_id=%s", (case, recipient)
    ).fetchone():
        return
    label = caption({row["channel"] for row in current_rows(db, ident)})
    existing = db.execute("SELECT * FROM web_status_cards WHERE message=%s FOR UPDATE",
                          (ident,)).fetchone()
    args = update_args(ident, label)
    if not existing:
        command = routing.queue(db, "staff", recipient, "sendMessage", args, case, True)
        db.execute("INSERT INTO web_status_cards(message,command,label) VALUES (%s,%s,%s)",
                   (ident, command, label))
        return
    if existing["label"] == label:
        return
    if existing["telegram_message"]:
        args["message_id"] = existing["telegram_message"]
        routing.queue(db, "staff", recipient, "editMessageText", args, case, True)
        db.execute("UPDATE web_status_cards SET label=%s WHERE message=%s", (label, ident))
        return
    # If already claimed, its acknowledgement will reconcile the current label.
    updated = db.execute("""
        UPDATE outbox SET args=%s WHERE id IN (
            SELECT id FROM outbox WHERE id=%s AND lease IS NULL AND status='ready' FOR UPDATE SKIP LOCKED
        ) RETURNING id
    """, (Jsonb(args), existing["command"])).fetchone()
    if updated:
        db.execute("UPDATE web_status_cards SET label=%s WHERE message=%s", (label, ident))


def record(db, ident, case, channel, shown_at, offset):
    message = db.execute("""
        SELECT actor,created_at,clock_timestamp() AS observed_at FROM messages WHERE id=%s AND case_id=%s AND public
            AND author IN ('staff','admin') FOR UPDATE
    """, (ident, case)).fetchone()
    if message is None:
        raise LookupError(ident)
    old = db.execute("""
        SELECT snapshot #>> '{work_calendar,timezone}' AS zone FROM setting_versions
        WHERE created_at<=%s ORDER BY created_at DESC,revision DESC LIMIT 1
    """, (shown_at,)).fetchone()
    office_zone = (old and old["zone"]) or store.config(db)["work_calendar"]["timezone"]
    new = db.execute("""
        INSERT INTO web_receipts VALUES (%s,%s,%s,%s,%s)
        ON CONFLICT DO NOTHING RETURNING message
    """, (ident, channel, shown_at, offset, office_zone)).fetchone()
    if new:
        from .delivery import record_public_delivery
        record_public_delivery(db, ident, max(message["created_at"], min(shown_at,message["observed_at"])))
        refresh_card(db, ident, case, message["actor"])
    return bool(new)


def acknowledge(db, command, telegram_id):
    """Attach Telegram's message ID and replay a newer label after an in-flight send."""
    card = db.execute("""
        UPDATE web_status_cards SET telegram_message=%s
        WHERE command=%s AND telegram_message IS NULL RETURNING message
    """, (telegram_id, command["id"])).fetchone()
    if card:
        refresh_card(db, card["message"], command["case_id"], command["target"])


def time_details(db, ident, case):
    labels = {"widget": "Виджет", "pwa": "PWA"}
    message = db.execute(
        "SELECT 1 FROM messages WHERE id=%s AND case_id=%s AND public AND author IN ('staff','admin')",
        (ident, case),
    ).fetchone()
    if not message:
        return "Ответ недоступен."
    rows = {row["channel"]: row for row in current_rows(db, ident)}
    lines = []
    for channel, title in labels.items():
        row = rows.get(channel)
        if not row:
            lines.append(f"{title} · Ещё не показано")
        else:
            moment = row["shown_at"]
            local = moment.astimezone(timezone(timedelta(minutes=row["offset_minutes"])))
            office = moment.astimezone(ZoneInfo(row["office_zone"]))
            lines.extend([title, f"Время устройства · {format_time(local)}",
                          f"Время Виаполь · {format_time(office)}"])
    return "\n".join(lines)


def format_time(value):
    minutes = int(value.utcoffset().total_seconds() // 60)
    sign = "+" if minutes >= 0 else "-"
    hours, rest = divmod(abs(minutes), 60)
    suffix = f"{hours}:{rest:02}" if rest else str(hours)
    return f"{value:%d.%m.%Y, %H:%M} (UTC{sign}{suffix})"
