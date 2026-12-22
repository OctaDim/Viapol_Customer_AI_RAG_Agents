"""One manual restart per exhausted cycle, shared by Telegram and the admin panel."""
from . import routing


def exhausted(db, bot, seq):
    failure = db.execute("INSERT INTO failures(bot,seq) VALUES(%s,%s) RETURNING id",
                         (bot,seq)).fetchone()["id"]
    recipients = db.execute("""SELECT telegram_chat FROM accounts WHERE enabled AND NOT deleted
                            AND role IN ('admin','super') AND telegram_chat IS NOT NULL""")
    for record in recipients:
        chat = record["telegram_chat"]
        command = routing.queue(db, "staff", chat, "sendMessage", {
            "text": f"Требует внимания · {bot} · событие {seq}. Исчерпаны попытки обработки.",
            "reply_markup": {"inline_keyboard": [[{"text": "Повторить обработку",
                                                  "callback_data": f"/retry {failure}"}]]}})
        db.execute("INSERT INTO failure_notices(command,failure,recipient) VALUES(%s,%s,%s)",
                   (command,failure,chat))


def status_text(failure):
    if not failure["actor"]:
        return "Требует внимания. Исчерпаны попытки обработки."
    status = "Обработка завершена успешно. Повтор запустил" if failure["completed"] else "Повторную обработку запустил"
    return f"{status} {failure['actor']}."


def edit_notice(db, failure, recipient, message):
    routing.queue(db, "staff", recipient, "editMessageText",
                  {"message_id": message, "text": status_text(failure),
                   "reply_markup": {"inline_keyboard": []}})


def notify_existing(db, failure):
    for row in db.execute("SELECT recipient,message_id FROM failure_notices WHERE failure=%s AND message_id IS NOT NULL",
                          (failure["id"],)):
        edit_notice(db, failure, row["recipient"], row["message_id"])


def receipt(db, command, message):
    row = db.execute("SELECT failure FROM failure_notices WHERE command=%s",(command,)).fetchone()
    if row is None:
        return
    failure = db.execute("SELECT * FROM failures WHERE id=%s FOR UPDATE",(row["failure"],)).fetchone()
    notice = db.execute("UPDATE failure_notices SET message_id=%s WHERE command=%s AND message_id IS NULL RETURNING recipient",
                        (message,command)).fetchone()
    if notice and failure["actor"]:
        edit_notice(db, failure, notice["recipient"], message)


def restart(db, ident, *, chat=None, login=None):
    # The account lock serializes revocation with the authorization decision.
    actor = db.execute("""SELECT login FROM accounts WHERE enabled AND NOT deleted
                       AND role IN ('admin','super') AND (telegram_chat=%s OR login=%s) FOR SHARE""",
                       (chat,login)).fetchone()
    if not actor:
        return None
    ref = db.execute("SELECT bot,seq FROM failures WHERE id=%s",(ident,)).fetchone()
    if not ref:
        return None
    item = db.execute("SELECT * FROM inbox WHERE bot=%s AND seq=%s FOR UPDATE", (ref["bot"],ref["seq"])).fetchone()
    if not item or not item["failed"]:
        return None
    failure = db.execute("""UPDATE failures SET actor=%s,closed=now()
                         WHERE id=%s AND closed IS NULL RETURNING *""", (actor["login"],ident)).fetchone()
    if failure is None:
        return None
    db.execute("""UPDATE inbox SET attempts=0,failed=false,attempt_id=NULL,attempt_until=NULL,next_attempt=NULL
               WHERE bot=%s AND seq=%s""",(ref["bot"],ref["seq"]))
    notify_existing(db, failure)
    return ref["bot"], item["stream_key"]


def retry_callback(db, chat, candidate):
    unavailable = "Повтор недоступен."
    if not (candidate.isascii() and candidate.isdecimal() and len(candidate) <= 19):
        return None, unavailable
    ident = int(candidate)
    if ident >= 2**63:
        return None, unavailable
    target = restart(db, ident, chat=chat)
    if target:
        return target, "Повторная обработка запущена."
    current = db.execute("""
        SELECT latest.actor,latest.completed FROM failures original
        JOIN failures latest ON (original.bot,original.seq)=(latest.bot,latest.seq)
        WHERE original.id=%s AND EXISTS (
            SELECT FROM accounts WHERE telegram_chat=%s AND enabled AND NOT deleted AND role IN ('admin','super')
        )
        ORDER BY latest.id DESC LIMIT 1
    """, (ident, chat)).fetchone()
    return None, status_text(current) if current else unavailable


def succeeded(db, bot, seq):
    row = db.execute("""UPDATE failures SET completed=now() WHERE id=(
                     SELECT id FROM failures WHERE bot=%s AND seq=%s ORDER BY id DESC LIMIT 1)
                     AND actor IS NOT NULL AND completed IS NULL RETURNING *""",(bot,seq)).fetchone()
    if row:
        notify_existing(db,row)
