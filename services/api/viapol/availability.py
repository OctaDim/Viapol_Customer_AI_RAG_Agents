"""Daily staff availability and reassignment of unattended conversations."""
from datetime import datetime, timedelta
from uuid import uuid4
from zoneinfo import ZoneInfo

from .calendar import intervals
from .delivery import CASE_NOT_EXPIRED, retention_parameters


def check_opening(calendar, now):
    lead = timedelta(minutes=calendar["staff_check_lead_minutes"])
    for day in (now.date(), now.date() + timedelta(days=1)):
        shifts = sorted(intervals(calendar, day))
        if shifts and shifts[0][0] - lead <= now < shifts[-1][1]:
            return shifts[0][0]
    return None


def daily_check(db, chat, day):
    staff = db.execute("SELECT check_date,check_nonce FROM staff WHERE chat=%s FOR NO KEY UPDATE",
                       (chat,)).fetchone()
    if staff is None:
        return None
    if staff["check_date"] != day or staff["check_nonce"] is None:
        staff = db.execute("""
            UPDATE staff SET check_date=%s,check_nonce=%s
            WHERE chat=%s RETURNING check_nonce
        """, (day, uuid4(), chat)).fetchone()
    return staff["check_nonce"]


def readiness_markup(nonce):
    callback = f"/ready {nonce}" if nonce else "/ready"
    return {"inline_keyboard": [[{"text": "Я на работе", "callback_data": callback}]]}


def deliver_pending(db, cfg, chats):
    from .routing import deliver_summary

    if not chats:
        return
    cases = db.execute(f"""
        SELECT c.*, t.id AS pending_transfer FROM cases c
        JOIN LATERAL (
            SELECT id,answered FROM transfers WHERE case_id=c.id ORDER BY opened DESC,id DESC LIMIT 1
        ) t ON t.answered IS NULL
        WHERE c.mode='waiting' AND c.owner IS NULL AND ({CASE_NOT_EXPIRED}) AND EXISTS (
            SELECT FROM unnest(%s::bigint[]) AS candidate(chat) WHERE NOT EXISTS (
                SELECT FROM transfer_recipients r WHERE r.transfer=t.id AND r.chat=candidate.chat
            )
        )
        ORDER BY c.id FOR UPDATE OF c SKIP LOCKED
    """, (*retention_parameters(cfg), chats)).fetchall()
    for case in cases:
        transfer = db.execute("""
            SELECT * FROM transfers WHERE id=%s AND answered IS NULL FOR NO KEY UPDATE
        """, (case["pending_transfer"],)).fetchone()
        if transfer:
            for chat in chats:
                deliver_summary(db, case, transfer, chat)


def health_check(db, cfg, now=None):
    from .routing import deliver_to_recipients, queue
    from .staff_access import administrator_chats

    calendar = cfg["work_calendar"]
    zone = ZoneInfo(calendar["timezone"])
    now = now.astimezone(zone) if now else datetime.now(zone)
    opening = check_opening(calendar, now)
    if not opening:
        return 0
    today = opening.date()
    staff_ids = sorted(set(cfg["staff"]["telegram_ids"]))
    issued = 0
    prompt = f"Проверка связи на {today:%d.%m.%Y}. Готовы получать обращения туристов?"
    for chat in staff_ids:
        nonce = daily_check(db, chat, today)
        if nonce and not db.execute("""
            SELECT 1 FROM outbox WHERE bot='staff' AND target=%s AND case_id IS NULL
                AND method='sendMessage' AND args->>'text'=%s LIMIT 1
        """, (chat, prompt)).fetchone():
            queue(db, "staff", chat, "sendMessage", {"text": prompt, "reply_markup": readiness_markup(nonce)})
            issued += 1
    # Recover cases that were locked or still being transferred when somebody confirmed their shift.
    active = [row["chat"] for row in db.execute("""
        SELECT chat FROM staff WHERE checked=%s AND available AND chat=ANY(%s::bigint[]) ORDER BY chat
    """, (today, staff_ids))]
    deliver_pending(db, cfg, active)
    from .staff_navigation import refresh_shift
    refresh_shift(db, cfg, staff_ids)
    if now < opening+timedelta(minutes=calendar["previous_owner_check_grace_minutes"]):
        return issued
    # A new round keeps the previous deadlines and conversation identity.
    reassigned_staff = sorted(set(staff_ids) - set(administrator_chats(db, cfg)))
    unattended=db.execute(f"""
       SELECT c.* FROM cases c JOIN staff s ON s.chat=c.owner
       WHERE c.mode='human' AND c.owner=ANY(%s::bigint[])
         AND c.assigned_at<%s AND s.checked IS DISTINCT FROM %s
         AND ({CASE_NOT_EXPIRED})
       ORDER BY c.id FOR UPDATE OF c SKIP LOCKED
    """, (reassigned_staff, datetime.combine(today, datetime.min.time(), now.tzinfo), today,
          *retention_parameters(cfg))).fetchall()
    for case in unattended:
        previous=db.execute("""SELECT * FROM transfers WHERE case_id=%s
                            ORDER BY opened DESC,id DESC LIMIT 1""",(case["id"],)).fetchone()
        if not previous or previous["answered"] or not db.execute("""
            SELECT 1 FROM tasks WHERE case_id=%s AND staff_id=%s AND kind='reply' AND closed IS NULL
            UNION ALL SELECT 1 WHERE NOT EXISTS (
                SELECT 1 FROM tasks WHERE case_id=%s AND kind='reply' AND closed>=%s
            )
        """, (case["id"], case["owner"], case["id"], previous["opened"])).fetchone():
            continue
        case=db.execute("""UPDATE cases SET mode='waiting',owner=NULL,
                         assignment_version=assignment_version+1 WHERE id=%s RETURNING *""",
                        (case["id"],)).fetchone()
        db.execute("UPDATE tasks SET closed=now() WHERE case_id=%s AND closed IS NULL AND kind='reply'",(case["id"],))
        # The prior round and this one can share a transaction's now().
        transfer = db.execute("""
            INSERT INTO transfers(id,case_id,opened,requested,due_at,revision,basis_at,deadline_basis,wait_minutes)
            VALUES (%s,%s,GREATEST(clock_timestamp(), %s + interval '1 microsecond'),%s,%s,%s,%s,%s,%s)
            RETURNING *
        """, (uuid4(), case["id"], previous["opened"], previous["requested"], previous["due_at"],
              previous["revision"], previous["basis_at"], previous["deadline_basis"], previous["wait_minutes"])).fetchone()
        deliver_to_recipients(db, case, transfer, cfg, today)
    return issued


def change_availability(db, cfg, chat, text, is_button, *, thread=None):
    from .routing import queue

    action, _, nonce = text.partition(" ")
    if action not in ("/start", "/break", "/ready", "/resume"):
        return False

    def reply(body, markup=None):
        args = {"text": body}
        if markup:
            args["reply_markup"] = markup
        if thread is not None:
            args["message_thread_id"] = thread
        queue(db, "staff", chat, "sendMessage", args)

    calendar = cfg["work_calendar"]
    now = datetime.now(ZoneInfo(calendar["timezone"]))
    authorized = chat in cfg["staff"]["telegram_ids"]
    opening = check_opening(calendar, now)
    today = opening.date() if opening else now.date()
    if action == "/start":
        from .staff_navigation import filters

        reply("Служебное меню",
              {"keyboard": [[{"text": "▶️ Старт"}, *({"text": label} for label, _ in filters(db, chat, cfg))],
                            [{"text": "Карточка обращения"}]],
               "resize_keyboard": True, "is_persistent": True})
        reply("Добро пожаловать в служебный бот",
              readiness_markup(daily_check(db, chat, today) if authorized and opening else None))
        return True
    if not authorized:
        reply("У вас нет разрешения подтверждать рабочую смену.")
        return True
    if not opening:
        reply("Сейчас подтвердить или изменить смену нельзя по рабочему графику.")
        return True
    if action == "/ready":
        if not is_button:
            reply("Подтвердите выход кнопкой «Я на работе» в приветствии или в плановой проверке.")
            return True
        staff = db.execute("""
            SELECT checked,available FROM staff WHERE chat=%s AND check_date=%s AND check_nonce::text=%s FOR NO KEY UPDATE
        """, (chat, today, nonce)).fetchone()
        if not staff:
            reply("Эта проверка выхода недействительна. Откройте служебное меню через «Старт».")
            return True
        if staff["checked"] == today and staff["available"]:
            reply("Вы уже на работе")
            return True
        db.execute("UPDATE staff SET checked=%s,available=true WHERE chat=%s", (today, chat))
        response = "Вы на работе и можете принимать обращения"
    else:
        available = action == "/resume"
        staff = db.execute("SELECT available FROM staff WHERE chat=%s AND checked=%s FOR NO KEY UPDATE",
                           (chat, today)).fetchone()
        if not staff:
            reply("Сначала подтвердите выход кнопкой «Я на работе».")
            return True
        if staff["available"] == available:
            reply("Вы уже принимаете обращения." if available else "Новые обращения уже приостановлены.")
            return True
        db.execute("UPDATE staff SET available=%s WHERE chat=%s", (available, chat))
        response = "Вы на работе и можете принимать обращения" if available else "Работа завершена."

    button = ({"text": "Я на работе", "callback_data": f"/ready {daily_check(db, chat, today)}"} if action == "/break" else
              {"text": "Завершить работу", "callback_data": "/break"})
    reply(response, {"inline_keyboard": [[button]]})
    if action != "/break":
        deliver_pending(db, cfg, [chat])
    from .staff_navigation import refresh_shift
    refresh_shift(db, cfg, [chat])
    return True
