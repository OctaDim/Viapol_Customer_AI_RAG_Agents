"""Staff lists and explicit selection and confirmation for texts outside a topic."""
import re
from uuid import UUID, uuid4

from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict, Field

from .delivery import CASE_NOT_EXPIRED, retention_parameters
from .routing import (
    STAFF_MENU_ICONS,
    departure_datetime,
    ensure_topic,
    handoff_request_text,
    queue,
    staff_text,
    tourist_turn_text,
    transfer_summary,
)
from .staff_access import administrator_chats
from .store import config
from .team import can_take, current_staff, public_reply, staff_name


def private_message(db, chat, text, buttons=None, *, thread=None, case_id=None):
    args = {"text": text}
    if buttons:
        args["reply_markup"] = {"inline_keyboard": buttons}
    if thread is not None:
        args["message_thread_id"] = thread
    queue(db, "staff", chat, "sendMessage", args, case_id)


def route(case):
    profile = case["state"]
    return (profile.get("chosen") or {}).get("title") or profile.get("route") or "Виаполь"


def status(db, case, viewer):
    if case["mode"] == "ai":
        return "Отвечает помощник"
    if case["mode"] == "waiting":
        return "Нужен сотрудник"
    if case["mode"] == "closed":
        return "Завершено"
    return f"Ведёт {staff_name(db, case['owner'])}"


class CardButton(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    text: str = Field(min_length=1, max_length=64)
    callback_data: str = Field(max_length=64, pattern=r"^/[a-z-]+(?: [0-9]+)*$")


class CardKeyboard(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    inline_keyboard: list[list[CardButton]] = Field(min_length=1)


class CaseCard(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    text: str = Field(min_length=1, max_length=4096)
    reply_markup: CardKeyboard


def card_content(db, case, cfg):
    title = route(case)
    lines = [f"№{case['id']} · {title}", status(db, case, None),
             f"Ведущий: {staff_name(db, case['owner'])}"]
    profile = case["state"]
    for field, label in (("people", "Участники"), ("start", "Начало"), ("end", "Окончание"),
                         ("duration_days", "Дней"), ("accommodation", "Размещение"),
                         ("departure_city", "Отправление"), ("earliest_departure", "Не раньше"),
                         ("special_conditions", "Пожелания"), ("interests", "Интересы")):
        if value := profile.get(field):
            lines.append(label + " · " + (", ".join(value) if isinstance(value, list) else str(value)))
    if budget := profile.get("budget"):
        lines.append(f"Бюджет · {budget['amount']} {budget['currency']}")
    selected = profile.get("chosen")
    if selected:
        lines.append(f"Выбранный выезд: {selected['title']} · {departure_datetime(selected)}")
    confirmations = case["state"].get("confirmed_conditions", {}).values()
    latest = max(confirmations, key=lambda item: item.get("message", 0), default=None)
    if latest:
        lines.append("Последнее подтверждённое условие: " + latest["text"])
    message = db.execute("""
        SELECT body FROM messages WHERE case_id=%s AND author='tourist' ORDER BY id DESC LIMIT 1
    """, (case["id"],)).fetchone()
    latest_text = tourist_turn_text(message["body"], case["lang"]) if message else None
    if latest_text:
        lines.append("Последнее сообщение туриста: " + latest_text)
    transfer = db.execute("""
        SELECT requested,answered,outcome FROM transfers WHERE case_id=%s ORDER BY opened DESC,id DESC LIMIT 1
    """, (case["id"],)).fetchone()
    awaiting_reply = case["owner"] is None or db.execute("""
        SELECT 1 FROM tasks WHERE case_id=%s AND staff_id=%s AND kind='reply' AND closed IS NULL
    """, (case["id"], case["owner"])).fetchone()
    if transfer and transfer["answered"] is None and awaiting_reply:
        question = (latest_text if case["owner"] is not None else None) or handoff_request_text(
            case, case["state"], transfer["requested"])
        lines.append("Открытый вопрос: " + question)
    booked = db.execute("SELECT 1 FROM bookings WHERE case_id=%s AND status!='cancelled'", (case["id"],)).fetchone()
    if booked:
        lines.append("Результат · Бронь оформлена")
    if transfer and transfer["outcome"] == "phone":
        lines.append("Способ обработки · Переведено в звонок")
    return "\n\n".join(lines)[:cfg["transport"]["message_characters"]], bool(selected and not booked)


def card_payload(db, case, chat, cfg, *, content=None):
    text, bookable = content or card_content(db, case, cfg)
    buttons = [
        [{"text": "Посмотреть всю переписку", "callback_data": "/history"}],
        [{"text": "Создать служебное сообщение", "callback_data": "/note"}],
    ]
    version = case["assignment_version"]
    if can_take(db, case, chat, cfg):
        buttons.append([{"text": "Взять диалог", "callback_data": f"/take {version}"}])
    elif case["mode"] == "waiting":
        text = f"№{case['id']} · Приём свободных обращений приостановлен."
    elif case["mode"] == "human" and case["owner"] == chat:
        buttons.extend([
            [{"text": "На сотрудника", "callback_data": f"/transfer {version}"},
             {"text": "В звонок", "callback_data": f"/phone {version}"}],
            [{"text": "На помощника", "callback_data": f"/ai {version}"}],
        ])
        if bookable:
            buttons.append([{"text": "Бронь оформлена", "callback_data": f"/book {version} {case['selection_version']}"}])
    return CaseCard(text=text,
                    reply_markup={"inline_keyboard": buttons}).model_dump()


def case_card(db, case, chat, cfg, *, existing_only=False):
    if chat not in current_staff(db, cfg):
        return
    if not existing_only:
        ensure_topic(db, case, chat)
    topic = db.execute("""
        SELECT card_message,card_outbox,card_payload FROM topics
        WHERE staff_id=%s AND case_id=%s FOR UPDATE
    """, (chat, case["id"])).fetchone()
    if not topic or (existing_only and not (topic["card_message"] or topic["card_outbox"])):
        return
    update_card(db, case, chat, topic, card_payload(db, case, chat, cfg))


def queue_edit(db, chat, ident, message, payload):
    queue(db, "staff", chat, "editMessageText", payload | {"card_edit": True, "message_id": message}, ident, True)


def update_card(db, case, chat, topic, payload):
    if topic["card_payload"] == payload:
        return
    pending = topic["card_outbox"]
    if topic["card_message"]:
        db.execute("""UPDATE outbox SET status='superseded'
                      WHERE bot='staff' AND target=%s AND case_id=%s AND method='editMessageText'
                        AND args->>'message_id'=%s AND status='ready' AND NOT send_started""",
                   (chat, case["id"], str(topic["card_message"])))
        queue_edit(db, chat, case["id"], topic["card_message"], payload)
    elif not pending:
        pending = queue(db, "staff", chat, "sendMessage", payload | {"staff_card": True}, case["id"], True)
    db.execute("UPDATE topics SET card_outbox=%s,card_payload=%s WHERE staff_id=%s AND case_id=%s",
               (pending, Jsonb(payload), chat, case["id"]))


def reconcile_staff_card_before_delivery(db, cmd, cfg, topic):
    chat, ident = cmd["target"], cmd["case_id"]
    args = cmd["args"]
    creation = cmd["id"] == topic["card_outbox"]
    targeted = args.get("staff_card") or args.get("card_edit") or cmd["method"] == "pinChatMessage"
    if not creation and targeted and (args.get("message_id") != topic["card_message"] or not topic["card_message"]):
        db.execute("UPDATE outbox SET status='superseded' WHERE id=%s", (cmd["id"],))
        return False
    if not creation and (cmd["method"] != "editMessageText" or args.get("message_id") != topic["card_message"]):
        return True
    case = db.execute("SELECT * FROM cases WHERE id=%s", (ident,)).fetchone()
    payload = card_payload(db, case, chat, cfg)
    if all(args.get(field) == value for field, value in payload.items()):
        return True
    if creation:
        db.execute("""UPDATE outbox SET args=%s,lease=NULL,deadline=NULL WHERE id=%s""",
                   (Jsonb(payload | {"staff_card": True}), cmd["id"]))
        db.execute("UPDATE topics SET card_payload=%s WHERE card_outbox=%s", (Jsonb(payload), cmd["id"]))
    else:
        db.execute("UPDATE outbox SET status='superseded' WHERE id=%s", (cmd["id"],))
        update_card(db, case, chat, topic, payload)
    return False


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
    if topic["card_payload"] != {k: v for k, v in command["args"].items() if k != "staff_card"}:
        queue_edit(db, command["target"], command["case_id"], message_id, topic["card_payload"])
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
    topics = db.execute("""
        SELECT staff_id,card_message,card_outbox,card_payload FROM topics
        WHERE case_id=%s AND (card_message IS NOT NULL OR card_outbox IS NOT NULL)
        AND (%s::bigint[] IS NULL OR staff_id=ANY(%s::bigint[]))
        ORDER BY staff_id FOR UPDATE
    """, (case_id, chats, chats)).fetchall()
    if not topics:
        return
    case = db.execute("SELECT * FROM cases WHERE id=%s", (case_id,)).fetchone()
    if not case:
        return
    staff = current_staff(db, cfg)
    content = card_content(db, case, cfg)
    for topic in topics:
        chat = topic["staff_id"]
        if chat in staff:
            update_card(db, case, chat, topic, card_payload(db, case, chat, cfg, content=content))


def refresh_shift(db, cfg, chats):
    if not chats:
        return
    for case in db.execute(f"""
        SELECT c.id FROM cases c WHERE c.mode='waiting' AND ({CASE_NOT_EXPIRED})
        AND EXISTS (SELECT FROM topics t WHERE t.case_id=c.id AND t.staff_id=ANY(%s::bigint[])
                    AND (card_message IS NOT NULL OR card_outbox IS NOT NULL))
        ORDER BY c.id FOR UPDATE OF c SKIP LOCKED
    """, (*retention_parameters(cfg), list(chats))).fetchall():
        refresh_cards(db, case["id"], chats, cfg)


def recover_topic(db, command):
    case = db.execute("SELECT * FROM cases WHERE id=%s", (command["case_id"],)).fetchone()
    latest = db.execute("SELECT requested,due_at FROM transfers WHERE case_id=%s ORDER BY opened DESC,id DESC LIMIT 1",
                        (case['id'],)).fetchone()
    chat = command["target"]
    queue(db, "staff", chat, "createForumTopic", {"name": f"№{case['id']} · {route(case)}"[:128]}, case["id"])
    # The replacement starts with the summary even when older jobs are waiting for retry.
    request = latest["requested"] if latest else "Продолжить диалог"
    text = transfer_summary(db, case, request, latest["due_at"] if latest else None, config(db))
    if command["transfer"]:
        ident = command["id"]
        db.execute("UPDATE outbox SET args=jsonb_set(args,'{text}',to_jsonb(%s::text)) WHERE id=%s", (text, ident))
    else:
        ident = staff_text(db, chat, case["id"], text, [[{"text": "Переписка", "callback_data": "/history"}]])
    db.execute("UPDATE outbox SET args=args || '{\"topic_recovery\":true}' WHERE id=%s", (ident,))


def case_button(db, case, chat, label, cfg):
    username = cfg["channels"].get("staff_bot_username", "").removeprefix("@")
    if re.fullmatch(r"[A-Za-z0-9_]+", username):
        topic = db.execute("SELECT thread FROM topics WHERE staff_id=%s AND case_id=%s",
                           (chat, case["id"])).fetchone()
        if topic and topic["thread"]:
            return {"text": label[:64], "url": f"https://t.me/{username}/{topic['thread']}"}
    return {"text": label[:64], "callback_data": f"/open {case['id']}"}


def filters(db, chat, cfg):
    middle = ("В работе", "/working") if chat in administrator_chats(db, cfg) else ("Мои", "/mine")
    return (("Ожидающие", "/waiting"), middle, ("Горячие", "/hot"))


def list_cases(db, chat, name, arg, cfg, *, thread=None):
    allowed = {command: label for label, command in filters(db, chat, cfg)}
    if name not in allowed:
        private_message(db, chat, "Этот фильтр недоступен. Выберите фильтр для вашей роли.",
                        [[{"text": label, "callback_data": command} for command, label in allowed.items()]], thread=thread)
        return
    limit = max(1, cfg["handoff"]["staff_history_page_size"])
    offset = int(arg) if arg.isascii() and arg.isdecimal() and len(arg) < 8 else 0
    admin = "/working" in allowed
    predicates = {
        "/waiting": "c.mode='waiting' AND c.owner IS NULL AND t.id IS NOT NULL",
        "/working": "c.mode='human' AND c.owner IS NOT NULL",
        "/mine": "c.mode='human' AND c.owner=%s",
        "/hot": "c.mode IN ('waiting','human') AND t.answered IS NULL AND t.due_at<=now()"
                " AND (c.owner IS NULL OR EXISTS (SELECT FROM tasks WHERE case_id=c.id AND staff_id=c.owner"
                " AND kind='reply' AND closed IS NULL))"
                + ("" if admin else " AND (c.owner=%s OR (c.owner IS NULL AND c.mode='waiting'))"),
    }
    params = (chat,) if name == "/mine" or (name == "/hot" and not admin) else ()
    records = db.execute(f"""
        SELECT c.* FROM cases c LEFT JOIN LATERAL (
            SELECT id,answered,due_at FROM transfers WHERE case_id=c.id ORDER BY opened DESC,id DESC LIMIT 1
        ) t ON true
        WHERE ({CASE_NOT_EXPIRED}) AND ({predicates[name]})
        ORDER BY t.due_at NULLS LAST,c.last_tourist DESC,c.id DESC LIMIT %s OFFSET %s
    """, (*retention_parameters(cfg), *params, limit + 1, offset)).fetchall()
    lines = [allowed[name]]
    buttons = []
    for case in records[:limit]:
        label = f"№{case['id']} · {route(case)}"
        lines.append(f"{label} · {status(db, case, chat)}")
        buttons.append([case_button(db, case, chat, label, cfg)])
    if offset:
        buttons.append([{"text": "Предыдущие", "callback_data": f"{name} {max(0, offset - limit)}"}])
    if len(records) > limit:
        buttons.append([{"text": "Следующие", "callback_data": f"{name} {offset + limit}"}])
    buttons.append([{"text": label, "callback_data": command} for command, label in allowed.items()])
    text = "\n".join(lines) if records else lines[0] + "\nПока пусто."
    private_message(db, chat, text[:cfg["transport"]["message_characters"]], buttons, thread=thread)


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
    buttons.append([{"text": label, "callback_data": command} for label, command in filters(db, chat, cfg)])
    private_message(db, chat, "Черновик сохранён. Выберите тему, затем подтвердите отправку.", buttons)


def draft_action(db, chat, name, arg, cfg, *, thread=None):
    def reply(text, buttons=None, *, case_id=None):
        private_message(db, chat, text, buttons, thread=thread, case_id=case_id)

    identifier, _, choice = arg.partition(" ")
    try:
        ident = UUID(identifier)
    except ValueError:
        reply("Откройте черновик через служебное меню.")
        return
    if chat not in current_staff(db, cfg):
        reply("У вас нет доступа к черновикам служебного бота.")
        return
    # Only the retired translator created a preview directly inside a topic.
    # Ordinary drafts use a private message even when their menu was reopened.
    draft = db.execute("""
        SELECT * FROM staff_drafts d WHERE d.id=%s AND d.chat=%s AND NOT EXISTS (
            SELECT FROM outbox o WHERE o.bot='staff' AND o.target=d.chat AND o.in_topic
              AND o.args #>> '{reply_markup,inline_keyboard,0,0,callback_data}' = '/send-draft ' || d.id::text
        )
    """, (ident, chat)).fetchone()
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
    if not case or (case["owner"] != chat and not (case["owner"] is None and can_take(db, case, chat, cfg))) or case["mode"] not in ("human", "waiting"):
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
            ]], case_id=case_id)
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
    for label, command in filters(db, chat, cfg):
        if text in (label, f"{STAFF_MENU_ICONS[label]} {label}"):
            text = command
            break
    name, _, arg = text.partition(" ")
    if name in ("/waiting", "/mine", "/working", "/hot", "/queue", "/urgent", "/all"):
        list_cases(db, chat, name, arg, cfg, thread=thread)
    elif name == "/open":
        case = None
        if arg.isascii() and arg.isdecimal() and len(arg) < 19:
            case = db.execute(f"""
                SELECT c.* FROM cases c WHERE c.id=%s AND ({CASE_NOT_EXPIRED}) AND (
                    c.owner=%s OR c.mode='waiting'
                    OR (%s AND c.mode='human')
                    OR EXISTS (SELECT FROM topics t WHERE t.case_id=c.id AND t.staff_id=%s))
                FOR UPDATE OF c
            """, (int(arg), *retention_parameters(cfg), chat, chat in administrator_chats(db, cfg), chat)).fetchone()
        if not case:
            private_message(db, chat, "Обращение недоступно.", thread=thread)
            return True
        case_card(db, case, chat, cfg)
        label = f"№{case['id']} · {route(case)}"
        link = case_button(db, case, chat, label, cfg)
        private_message(db, chat, f"Тема обращения {label}.", [[link]] if "url" in link else None, thread=thread)
    elif name in ("/draft", "/send-draft", "/edit-draft"):
        draft_action(db, chat, name, arg, cfg, thread=thread)
    elif thread is None and not text.startswith("/"):
        save_draft(db, chat, text, cfg)
    else:
        return False
    return True
