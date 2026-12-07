"""Staff actions within a single locked conversation."""
import re
from datetime import datetime
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

from psycopg.types.json import Jsonb

from .routing import (
    ensure_topic,
    handoff,
    public,
    staff_text,
    summary,
    tourist_turn_text,
    visible_message,
)
from .staff_access import administrator_chats
from .store import message

STAFF_COMMANDS = frozenset({
    "/take", "/transfer", "/accept", "/decline", "/withdraw", "/invite",
    "/ask", "/answer", "/internal", "/note", "/add",
    "/book", "/move", "/cancel", "/cancel-menu", "/cancel-reason", "/refuse", "/number", "/phone", "/return_staff",
    "/finish", "/history", "/ai", "/translate", "/translate-summary", "/translate-reply",
})


def current_staff(db, cfg):
    return set(cfg["staff"]["telegram_ids"]) | set(administrator_chats(db, cfg))


def staff_name(db, chat):
    if chat is None:
        return "Помощник"
    account = db.execute(
        "SELECT login FROM accounts WHERE telegram_chat=%s AND enabled AND NOT deleted",
        (chat,),
    ).fetchone()
    return account["login"] if account else f"Сотрудник {chat}"


def assignment_notice(db, case, chat, cfg):
    admin = chat in administrator_chats(db, cfg)
    label = (
        "A Viapol administrator is now with you." if admin else "A member of Viapol staff is now with you."
    ) if case["lang"] == "en" else (
        "Разговор продолжает администратор Виаполя." if admin else "Разговор продолжает сотрудник Виаполя."
    )
    public(db, case, "system", label)


def expire_invites(db, case, new_owner):
    siblings = db.execute(
        "UPDATE invitations SET state='expired' WHERE case_id=%s AND state='pending' RETURNING recipient",
        (case["id"],),
    ).fetchall()
    db.execute(
        "UPDATE tasks SET closed=now() WHERE case_id=%s AND kind='accept' AND closed IS NULL",
        (case["id"],),
    )
    if new_owner is not None:
        name = staff_name(db, new_owner)
        for sibling in siblings:
            if sibling["recipient"] != new_owner:
                staff_text(db, sibling["recipient"], case["id"], f"Диалог теперь ведёт {name}.")


def assign(db, case, chat, cfg):
    """The caller holds FOR UPDATE on the case before changing its owner."""
    old = case["owner"]
    db.execute("""UPDATE cases SET owner=%s,mode='human',assignment_version=assignment_version+1
               WHERE id=%s""", (chat, case["id"]))
    expire_invites(db, case, chat)
    pending = db.execute(
        "UPDATE tasks SET closed=now() WHERE case_id=%s AND kind='reply' AND closed IS NULL RETURNING urgent",
        (case["id"],),
    ).fetchall()
    if pending:
        db.execute("INSERT INTO tasks(case_id,staff_id,kind,urgent) VALUES(%s,%s,'reply',%s)",
                   (case["id"], chat, any(row["urgent"] for row in pending)))
    if old is not None and old != chat:
        staff_text(db, old, case["id"], f"Диалог теперь ведёт {staff_name(db, chat)}.")
    assignment_notice(db, case, chat, cfg)


def available_recipients(db, case, chat, cfg):
    today = datetime.now(ZoneInfo(cfg["work_calendar"]["timezone"])).date()
    return [row["chat"] for row in db.execute("""
        SELECT chat FROM staff
        WHERE chat<>%s AND chat=ANY(%s::bigint[]) AND checked=%s AND available
        ORDER BY chat
    """, (chat, cfg["staff"]["telegram_ids"], today))]


def invitations_menu(db, case, chat, cfg, label="Выберите получателя."):
    buttons = [
        [{"text": staff_name(db, recipient), "callback_data": f"/transfer {recipient}"}]
        for recipient in available_recipients(db, case, chat, cfg)
    ]
    for row in db.execute("""SELECT id,recipient FROM invitations WHERE case_id=%s
                           AND sender=%s AND state='pending' ORDER BY created_at,id""", (case["id"], chat)):
        name = staff_name(db, row["recipient"])
        buttons.append([{"text": f"Отозвать · {name}", "callback_data": f"/withdraw {row['id']}"}])
    staff_text(db, chat, case["id"], label if buttons else "Нет доступных сотрудников.", buttons)


def send_invitations(db, case, chat, arg, cfg):
    if not arg:
        invitations_menu(db, case, chat, cfg)
        return
    requested = re.split(r"\s*,\s*|\s+", arg)
    if not all(part.isdecimal() for part in requested):
        invitations_menu(db, case, chat, cfg)
        return
    recipients = set(map(int, requested))
    eligible = available_recipients(db, case, chat, cfg)
    if not recipients.issubset(eligible):
        invitations_menu(db, case, chat, cfg, "Один из выбранных сотрудников недоступен.")
        return
    shift = datetime.now(ZoneInfo(cfg["work_calendar"]["timezone"])).date()
    locked = db.execute("""
        SELECT chat FROM staff WHERE chat=ANY(%s::bigint[]) AND checked=%s AND available
        ORDER BY chat FOR SHARE
    """, (list(recipients), shift)).fetchall()
    if {row["chat"] for row in locked} != recipients:
        invitations_menu(db, case, chat, cfg, "Один из выбранных сотрудников недоступен.")
        return
    for recipient in sorted(recipients):
        old = db.execute("""
            SELECT id FROM invitations
            WHERE case_id=%s AND sender=%s AND recipient=%s AND version=%s AND state='pending'
        """, (case["id"], chat, recipient, case["assignment_version"])).fetchone()
        if old:
            continue
        invitation = uuid4()
        minutes = cfg["handoff"]["invitation_reminder_minutes"]
        db.execute("""
            INSERT INTO invitations(id,case_id,sender,recipient,version,reminder_due_at)
            VALUES(%s,%s,%s,%s,%s,now()+make_interval(mins=>%s))
        """, (invitation, case["id"], chat, recipient, case["assignment_version"], minutes))
        ensure_topic(db, case, recipient)
        en = case["lang"] == "en"
        text = summary(case, case["state"], "Accept handoff" if en else "Принять передачу")
        latest = db.execute("""SELECT body FROM messages WHERE case_id=%s AND author='tourist'
                             ORDER BY id DESC LIMIT 1""", (case["id"],)).fetchone()
        if latest:
            text += ("\nLatest question: " if en else "\nПоследний вопрос туриста: ") + tourist_turn_text(latest["body"], case["lang"])
        staff_text(db, recipient, case["id"], text, [[
            {"text": "Принять", "callback_data": f"/accept {invitation}"},
            {"text": "Отклонить", "callback_data": f"/decline {invitation}"},
        ]], translatable_summary=True)
        db.execute("INSERT INTO tasks(case_id,staff_id,kind) VALUES(%s,%s,'accept') ON CONFLICT DO NOTHING",
                   (case["id"], recipient))
    invitations_menu(db, case, chat, cfg, "Ведёте диалог до принятия приглашения.")


def change_invitation(db, case, chat, action, arg, cfg):
    try:
        ident = UUID(arg)
    except ValueError:
        return
    inv = db.execute("SELECT * FROM invitations WHERE id=%s AND case_id=%s FOR UPDATE",
                     (ident, case["id"])).fetchone()
    direction = "sender" if action == "/withdraw" else "recipient"
    if not inv or chat != inv[direction]:
        return
    if (inv["state"] != "pending" or inv["version"] != case["assignment_version"]
            or case["owner"] != inv["sender"]):
        staff_text(db, chat, case["id"], f"Приглашение закрыто. Диалог ведёт {staff_name(db, case['owner'])}.")
        return
    if action == "/accept":
        today = datetime.now(ZoneInfo(cfg["work_calendar"]["timezone"])).date()
        available = db.execute("SELECT 1 FROM staff WHERE chat=%s AND checked=%s AND available FOR SHARE",
                               (chat, today)).fetchone()
        if chat not in cfg["staff"]["telegram_ids"] or not available:
            staff_text(db, chat, case["id"], "Для принятия подтвердите смену и включите приём обращений.")
            invitations_menu(db, case, inv["sender"], cfg, "Получатель приглашения недоступен.")
            return
        db.execute("UPDATE invitations SET state='accepted' WHERE id=%s", (ident,))
        assign(db, case, chat, cfg)
        staff_text(db, chat, case["id"], "Теперь вы ведёте диалог.", [[
            {"text": "Переписка", "callback_data": "/history"}
        ]])
        return
    state = "withdrawn" if action == "/withdraw" else "declined"
    db.execute("UPDATE invitations SET state=%s WHERE id=%s", (state, ident))
    db.execute("UPDATE tasks SET closed=now() WHERE case_id=%s AND staff_id=%s AND kind='accept' AND closed IS NULL",
               (case["id"], inv["recipient"]))
    if action == "/withdraw":
        staff_text(db, inv["recipient"], case["id"], f"{staff_name(db, chat)} отозвал приглашение.")
    else:
        staff_text(db, inv["sender"], case["id"], f"{staff_name(db, chat)} отклонил приглашение.")


def remind_invitations(db):
    """Check assignment under the same lock as acceptance and withdrawal."""
    cases = db.execute("""
        SELECT c.id,c.owner,c.assignment_version FROM cases c
        WHERE EXISTS (SELECT FROM invitations i WHERE i.case_id=c.id AND i.state='pending'
                      AND i.reminded_at IS NULL AND i.reminder_due_at<=now())
        ORDER BY c.id FOR UPDATE OF c SKIP LOCKED
    """).fetchall()
    count = 0
    for case in cases:
        reminded = db.execute("""
            UPDATE invitations SET reminded_at=now()
            WHERE case_id=%s AND sender=%s AND version=%s AND state='pending'
              AND reminded_at IS NULL AND reminder_due_at<=now()
            RETURNING recipient,id
        """, (case["id"], case["owner"], case["assignment_version"])).fetchall()
        for row in reminded:
            name = staff_name(db, row["recipient"])
            staff_text(db, case["owner"], case["id"], f"{name} пока не принял передачу. Вы продолжаете вести диалог.", [[
                {"text": "Отозвать приглашение", "callback_data": f"/withdraw {row['id']}"}
            ]])
            count += 1
    return count


def internal_note(db, case, chat, action, arg, cfg):
    if action == "/note":
        if arg:
            message(db, case["id"], "staff_note", arg, False, chat)
            staff_text(db, chat, case["id"], "Заметка сохранена для команды.")
        else:
            staff_text(db, chat, case["id"], "Командная заметка: /note текст. Вопрос коллеге: /ask ID текст.")
        return
    slot, _, body = arg.partition(" ")
    if not slot.isdecimal() or not body:
        staff_text(db, chat, case["id"], "Укажите получателя и текст внутреннего сообщения.")
        return
    number = int(slot)
    if action == "/ask":
        if number == chat or number not in current_staff(db, cfg):
            staff_text(db, chat, case["id"], "Этот коллега недоступен.")
            return
        ident = message(db, case["id"], "staff_note", body, False, chat)
        task = db.execute("""
            INSERT INTO tasks(case_id,staff_id,kind,question) VALUES(%s,%s,%s,%s) RETURNING id
        """, (case["id"], number, f"colleague:{ident}", ident)).fetchone()
        ensure_topic(db, case, number)
        staff_text(db, number, case["id"], f"Вопрос от {staff_name(db, chat)} · ответ увидит только команда\n{body}", [[
            {"text": "Ответить коллеге", "callback_data": f"/answer {task['id']}"}
        ]])
        return
    if action == "/internal":
        # Preserve the previous operator command for selecting a colleague.
        question = db.execute("""
          SELECT t.id FROM tasks t JOIN messages m ON m.id=t.question
          WHERE t.case_id=%s AND t.staff_id=%s AND m.actor=%s AND t.closed IS NULL
          ORDER BY t.opened,t.id LIMIT 1
        """, (case["id"], chat, number)).fetchone()
        if not question:
            staff_text(db, chat, case["id"], "От этого коллеги нет открытого вопроса.")
            return
        number = question["id"]
    pending = db.execute("""
        SELECT t.id,m.actor FROM tasks t JOIN messages m ON m.id=t.question
        WHERE t.id=%s AND t.case_id=%s AND t.staff_id=%s AND t.closed IS NULL
        FOR UPDATE OF t
    """, (number, case["id"], chat)).fetchone()
    if not pending:
        staff_text(db, chat, case["id"], "Этот вопрос уже закрыт.")
        return
    db.execute("UPDATE tasks SET closed=now() WHERE id=%s", (number,))
    message(db, case["id"], "staff_note", body, False, chat)
    if pending["actor"] in current_staff(db, cfg):
        ensure_topic(db, case, pending["actor"])
        staff_text(db, pending["actor"], case["id"], f"Ответ от {staff_name(db, chat)} · только команда\n{body}")


def history(db, case, chat, cfg, cursor=""):
    from .staff_translation import message_translation_button

    before = int(cursor) if cursor.isdecimal() and len(cursor) < 19 else None
    limit = max(1, cfg["handoff"]["staff_history_page_size"])
    rows = db.execute("""
        SELECT id,author,body,actor FROM messages
        WHERE case_id=%s AND (%s::bigint IS NULL OR id<%s) AND (author!='draft' OR actor=%s)
        ORDER BY id DESC LIMIT %s
    """, (case["id"], before, before, chat, limit + 1)).fetchall()
    visible = rows[:limit]
    labels = {"tourist": "Турист", "ai": "Помощник", "system": "Виаполь", "staff": "Сотрудник",
              "admin": "Администратор", "staff_note": "Только команда", "draft": "Личный черновик"}
    lines = []
    for row in reversed(visible):
        label = labels.get(row["author"], row["author"])
        if row["actor"] and row["author"] in ("staff", "admin", "staff_note"):
            label += " · " + staff_name(db, row["actor"])
        lines.append(f"{label} · {visible_message(row, case['lang'])['body']}")
    text = "\n\n".join(lines)
    buttons = [[{"text": "Показать предыдущие", "callback_data": f"/history {visible[-1]['id']}"}]] if len(rows) > limit else []
    buttons.extend([message_translation_button(row["id"], tourist_turn_text(row["body"], case["lang"]), case["lang"])]
                   for row in reversed(visible) if row["author"] == "tourist")
    # All messages are plain text, split only for the Telegram transport limit.
    maximum = max(1, cfg["transport"]["message_characters"])
    for offset in range(0, max(1, len(text)), maximum):
        chunk = text[offset:offset + maximum] or "—"
        staff_text(db, chat, case["id"], chunk, buttons if offset + maximum >= len(text) else None)


def clear_human_tasks(db, case):
    db.execute("UPDATE tasks SET closed=now() WHERE case_id=%s AND kind='reply' AND closed IS NULL", (case["id"],))
    expire_invites(db, case, None)


def return_to_ai(db, case, cfg):
    terminal = case["mode"] == "closed"
    db.execute("""
        UPDATE cases SET owner=NULL,mode=%s,assignment_version=assignment_version+1 WHERE id=%s
    """, ("closed" if terminal else "ai", case["id"]))
    clear_human_tasks(db, case)
    label = "Back with the assistant." if case["lang"] == "en" else "Подбор снова ведёт помощник."
    public(db, case, "system", label)


def record_booking_event(db, case, chat, kind, details=None):
    db.execute("INSERT INTO booking_events(case_id,kind,actor,details) VALUES(%s,%s,%s,%s)",
               (case["id"], kind, chat, Jsonb(details or {})))


def close_case(db, case):
    db.execute("UPDATE cases SET mode='closed',assignment_version=assignment_version+1 WHERE id=%s", (case["id"],))
    clear_human_tasks(db, case)


def reason_menu(db, case, chat, action, cfg):
    reasons = cfg["team"]["rejection_reasons"]
    buttons = [[{"text": reason[:64], "callback_data": f"{action} {index}"}]
               for index, reason in enumerate(reasons)]
    buttons.append([{"text": "Без причины", "callback_data": f"{action} none"}])
    custom = "/cancel текст" if action == "/cancel-reason" else "/finish refused текст"
    staff_text(db, chat, case["id"], f"Выберите причину или укажите свою командой {custom}.", buttons)


def reason_value(arg, cfg):
    reasons = cfg["team"]["rejection_reasons"]
    if arg == "none":
        return ""
    if arg.isdecimal() and len(arg) < 8 and int(arg) < len(reasons):
        return reasons[int(arg)]
    return None


def finish(db, case, chat, arg, cfg, *, reason_selected=False):
    result, _, reason = arg.partition(" ")
    if not result:
        staff_text(db, chat, case["id"], "Выберите результат обращения.", [
            [{"text": "Бронь оформлена", "callback_data": "/book"}],
            [{"text": "Консультация завершена", "callback_data": "/finish consultation"}],
            [{"text": "Турист отказался", "callback_data": "/finish refused"}],
        ])
        return
    if result not in {"consultation", "refused"}:
        return
    if result == "refused" and not reason and not reason_selected:
        reason_menu(db, case, chat, "/refuse", cfg)
        return
    if case["mode"] == "closed":
        staff_text(db, chat, case["id"], "Обращение уже завершено.")
        return
    record_booking_event(db, case, chat, result,
                         {"reason": reason.strip()} if result == "refused" else {})
    close_case(db, case)
    text = "Консультация завершена." if result == "consultation" else "Отказ сохранён."
    staff_text(db, chat, case["id"], text)


def booking_action(db, case, chat, action, arg):
    notify = lambda text, buttons=None: staff_text(db, chat, case["id"], text, buttons)
    booking = db.execute("SELECT * FROM bookings WHERE case_id=%s", (case["id"],)).fetchone()
    active = booking is not None and booking["status"] != "cancelled"
    departure = case["state"].get("chosen")
    if action == "/book" and active:
        notify("Бронь уже оформлена.")
        return
    if action != "/book" and not active:
        notify("Нет действующей брони.")
        return
    if action in ("/book", "/move") and not departure:
        notify("Сначала выберите выезд.")
        return
    en = case["lang"] == "en"
    number = (booking or {}).get("number", "")
    old = booking["departure"] if booking else None
    if action == "/book":
        if not arg:
            notify("Укажите номер командой /book НОМЕР или подтвердите оформление без номера.", [[
                {"text": "Оформлена без номера", "callback_data": "/book -"},
            ]])
            return
        number = "" if arg == "-" else arg.strip()
        db.execute("""INSERT INTO bookings(case_id,status,number,departure) VALUES(%s,'booked',%s,%s)
                      ON CONFLICT(case_id) DO UPDATE SET status='booked',number=excluded.number,
                        departure=excluded.departure,reason=''""", (case["id"], number, Jsonb(departure)))
    elif action == "/move":
        if departure["key"] == old["key"]:
            notify("Нужен согласованный новый выезд.")
            return
        if not arg:
            buttons = [[{"text": "Номер пока неизвестен", "callback_data": "/move unknown"}]]
            if number:
                buttons.insert(0, [{"text": "Номер сохранился", "callback_data": "/move same"}])
            notify("Для нового номера отправьте /move new НОМЕР или выберите вариант.", buttons)
            return
        if arg == "same" and not number:
            notify("У прежней брони нет сохранённого номера.")
            return
        if arg == "unknown":
            number = ""
        elif arg.startswith("new ") and arg[4:].strip():
            number = arg[4:].strip()
        elif arg != "same":
            notify("Укажите тип номера: /move same, /move unknown или /move new НОМЕР.")
            return
        db.execute("UPDATE bookings SET status='moved',departure=%s,number=%s WHERE case_id=%s",
                   (Jsonb(departure), number, case["id"]))
    elif action == "/number":
        number = arg.strip()
        if not number:
            notify("Введите исправленный номер.")
            return
        if number == booking["number"]:
            return
        db.execute("UPDATE bookings SET number=%s WHERE case_id=%s", (number, case["id"]))
    else:
        db.execute("UPDATE bookings SET status='cancelled',reason=%s WHERE case_id=%s", (arg.strip(), case["id"]))
    actual = departure if action in ("/book", "/move") else old
    record_booking_event(db, case, chat, action[1:], {"previous": old, "departure": actual, "number": number})
    labels = {"/book": ("Бронь оформлена", "Booking confirmed"),
              "/move": ("Подтверждена новая бронь", "New booking confirmed"),
              "/number": ("Номер брони исправлен", "Booking number corrected"),
              "/cancel": ("Бронь отменена", "Booking cancelled")}
    if action == "/number" and not booking["number"]:
        labels["/number"] = ("Присвоен номер брони Виаполя", "Viapol booking number added")
    if action == "/move":
        label = "Previous booking released because it was moved" if en else "Исходная бронь снята в связи с переносом"
        public(db, case, "staff", f"{label} · {old['title']} · {old['date']}", actor=chat)
    body = f"{labels[action][en]} · {actual['title']} · {actual['date']}"
    if action != "/cancel" and number:
        label = "Viapol booking number" if en else "Номер брони Виаполя"
        body += f"\n{label}: {number}"
    public(db, case, "staff", body, actor=chat)
    if action != "/number":
        db.execute("UPDATE cases SET state=state-'move_requested'-'original_booking' WHERE id=%s", (case["id"],))
        close_case(db, case)


def command(db, case, chat, text, cfg):
    name, _, arg = text.partition(" ")
    if name not in STAFF_COMMANDS:
        return False
    admins = set(administrator_chats(db, cfg))
    if chat not in set(cfg["staff"]["telegram_ids"]) | admins:
        return True
    notify = lambda body: staff_text(db, chat, case["id"], body)
    if name == "/take":
        if not arg:
            notify("Откройте карточку диалога и нажмите «Взять диалог».")
        elif case["owner"] == chat and case["mode"] == "human":
            notify("Вы уже ведёте этот диалог.")
        elif arg != str(case["assignment_version"]):
            if case["owner"] is None:
                notify("Назначение уже изменилось. Откройте актуальную карточку диалога.")
            else:
                notify(f"Назначение уже изменилось. Диалог ведёт {staff_name(db, case['owner'])}.")
        elif case["owner"] != chat:
            assign(db, case, chat, cfg)
            notify("Вы ведёте этот диалог. Ответьте туристу в этой теме.")
        return True
    if name == "/add":
        if chat in admins and arg:
            label = "Viapol administrator" if case["lang"] == "en" else "Администратор Виаполя"
            ident = public(db, case, "admin", f"{label} · {arg}", actor=chat)
            from .questions import remember_confirmation
            remember_confirmation(db, case, arg, ident)
            if case["owner"] and case["owner"] != chat:
                staff_text(db, case["owner"], case["id"], f"Администратор Виаполя · {arg}")
        elif chat in admins:
            notify("Публичное сообщение туристу: /add текст.")
        return True
    if name in ("/accept", "/decline", "/withdraw"):
        change_invitation(db, case, chat, name, arg, cfg)
        return True
    if name == "/answer" and arg.isdecimal():
        notify(f"Ответ увидит только команда. Введите /answer {arg} текст.")
        return True
    if name in ("/ask", "/answer", "/internal", "/note"):
        internal_note(db, case, chat, name, arg, cfg)
        return True
    if name == "/history":
        history(db, case, chat, cfg, arg)
        return True
    if name in ("/translate", "/translate-summary"):
        from .staff_translation import staff_translation
        staff_translation(db, case, chat, name, arg, cfg)
        return True
    if case["owner"] != chat:
        notify("Для операции требуется ведущий.")
        return True
    if name == "/translate-reply":
        from .staff_translation import staff_translation
        staff_translation(db, case, chat, name, arg, cfg)
    elif name in ("/transfer", "/invite"):
        invitations_menu(db, case, chat, cfg) if name == "/invite" else send_invitations(db, case, chat, arg, cfg)
    elif name == "/phone":
        result = db.execute("""UPDATE transfers SET outcome='phone',answered=coalesce(answered,now())
                              WHERE id=(SELECT id FROM transfers WHERE case_id=%s ORDER BY opened DESC LIMIT 1)
                              AND outcome IS DISTINCT FROM 'phone'""", (case["id"],))
        if result.rowcount:
            clear_human_tasks(db, case)
            message(db, case["id"], "system", "Общение переведено в звонок.", False, chat)
            label = ("A Viapol team member will call you at the number you provided." if case["lang"] == "en"
                     else "Сотрудник Виаполя взял ваше обращение и перезвонит по указанному номеру.")
            public(db, case, "system", label)
    elif name == "/return_staff":
        if chat in admins:
            handoff(db, case, case["state"], "Завершить бронирование", cfg)
    elif name == "/ai":
        return_to_ai(db, case, cfg)
    elif name == "/finish":
        finish(db, case, chat, arg.strip(), cfg)
    elif name == "/cancel-menu":
        reason_menu(db, case, chat, "/cancel-reason", cfg)
    elif name == "/cancel-reason":
        reason = reason_value(arg, cfg)
        if reason is not None:
            booking_action(db, case, chat, "/cancel", reason)
    elif name == "/refuse":
        reason = reason_value(arg, cfg)
        if reason is not None:
            finish(db, case, chat, "refused " + reason, cfg, reason_selected=True)
    else:
        booking_action(db, case, chat, name, arg)
    return True


def public_reply(db, case, chat, text, cfg):
    """Route a staff response after locking the case and verifying the recipient."""
    if chat not in current_staff(db, cfg):
        return
    if case["owner"] not in (None, chat):
        message(db, case["id"], "draft", text, False, chat)
        staff_text(db, chat, case["id"],
                   "Диалог уже ведёт другой сотрудник. Ваш ответ не отправлен. Черновик: " + text)
        return
    correcting_booking_answer = (
        case["mode"] in ("ai", "closed")
        and (case["owner"] == chat or case["state"].get("booking_answer_recipient") == chat)
        and db.execute("SELECT 1 FROM bookings WHERE case_id=%s AND status!='cancelled'",
                       (case['id'],)).fetchone()
    )
    if case["mode"] not in ("human", "waiting") and not correcting_booking_answer:
        return
    if case["owner"] is None or correcting_booking_answer:
        db.execute("""
            UPDATE cases SET mode='human',owner=%s,assignment_version=assignment_version+1
            WHERE id=%s
        """, (chat, case["id"]))
        expire_invites(db, case, chat)
    db.execute("UPDATE tasks SET closed=now() WHERE case_id=%s AND kind='reply' AND closed IS NULL",
               (case["id"],))
    en = case["lang"] == "en"
    admin = chat in administrator_chats(db, cfg)
    label = ("Viapol administrator" if admin else "Viapol staff") if en else (
        "Администратор Виаполя" if admin else "Сотрудник Виаполя")
    message_id = public(db, case, "admin" if admin else "staff", f"{label} · {text}", actor=chat)
    from .questions import remember_confirmation
    remember_confirmation(db, case, text, message_id)
