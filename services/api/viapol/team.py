"""Staff actions within a single locked conversation."""
from datetime import datetime
from zoneinfo import ZoneInfo

from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict, Field, validate_call

from .routing import (
    TRANSLATION_ACTIONS,
    communication_language,
    ensure_topic,
    public,
    staff_text,
    visible_message,
)
from .staff_access import administrator_chats
from .store import message

STAFF_COMMANDS = frozenset({
    "/take", "/transfer", "/note", "/book", "/book-confirm", "/phone",
    "/history", "/ai",
}) | TRANSLATION_ACTIONS
RETIRED_COMMANDS = frozenset({
    "/accept", "/decline", "/withdraw", "/invite", "/ask", "/answer", "/internal", "/add",
    "/move", "/cancel", "/cancel-menu", "/cancel-reason", "/refuse", "/number", "/return_staff", "/finish",
})


class TransferSelection(BaseModel):
    model_config = ConfigDict(extra="forbid")
    recipient: int = Field(gt=0, lt=2**63)
    version: int = Field(ge=0, lt=2**63)


def current_staff(db, cfg):
    return set(cfg["staff"]["telegram_ids"]) | set(administrator_chats(db, cfg))


def can_take(db, case, chat, cfg):
    if case["mode"] not in ("waiting", "human") or case["owner"] == chat:
        return False
    if chat in administrator_chats(db, cfg):
        return True
    if case["mode"] != "waiting" or case["owner"] is not None or chat not in cfg["staff"]["telegram_ids"]:
        return False
    today = datetime.now(ZoneInfo(cfg["work_calendar"]["timezone"])).date()
    return bool(db.execute("SELECT 1 FROM staff WHERE chat=%s AND checked=%s AND available",
                           (chat, today)).fetchone())


def refresh_case(db, case, cfg):
    from .staff_navigation import refresh_cards

    refresh_cards(db, case["id"], None, cfg)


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
    ) if communication_language(case) == "en" else (
        "Разговор продолжает администратор Виаполя." if admin else "Разговор продолжает сотрудник Виаполя."
    )
    public(db, case, "system", label)


def assign(db, case, chat, cfg, *, announce=True):
    """The caller holds FOR UPDATE on the case before changing its owner."""
    old = case["owner"]
    assigned = db.execute("""
        UPDATE cases SET owner=%s,mode='human',assignment_version=assignment_version+1
        WHERE id=%s RETURNING *
    """, (chat, case["id"])).fetchone()
    pending = db.execute(
        "UPDATE tasks SET closed=now() WHERE case_id=%s AND kind='reply' AND closed IS NULL",
        (case["id"],),
    ).rowcount
    waits = db.execute("""
        SELECT answered IS NULL AS pending FROM transfers WHERE case_id=%s ORDER BY opened DESC,id DESC LIMIT 1
    """, (case["id"],)).fetchone()
    if pending or waits and waits["pending"]:
        db.execute("INSERT INTO tasks(case_id,staff_id,kind) VALUES(%s,%s,'reply')",
                   (case["id"], chat))
    if old is not None and old != chat:
        staff_text(db, old, case["id"], f"Диалог теперь ведёт {staff_name(db, chat)}.")
    if announce:
        assignment_notice(db, case, chat, cfg)
    refresh_case(db, assigned, cfg)
    return assigned


def available_recipients(db, chat, cfg):
    today = datetime.now(ZoneInfo(cfg["work_calendar"]["timezone"])).date()
    return [row["chat"] for row in db.execute("""
        SELECT chat FROM staff WHERE chat<>%s AND chat=ANY(%s::bigint[]) AND checked=%s AND available
        ORDER BY chat
    """, (chat, cfg["staff"]["telegram_ids"], today))]


def transfer_menu(db, case, chat, cfg, label="Выберите сотрудника."):
    buttons = [
        [{"text": staff_name(db, recipient), "callback_data": f"/transfer {recipient} {case['assignment_version']}"}]
        for recipient in available_recipients(db, chat, cfg)
    ]
    message = label if buttons else "Нет доступных сотрудников."
    staff_text(db, chat, case["id"], message, buttons)


def transfer(db, case, chat, arg, cfg):
    if case["owner"] != chat or case["mode"] != "human":
        staff_text(db, chat, case["id"], f"Диалог ведёт {staff_name(db, case['owner'])}. Передача недоступна.")
        return
    if arg in ("", str(case["assignment_version"])):
        transfer_menu(db, case, chat, cfg)
        return
    fields = arg.split()
    if len(fields) != 2 or not all(token.isascii() and token.isdecimal() and len(token) < 19 for token in fields):
        staff_text(db, chat, case["id"], "Откройте актуальный список «На сотрудника».")
        return
    recipient, version = map(int, fields)
    if not recipient or version != case["assignment_version"]:
        staff_text(db, chat, case["id"], f"Назначение уже изменилось. Диалог ведёт {staff_name(db, case['owner'])}.")
        return
    selection = TransferSelection(recipient=recipient, version=version)
    today = datetime.now(ZoneInfo(cfg["work_calendar"]["timezone"])).date()
    if selection.recipient == chat or not db.execute("""
        SELECT chat FROM staff WHERE chat=%s AND chat=ANY(%s::bigint[]) AND checked=%s AND available FOR SHARE
    """, (selection.recipient, cfg["staff"]["telegram_ids"], today)).fetchone():
        transfer_menu(db, case, chat, cfg, "Сотрудник недоступен. Выберите другого получателя.")
        return
    assigned = assign(db, case, selection.recipient, cfg)
    latest = db.execute("SELECT * FROM transfers WHERE case_id=%s ORDER BY opened DESC,id DESC LIMIT 1",
                        (case["id"],)).fetchone()
    ensure_topic(db, assigned, selection.recipient)
    from .routing import transfer_summary

    request = latest["requested"] if latest else "Продолжить диалог"
    body = transfer_summary(db, assigned, request, latest["due_at"] if latest else None, cfg)
    staff_text(db, selection.recipient, assigned["id"], body,
               [[{"text": "Переписка", "callback_data": "/history"}]])
    from .staff_navigation import case_card

    case_card(db, assigned, selection.recipient, cfg)


def history(db, case, chat, cfg, cursor=""):
    before = int(cursor) if cursor.isdecimal() and len(cursor) < 19 else None
    limit = max(1, cfg["handoff"]["staff_history_page_size"])
    rows = db.execute("""
        SELECT id,author,body,actor,editor_facts IS NOT NULL AS has_editor_facts,
            (SELECT q.id FROM kb_queries q WHERE q.answer_message=messages.id AND q.selected IS NOT NULL
             ORDER BY q.started DESC,q.id DESC LIMIT 1) AS knowledge_basis
        FROM messages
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
    for row in reversed(visible):
        if row["knowledge_basis"]:
            buttons.append([{"text": f"Основание ответа №{row['id']}",
                             "callback_data": f"/kbsource {row['knowledge_basis']}"}])
        if row["has_editor_facts"]:
            buttons.append([{"text": f"Факты редактора к ответу №{row['id']}",
                             "callback_data": f"/editor-facts {row['id']}"}])
    send_private_text(db, case, chat, cfg, text, buttons)


def send_private_text(db, case, chat, cfg, text, buttons=None):
    # All messages are plain text, split only for the Telegram transport limit.
    maximum = max(1, cfg["transport"]["message_characters"])
    for offset in range(0, max(1, len(text)), maximum):
        chunk = text[offset:offset + maximum] or "—"
        staff_text(db, chat, case["id"], chunk, buttons if offset + maximum >= len(text) else None)


def clear_human_tasks(db, case):
    db.execute("UPDATE tasks SET closed=now() WHERE case_id=%s AND kind='reply' AND closed IS NULL", (case["id"],))


def return_to_ai(db, case, cfg):
    terminal = case["mode"] == "closed"
    db.execute("""
        UPDATE cases SET owner=NULL,mode=%s,assignment_version=assignment_version+1 WHERE id=%s
    """, ("closed" if terminal else "ai", case["id"]))
    clear_human_tasks(db, case)
    label = "Back with the assistant." if communication_language(case) == "en" else "Подбор снова ведёт помощник."
    public(db, case, "system", label)
    refresh_case(db, case, cfg)


def confirm_booking(db, case, chat, name, arg):
    existing = db.execute("SELECT 1 FROM bookings WHERE case_id=%s AND status!='cancelled'", (case["id"],)).fetchone()
    if existing:
        staff_text(db, chat, case["id"], "Бронь уже оформлена.")
        return
    chosen = case["state"].get("chosen")
    if not chosen:
        staff_text(db, chat, case["id"], "В обращении нет выбранного выезда.")
        return
    version = f"{case['assignment_version']} {case['selection_version']}"
    if name == "/book" and arg in ("", version):
        staff_text(db, chat, case["id"], "Подтвердите, что бронь уже оформлена в рабочей системе Виаполя.", [[
            {"text": "Подтвердить оформление", "callback_data": f"/book-confirm {version}"},
        ]])
    elif name == "/book-confirm" and arg == version:
        db.execute("""
            INSERT INTO bookings(case_id,status,departure) VALUES(%s,'booked',%s)
            ON CONFLICT(case_id) DO UPDATE SET status='booked',departure=excluded.departure,number='',reason=''
        """, (case["id"], Jsonb(chosen)))
        db.execute("INSERT INTO booking_events(case_id,kind,actor,details) VALUES(%s,'book',%s,%s)",
                   (case["id"], chat, Jsonb({"departure": chosen})))
        db.execute("""
            UPDATE transfers SET outcome='booked',answered=now() WHERE id=(
                SELECT id FROM transfers WHERE case_id=%s ORDER BY opened DESC,id DESC LIMIT 1)
                AND answered IS NULL
        """, (case["id"],))
        clear_human_tasks(db, case)
        staff_text(db, chat, case["id"], "Бронь оформлена. Результат сохранён.")
    else:
        staff_text(db, chat, case["id"], "Для фиксации откройте актуальную карточку и подтвердите оформление.")


def phone(db, case, chat):
    result = db.execute("""
        UPDATE transfers SET outcome='phone',answered=COALESCE(answered,now()) WHERE id=(
            SELECT id FROM transfers WHERE case_id=%s ORDER BY opened DESC,id DESC LIMIT 1)
            AND outcome IS DISTINCT FROM 'phone'
    """, (case["id"],))
    if result.rowcount:
        clear_human_tasks(db, case)
        label = "Moved to a phone call." if communication_language(case) == "en" else "Переведено в звонок."
        public(db, case, "system", label)
    staff_text(db, chat, case["id"], "Переведено в звонок." if result.rowcount else "Обращение уже переведено в звонок или не ожидает ответа.")


@validate_call(config=ConfigDict(strict=True), validate_return=True)
def note_body(text: str) -> str:
    prefix = "(служ):"
    while text.startswith(prefix):
        text = text.removeprefix(prefix).lstrip()
    return f"{prefix} {text}"


def capture_note(db, case, chat, text, cfg, *, explicit=False):
    """Consume the prompt and store its private answer in the same transaction."""
    saved = db.execute("""
        UPDATE topics SET awaiting_note=false
        WHERE staff_id=%s AND case_id=%s AND thread IS NOT NULL AND (awaiting_note OR %s)
        RETURNING case_id
    """, (chat, case["id"], explicit)).fetchone()
    if not saved:
        return False
    body = note_body(text)
    message(db, case["id"], "staff_note", body, False, chat)
    send_private_text(db, case, chat, cfg, body + "\n\nСлужебное сообщение сохранено.")
    return True


def command(db, case, chat, text, cfg):
    name, _, arg = text.partition(" ")
    admins = set(administrator_chats(db, cfg))
    if chat not in set(cfg["staff"]["telegram_ids"]) | admins:
        return name in STAFF_COMMANDS or name in RETIRED_COMMANDS

    def notify(body):
        staff_text(db, chat, case["id"], body)

    if name in RETIRED_COMMANDS:
        notify("Действие больше недоступно. Откройте актуальную карточку обращения.")
    elif name == "/take":
        if case["owner"] == chat and case["mode"] == "human":
            notify("Вы уже ведёте этот диалог.")
        elif not arg:
            notify("Откройте карточку диалога и нажмите «Взять диалог».")
        elif arg != str(case["assignment_version"]):
            if case["owner"] is None:
                notify("Назначение уже изменилось. Откройте актуальную карточку диалога.")
            else:
                notify(f"Назначение уже изменилось. Диалог ведёт {staff_name(db, case['owner'])}.")
        elif can_take(db, case, chat, cfg):
            assign(db, case, chat, cfg)
            notify("Вы ведёте этот диалог. Ответьте туристу в этой теме.")
        else:
            notify(f"Взять диалог сейчас нельзя. Диалог ведёт {staff_name(db, case['owner'])}.")
    elif name == "/note":
        if arg.strip():
            capture_note(db, case, chat, arg.strip(), cfg, explicit=True)
        elif db.execute("""
            UPDATE topics SET awaiting_note=true
            WHERE staff_id=%s AND case_id=%s AND thread IS NOT NULL
        """, (chat, case["id"])).rowcount:
            notify("Введите служебное сообщение в этой теме. Следующий текст увидит только команда.")
    elif name == "/history":
        history(db, case, chat, cfg, arg)
    elif name in TRANSLATION_ACTIONS:
        notify("Перевод отключён. Ответьте туристу самостоятельно.")
    elif name == "/transfer":
        transfer(db, case, chat, arg, cfg)
    elif name not in STAFF_COMMANDS:
        return False
    elif case["owner"] != chat or case["mode"] != "human":
        notify("Для операции требуется действующий ведущий.")
    elif name == "/phone" and arg in ("", str(case["assignment_version"])):
        phone(db, case, chat)
        refresh_case(db, case, cfg)
    elif name == "/ai" and arg in ("", str(case["assignment_version"])):
        return_to_ai(db, case, cfg)
        notify("Диалог возвращён помощнику.")
    elif name in ("/book", "/book-confirm"):
        confirm_booking(db, case, chat, name, arg)
        refresh_case(db, case, cfg)
    else:
        notify("Откройте актуальную карточку обращения.")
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
    if case["mode"] not in ("human", "waiting"):
        staff_text(db, chat, case["id"], "Обращение сейчас не передано сотруднику. Ответ не отправлен.")
        return
    if case["owner"] is None:
        if not can_take(db, case, chat, cfg):
            staff_text(db, chat, case["id"], "Подтвердите доступность для приёма свободного обращения.")
            return
        assign(db, case, chat, cfg, announce=False)
    db.execute("UPDATE tasks SET closed=now() WHERE case_id=%s AND kind='reply' AND closed IS NULL",
               (case["id"],))
    en = case["lang"] == "en"
    admin = chat in administrator_chats(db, cfg)
    label = ("Viapol administrator" if admin else "Viapol staff") if en else (
        "Администратор Виаполя" if admin else "Сотрудник Виаполя")
    message_id = public(db, case, "admin" if admin else "staff", f"{label} · {text}", actor=chat)
    from .questions import remember_confirmation
    remember_confirmation(db, case, text, message_id)
    refresh_case(db, case, cfg)
