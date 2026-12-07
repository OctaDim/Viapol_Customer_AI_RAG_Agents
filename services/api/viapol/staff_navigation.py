"""Staff lists and explicit selection and confirmation for texts outside a topic."""
import re
from uuid import UUID, uuid4

from psycopg.types.json import Jsonb

from .delivery import CASE_NOT_EXPIRED, retention_parameters
from .routing import (
    ensure_topic,
    handoff_request_text,
    queue,
    tourist_turn_text,
    visible_message,
)
from .staff_access import administrator_chats
from .store import config
from .team import current_staff, public_reply, staff_name


def private_message(db, chat, text, buttons=None, *, thread=None):
    args = {"text": text}
    if buttons:
        args["reply_markup"] = {"inline_keyboard": buttons}
    if thread is not None:
        args["message_thread_id"] = thread
    queue(db, "staff", chat, "sendMessage", args)


def route(case):
    profile = case["state"]
    return (profile.get("chosen") or {}).get("title") or profile.get("route") or "Виаполь"


def status(db, case, viewer):
    pending = db.execute("""
        SELECT 1 FROM tasks WHERE case_id=%s AND staff_id=%s AND closed IS NULL LIMIT 1
    """, (case["id"], viewer)).fetchone()
    if pending:
        return "Нужен ваш ответ"
    if case["mode"] == "ai":
        return "Отвечает помощник"
    if case["mode"] == "waiting":
        return "Нужен сотрудник"
    if case["mode"] == "closed":
        return "Завершено"
    return f"Ведёт {staff_name(db, case['owner'])}"


def case_card(db, case, chat, cfg, *, existing_only=False):
    from .staff_translation import message_translation_button

    if not existing_only:
        ensure_topic(db, case, chat)
    topic = db.execute("""
        SELECT card_message,card_outbox,card_payload FROM topics
        WHERE staff_id=%s AND case_id=%s FOR UPDATE
    """, (chat, case["id"])).fetchone()
    if not topic or (existing_only and not (topic["card_message"] or topic["card_outbox"])):
        return
    title = route(case)
    lines = [f"№{case['id']} · {title}", status(db, case, chat),
             f"Ведущий: {staff_name(db, case['owner'])}"]
    selected = case["state"].get("chosen")
    if selected:
        lines.append(f"Выбранный выезд: {selected['title']} · {selected['date']}")
    confirmations = case["state"].get("confirmed_conditions", {}).values()
    latest = max(confirmations, key=lambda item: item.get("message", 0), default=None)
    if latest:
        lines.append("Последнее подтверждённое условие: " + latest["text"])
    message = db.execute("""
        SELECT id,body FROM messages WHERE case_id=%s AND author='tourist' ORDER BY id DESC LIMIT 1
    """, (case["id"],)).fetchone()
    latest_text = tourist_turn_text(message["body"], case["lang"]) if message else None
    if latest_text:
        lines.append("Последнее сообщение туриста: " + latest_text)
    waits = db.execute("""
        SELECT t.staff_id,t.kind,m.author,m.body FROM tasks t LEFT JOIN messages m ON m.id=t.question
        WHERE t.case_id=%s AND t.closed IS NULL ORDER BY t.opened,t.id
    """, (case["id"],)).fetchall()
    if waits:
        values = [f"{staff_name(db, task['staff_id'])} — {task_label(task['kind'])}" for task in waits]
        lines.append("Ожидается: " + ", ".join(values))
        question = next((visible_message(task, case["lang"])["body"] for task in waits if task["body"]), None)
        if not question and any(task["kind"] == "reply" for task in waits):
            question = latest_text
        if not question and case["mode"] == "waiting":
            handoff = db.execute("SELECT requested FROM transfers WHERE case_id=%s ORDER BY opened DESC,id DESC LIMIT 1",
                                 (case["id"],)).fetchone()
            if handoff:
                question = handoff_request_text(case, case["state"], handoff["requested"])
        if question:
            lines.append("Открытый вопрос: " + question)
    pending = db.execute("""
        SELECT recipient FROM invitations WHERE case_id=%s AND state='pending' ORDER BY created_at,id
    """, (case["id"],)).fetchall()
    if pending:
        lines.append("Ожидается принятие: " + ", ".join(staff_name(db, row["recipient"]) for row in pending))
    buttons = [[{"text": "Переписка", "callback_data": "/history"},
                {"text": "Внутренняя заметка", "callback_data": "/note"}],
               [{"text": "Перевести резюме", "callback_data": "/translate-summary"}]]
    if latest_text:
        buttons.append([message_translation_button(message["id"], latest_text, case["lang"])])
    if case["owner"] != chat:
        buttons.append([{"text": "Взять диалог", "callback_data": f"/take {case['assignment_version']}"}])
    else:
        buttons.extend([
            [{"text": "Передать другому сотруднику", "callback_data": "/transfer"}],
            [{"text": "Переведено в звонок", "callback_data": "/phone"},
             {"text": "Завершить обращение", "callback_data": "/finish"}],
            [{"text": "Вернуть помощнику", "callback_data": "/ai"},
             {"text": "Перевести ответ", "callback_data": "/translate-reply"}],
        ])
        booking = db.execute("SELECT status FROM bookings WHERE case_id=%s", (case["id"],)).fetchone()
        if booking and booking["status"] != "cancelled":
            buttons.append([{"text": "Перенос оформлен", "callback_data": "/move"},
                            {"text": "Бронь отменена", "callback_data": "/cancel-menu"}])
    if chat in administrator_chats(db, cfg):
        buttons.append([{"text": "Добавить сообщение туристу", "callback_data": "/add"}])
        if case["owner"] == chat:
            buttons.append([{"text": "Передать сотрудникам для бронирования", "callback_data": "/return_staff"}])
    payload = {"text": "\n\n".join(lines)[:cfg["transport"]["message_characters"]],
               "reply_markup": {"inline_keyboard": buttons}}
    if topic["card_payload"] == payload:
        return
    pending = topic["card_outbox"]
    if topic["card_message"]:
        queue(db, "staff", chat, "editMessageText",
              payload | {"message_id": topic["card_message"]}, case["id"], True)
    elif not pending:
        pending = queue(db, "staff", chat, "sendMessage", payload, case["id"], True)
    db.execute("UPDATE topics SET card_outbox=%s,card_payload=%s WHERE staff_id=%s AND case_id=%s",
               (pending, Jsonb(payload), chat, case["id"]))


def acknowledge_card(db, command, message_id):
    if command["bot"] != "staff" or not command["case_id"] or command["method"] != "sendMessage":
        return False
    topic = db.execute("""
        UPDATE topics SET card_message=%s,card_outbox=NULL
        WHERE staff_id=%s AND case_id=%s AND card_outbox=%s RETURNING card_payload
    """, (message_id, command["target"], command["case_id"], command["id"])).fetchone()
    if not topic:
        return False
    queue(db, "staff", command["target"], "pinChatMessage", {"message_id": message_id, "disable_notification": True},
          command["case_id"], True)
    if topic["card_payload"] != command["args"]:
        queue(db, "staff", command["target"], "editMessageText",
              topic["card_payload"] | {"message_id": message_id}, command["case_id"], True)
    return True


def restore_card(db, command):
    """Recreate a removed card without letting a stale edit replace a newer one."""
    cleared = db.execute("""
        UPDATE topics SET card_message=NULL,card_payload=NULL
        WHERE staff_id=%s AND case_id=%s AND card_message=%s RETURNING case_id
    """, (command["target"], command["case_id"], command["args"].get("message_id"))).fetchone()
    if cleared:
        case = db.execute("SELECT * FROM cases WHERE id=%s", (cleared["case_id"],)).fetchone()
        if case:
            case_card(db, case, command["target"], config(db))


def refresh_cards(db, case_id, chats, cfg):
    if not chats:
        return
    case = db.execute("SELECT * FROM cases WHERE id=%s", (case_id,)).fetchone()
    if case:
        for chat in sorted(set(chats) - {None}):
            case_card(db, case, chat, cfg, existing_only=True)


def task_label(kind):
    return "Ответить коллеге" if kind.startswith("colleague:") else (
        "Принять передачу" if kind == "accept" else "Ответить туристу"
    )


def case_button(db, case, chat, label, cfg):
    username = cfg["channels"].get("staff_bot_username", "").removeprefix("@")
    if re.fullmatch(r"[A-Za-z0-9_]+", username):
        topic = db.execute("SELECT thread FROM topics WHERE staff_id=%s AND case_id=%s",
                           (chat, case["id"])).fetchone()
        if topic and topic["thread"]:
            return {"text": label[:64], "url": f"https://t.me/{username}/{topic['thread']}"}
    return {"text": label[:64], "callback_data": f"/open {case['id']}"}


def list_cases(db, chat, name, arg, cfg):
    limit = max(1, cfg["handoff"]["staff_history_page_size"])
    offset = int(arg) if arg.isdecimal() and len(arg) < 10 else 0
    buttons = []
    lines = []
    if name == "/all":
        records = db.execute(f"""
            SELECT c.* FROM cases c WHERE ({CASE_NOT_EXPIRED}) ORDER BY last_tourist DESC,id DESC LIMIT %s OFFSET %s
        """, (*retention_parameters(cfg), limit + 1, offset)).fetchall()
        heading = "Все диалоги"
        for case in records[:limit]:
            label = f"№{case['id']} · {route(case)}"
            lines.append(f"{label} · {staff_name(db, case['owner'])} · {status(db, case, chat)}")
            buttons.append([case_button(db, case, chat, label, cfg)])
    else:
        urgent = name == "/urgent"
        records = db.execute(f"""
            SELECT t.id AS task_id,t.kind,t.urgent,m.actor AS waiting_actor,c.*
            FROM tasks t JOIN cases c ON c.id=t.case_id
            LEFT JOIN messages m ON m.id=t.question
            WHERE t.staff_id=%s AND t.closed IS NULL AND (%s=false OR t.urgent) AND ({CASE_NOT_EXPIRED})
            ORDER BY t.opened,t.id LIMIT %s OFFSET %s
        """, (chat, urgent, *retention_parameters(cfg), limit + 1, offset)).fetchall()
        heading = "Нужен мой ответ · только срочные" if urgent else "Нужен мой ответ"
        for case in records[:limit]:
            label = f"№{case['id']} · {route(case)}"
            task = task_label(case["kind"])
            waiting = case["waiting_actor"]
            if waiting is not None:
                task += f" · ждёт {staff_name(db, waiting)}"
            elif case["kind"] == "accept":
                task += f" · ждёт {staff_name(db, case['owner'])}"
            else:
                task += " · ждёт турист"
            lines.append(f"{label} · " + ("Срочно · " if case["urgent"] else "") + task)
            buttons.append([case_button(db, case, chat, label, cfg)])
        buttons.append([{"text": "Все задачи" if urgent else "Только срочные",
                         "callback_data": "/queue" if urgent else "/urgent"}])
    if offset:
        buttons.append([{"text": "Предыдущие", "callback_data": f"{name} {max(0, offset - limit)}"}])
    if len(records) > limit:
        buttons.append([{"text": "Следующие", "callback_data": f"{name} {offset + limit}"}])
    buttons.append([{"text": "Нужен мой ответ", "callback_data": "/queue"},
                    {"text": "Все диалоги", "callback_data": "/all"}])
    private_message(db, chat, ("\n".join([heading, *lines]) if lines else heading + "\nПока пусто.")
                    [:cfg["transport"]["message_characters"]], buttons)


def save_draft(db, chat, text, cfg):
    ident = uuid4()
    db.execute("INSERT INTO staff_drafts(id,chat,body) VALUES(%s,%s,%s)", (ident, chat, text))
    cases = db.execute(f"""
        SELECT c.* FROM cases c JOIN topics t ON t.case_id=c.id AND t.staff_id=%s
        WHERE ((c.mode='human' AND c.owner=%s) OR c.mode='waiting') AND ({CASE_NOT_EXPIRED})
        ORDER BY c.last_tourist DESC,c.id DESC LIMIT %s
    """, (chat, chat, *retention_parameters(cfg), cfg["handoff"]["staff_history_page_size"])).fetchall()
    buttons = [[{"text": f"№{case['id']} · {route(case)}"[:64],
                 "callback_data": f"/draft {ident} {case['id']}"}] for case in cases]
    buttons.append([{"text": "Все диалоги", "callback_data": "/all"}])
    private_message(db, chat, "Черновик сохранён. Выберите тему, затем подтвердите отправку.", buttons)


def draft_action(db, chat, name, arg, cfg, *, thread=None):
    def reply(text, buttons=None):
        private_message(db, chat, text, buttons, thread=thread)

    identifier, _, choice = arg.partition(" ")
    try:
        ident = UUID(identifier)
    except ValueError:
        reply("Откройте черновик через служебное меню.")
        return
    if chat not in current_staff(db, cfg):
        reply("У вас нет доступа к черновикам служебного бота.")
        return
    draft = db.execute("SELECT * FROM staff_drafts WHERE id=%s AND chat=%s",
                       (ident, chat)).fetchone()
    if not draft:
        reply("Черновик недоступен.")
        return
    if draft["sent_at"] is not None:
        reply("Этот черновик уже отправлен.")
        return
    case_id = (int(choice) if choice.isdecimal() and len(choice) < 19 else None) if name == "/draft" else draft["case_id"]
    if case_id is None:
        reply("Выберите тему для черновика.")
        return
    case = db.execute(f"""
        SELECT c.* FROM cases c JOIN topics t ON t.case_id=c.id
        WHERE c.id=%s AND t.staff_id=%s AND t.thread IS NOT NULL AND ({CASE_NOT_EXPIRED}) FOR UPDATE OF c
    """, (case_id, chat, *retention_parameters(cfg))).fetchone()
    if not case or case["mode"] not in ("human", "waiting") or case["owner"] not in (None, chat):
        reply("Эта тема недоступна. Черновик сохранён.")
        return
    if name in ("/draft", "/edit-draft"):
        body = choice.strip() if name == "/edit-draft" else draft["body"]
        if not body or len(body) > cfg["transport"]["message_characters"]:
            reply("Укажите текст одного сообщения.")
            return
        result = db.execute("""
            UPDATE staff_drafts SET case_id=%s,assignment_version=%s,body=%s
            WHERE id=%s AND sent_at IS NULL RETURNING id
        """, (case["id"], case["assignment_version"], body, ident)).fetchone()
        if result:
            title = f"№{case['id']} · {route(case)}"
            reply(f"{title}\n\n{body}", [[
                {"text": f"Отправить в {title}"[:64], "callback_data": f"/send-draft {ident}"}
            ]])
        else:
            reply("Этот черновик уже отправлен.")
        return
    if draft["assignment_version"] != case["assignment_version"]:
        reply("Ведущий изменился. Черновик сохранён.")
        return
    sent = db.execute("""
        UPDATE staff_drafts SET sent_at=now()
        WHERE id=%s AND sent_at IS NULL AND case_id=%s AND assignment_version=%s
        RETURNING body
    """, (ident, case_id, case["assignment_version"])).fetchone()
    if sent:
        public_reply(db, case, chat, sent["body"], cfg)
        reply(f"Ответ отправлен в обращение №{case_id}.")
    else:
        reply("Этот черновик уже отправлен.")


def navigate(db, chat, text, thread, cfg):
    name, _, arg = text.partition(" ")
    if name in ("/queue", "/urgent", "/all"):
        list_cases(db, chat, name, arg, cfg)
    elif name == "/open":
        if arg.isdecimal() and len(arg) < 19:
            case = db.execute(f"SELECT c.* FROM cases c WHERE c.id=%s AND ({CASE_NOT_EXPIRED})",
                              (int(arg), *retention_parameters(cfg))).fetchone()
            if case:
                case_card(db, case, chat, cfg)
    elif name in ("/draft", "/send-draft", "/edit-draft"):
        draft_action(db, chat, name, arg, cfg, thread=thread)
    elif thread is None and not text.startswith("/"):
        save_draft(db, chat, text, cfg)
    else:
        return False
    return True
