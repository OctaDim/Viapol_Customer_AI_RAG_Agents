import re
import uuid
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from . import assessment, company_facts, dialogue, programs, questions, tourist_wait
from .delivery import CASE_NOT_EXPIRED, retention_parameters
from .staff_access import administrator_chats
from .store import channel_case, config, message

PUBLIC_MENU = {
    "ru": ("▶️ Старт", "Мои обращения"),
    "en": ("▶️ Start", "My requests"),
}
STAFF_ICONS = {
    "/ready": "🟢", "/resume": "🟢", "/break": "⏸️", "/take": "👤",
    "/history": "💬", "/history-case": "💬", "/queue": "📥", "/all": "📋", "/urgent": "⚠️", "/open": "↗️",
    "/note": "📝", "/internal": "📝", "/add": "✉️", "/ask": "❓", "/answer": "💬",
    "/transfer": "🔁", "/phone": "☎️", "/ai": "🤖", "/book": "📅", "/book-confirm": "✅", "/retry": "🔄",
    "/waiting": "📥", "/mine": "👤", "/working": "👥", "/hot": "🔥",
    "/kbcheck": "🔎", "/kbedit": "📝", "/kbpublish": "📤", "/kbsource": "📄",
    "/draft": "📝", "/send-draft": "✉️", "/reply": "✉️", "/confirm": "✅",
}
STAFF_MENU_ICONS = {"Старт": "▶️", "▶️ Старт": "▶️", "Ожидающие": "📥", "Мои": "👤", "В работе": "👥",
                    "Горячие": "🔥", "Карточка обращения": "📋"}
TRANSLATION_ACTIONS = frozenset({"/translate", "/translate-summary", "/translate-reply"})


class StaffInput(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    chat: int = Field(gt=0, lt=2**63)
    sender: int = Field(gt=0, lt=2**63)
    thread: int | None = Field(gt=0, lt=2**63)
    text: str = Field(max_length=4096)


@dataclass
class StaffFeedback:
    chat: int
    thread: int | None
    case: int | None
    sent: bool = False
    fallback: str = "Действие недоступно. Откройте актуальную карточку обращения и попробуйте снова."


staff_feedback = ContextVar("staff_feedback", default=None)


def staff_button_icons(args):
    markup = args.get("reply_markup")
    if not markup:
        return args
    keyboard = "inline_keyboard" if "inline_keyboard" in markup else "keyboard"
    if keyboard not in markup:
        return args
    rows = []
    for row in markup[keyboard]:
        buttons = []
        for button in row:
            command = button.get("callback_data", "").partition(" ")[0]
            if command in TRANSLATION_ACTIONS:
                # Earlier deliveries may still be queued when translations are retired.
                continue
            icon = (STAFF_MENU_ICONS.get(button["text"], "▪️") if keyboard == "keyboard" else "↗️" if button.get("url")
                    else STAFF_ICONS.get(command, "▪️"))
            buttons.append(button if button["text"].startswith(icon + " ")
                           else button | {"text": icon + " " + button["text"]})
        if buttons:
            rows.append(buttons)
    return args | {"reply_markup": markup | {keyboard: rows}}


def departure_button_text(lang):
    return "I want to go" if lang == "en" else "Хочу поехать"


def tourist_turn_text(text, lang):
    if text.startswith("/fare accept "):
        return "Agree and contact staff" if lang == "en" else "Согласен на передачу"
    if text.startswith("/fare back "):
        return "Back to search" if lang == "en" else "Вернуться к подбору"
    if text.startswith("staff-question:"):
        return "Talk to Viapol staff" if lang == "en" else "Поговорить с сотрудником"
    if text.startswith("keep:"):
        return "Choose a trip" if lang == "en" else "Выбор поездки"
    return departure_button_text(lang) if text.startswith("pick:") else text


def visible_message(row, lang):
    if row["author"] == "staff_note":
        from .team import note_body
        return row | {"body": note_body(row["body"])}
    if row["author"] == "tourist":
        return row | {"body": tourist_turn_text(row["body"], lang)}
    return row


def queue(db, bot, chat, method, args, case=None, topic=False, transfer=None, selection_version=None, public_message=None, admin_summary=False):
    result=db.execute('INSERT INTO outbox(bot,target,method,args,case_id,in_topic,transfer,selection_version,public_message,admin_summary) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id',
               (bot,chat,method,Jsonb(args),case,topic,transfer,selection_version,public_message,admin_summary)).fetchone()
    db.execute("SELECT pg_notify('viapol_delivery','')")
    if (feedback := staff_feedback.get()) and bot == "staff" and chat == feedback.chat and method == "sendMessage":
        if topic:
            feedback.sent |= feedback.case is not None and case == feedback.case
        else:
            feedback.sent |= args.get("message_thread_id") == feedback.thread
    return result['id']


def public(db,c,author,body,buttons=None,selection_version=None,actor=None,*,primary_answer=False):
    actor = actor if actor is not None else c.get("owner") if author == "staff" else None
    ident = message(db,c['id'],author,body,actor=actor,primary_answer=primary_answer)
    origin = db.execute("SELECT origin_channel FROM cases WHERE id=%s", (c["id"],)).fetchone()
    if author in {"staff", "admin"} and origin["origin_channel"] == "telegram":
        from . import tourist_feedback
        tourist_feedback.clear_pending(db, c["id"])
    if author in {"staff", "admin"} and origin["origin_channel"] in {"pwa", "widget"}:
        from .delivery import record_public_delivery

        record_public_delivery(db, ident)
    for channel in db.execute("SELECT identity FROM channels WHERE kind='telegram' AND case_id=%s",(c['id'],)):
        if not telegram_public_message_allowed(db, ident, channel["identity"]):
            continue
        args={'text':body}
        if buttons:args['reply_markup']={'inline_keyboard':buttons}
        queue(db,'public',int(channel['identity']),'sendMessage',args,c['id'],
              selection_version=selection_version,public_message=ident)
    if author in {'staff', 'admin'}:
        for channel in db.execute("""
            SELECT c.origin_identity AS identity FROM cases c
            JOIN channels a ON a.kind='telegram' AND a.identity=c.origin_identity
            WHERE c.origin_channel='telegram' AND c.id=%s AND a.case_id<>%s
        """,(c['id'],c['id'])):
            if not telegram_public_message_allowed(db, ident, channel["identity"]):
                continue
            en = c['lang'] == 'en'
            number = str(c['id'])
            queue(db,'public',int(channel['identity']),'sendMessage',{
                'text': ('A new staff reply in conversation #' if en else 'Новый ответ сотрудника в диалоге №') + number,
                'reply_markup': {'inline_keyboard': [[{
                    'text': ('Open #' if en else 'Открыть №') + number,
                    'callback_data': '/switch ' + number,
                }]]},
            }, c['id'])
    return ident


def telegram_public_message_allowed(db, message_id, chat):
    from . import combined_itinerary
    permitted = db.execute("""
        SELECT 1 FROM messages m JOIN cases c ON c.id=m.case_id WHERE m.id=%s AND m.public
            AND c.origin_channel='telegram' AND c.origin_identity=%s
    """, (message_id, str(chat))).fetchone()
    if not permitted:
        return False
    if not (scope := db.execute("SELECT itinerary_id FROM combined_reply_scope WHERE message_id=%s",
                                (message_id,)).fetchone()):
        return True
    authorize = channel_case_authorizer(db, "telegram", str(chat), config(db))
    return combined_itinerary.can_read_scope(db, scope["itinerary_id"], authorize=authorize)


def staff_text(db,chat,case,text,buttons=None,transfer=None,admin_summary=False,*,forwarded_input=None):
    args={'text':text}
    if buttons:args['reply_markup']={'inline_keyboard':buttons}
    if forwarded_input is not None:
        args["forwarded_input"] = forwarded_input
    return queue(db,'staff',chat,'sendMessage',args,case,True,transfer,admin_summary=admin_summary)


def departure_datetime(card):
    return card["date"] + (" " + start if (start := programs.start_time(card)) else "")


def card_text(card,lang):
    en=lang=='en'
    from .pricing import explanation, visible_price
    availability = (("Places at the last check: " if en else "Мест при последней проверке: ") if card.get('cached')
                    else ("Published availability: " if en else "На сайте мест: "))
    price = visible_price(card, lang) if card.get("price") else ("Fare to be confirmed" if en else "Тариф уточняется")
    lines = [card['title'], card.get('route', card['title']), departure_datetime(card) + ' · ' + price,
             availability + (programs.availability(card.get('seats'), lang) or ('unconfirmed' if en else 'не подтверждено'))]
    if length := programs.duration_label(card, lang):
        lines.append(("Duration: " if en else "Длительность: ") + length)
    groups = card.get("party_availability", [])
    estimate = explanation(card.get("cost_estimate"), lang).strip() if not groups else ""
    if estimate:
        lines.append(estimate)
    for group in groups:
        status = {
            "available": ("мест достаточно", "enough places"),
            "unavailable": ("мест недостаточно", "too few places"),
            "unknown": ("количество мест не подтверждено", "availability is unconfirmed"),
        }[group["status"]][en]
        lines.append(f"{'For' if en else 'Для'} {group['people']}: {status}." +
                     explanation(group.get("cost_estimate"), lang))
    if card.get('cached'):lines.append(('Last checked: ' if en else 'Сохранённые данные от ')+card['checked'])
    return '\n'.join(lines)


def publish_departure_card(db, case, card, body, buttons, limits, selection_version):
    ident = message(db, case["id"], "ai", body)
    markup = {"reply_markup": {"inline_keyboard": buttons}}
    context = {"published_card": card}
    # Keep configured limits within the Bot API limits for plain text.
    caption_limit = min(limits["photo_caption_characters"], 1024)
    text_limit = max(1, min(limits["message_characters"], 4096))
    photo = card.get("photo")
    fits_caption = len(body) <= caption_limit
    parts = []
    remaining = body
    while len(remaining) > text_limit:
        # Keep the original whitespace and prefer a word boundary near the limit.
        end = max(remaining.rfind(" ", text_limit // 2, text_limit),
                  remaining.rfind("\n", text_limit // 2, text_limit)) + 1 or text_limit
        parts.append(remaining[:end])
        remaining = remaining[end:]
    parts.append(remaining)
    for channel in db.execute("SELECT identity FROM channels WHERE kind='telegram' AND case_id=%s", (case["id"],)):
        chat = int(channel["identity"])
        if not telegram_public_message_allowed(db, ident, chat):
            continue
        if photo:
            caption = body if fits_caption else body[:max(0, caption_limit - 1)].rstrip() + ("…" if caption_limit else "")
            args = context | {"photo": photo, "caption": caption, "card_photo": "full" if fits_caption else "preview"}
            queue(db, "public", chat, "sendPhoto", args | (markup if fits_caption else {}), case["id"],
                  selection_version=selection_version, public_message=ident)
        # For a complete caption these rows also provide the text-only fallback.
        # Acknowledging the photo cancels them before another worker can claim them.
        for index, text in enumerate(parts):
            args = context | {"text": text}
            queue(db, "public", chat, "sendMessage", args | (markup if index == len(parts) - 1 else {}), case["id"],
                  selection_version=selection_version, public_message=ident)
    return ident


def handoff_request_text(c, p, request):
    en = c["lang"] == "en"
    if request.startswith('pick:'):
        return 'Reserve this departure' if en else 'Зарезервировать выезд'
    return request


def summary(c, p, request):
    en = c['lang'] == 'en'
    card = p.get('chosen')
    contact = p.get("_inactivity_contact", {})
    contacts = []
    if p.get("phone") and contact.get("phone", True):
        contacts.append(p["phone"])
    if contact.get("username"):
        contacts.append("@" + contact["username"])
    lines = [
        ('Request: ' if en else 'Просьба: ') + handoff_request_text(c, p, request),
        f"№{c['id']} · " + (card['title'] if card else p.get('route', 'Виаполь')),
        ('Group: ' if en else 'Участники: ') + str(p.get('people', '?')),
        (('Contact: ' if en else 'Контакт: ') + " · ".join(contacts)) if contacts else (
            'No phone number provided' if en else 'Номер для звонка не указан'),
        card_text(card, c['lang']) if card else p.get('start', '—'),
    ]
    if sizes := p.get("party_sizes"):
        confirmed, possible = min(sizes), max(sizes)
        additional = possible - confirmed
        group = (f"{confirmed} confirmed, {additional} more may join." if en else
                 f"{confirmed} подтвердили, ещё {additional} могут присоединиться.")
        if len(sizes) > 2:
            group += (" Group sizes: " if en else " Варианты состава: ") + ", ".join(map(str, sizes)) + "."
        if date := p.get("party_decision_date"):
            group += (" Decision expected on " if en else " Срок решения — ") + date + "."
        group += (" Please verify whether participants can join later." if en else
                  " Уточнить возможность присоединиться позже.")
        lines.insert(3, group)
    if len(p.get("date_options", [])) > 1:
        dates = []
        for item in p["date_options"]:
            start, end = item["start"], item.get("end")
            if end is None:
                dates.append(("from " if en else "с ") + start)
            else:
                dates.append(start if start == end else start + " — " + end)
        lines.append(("Requested dates: " if en else "Желаемые даты: ") + ", ".join(dates))
    if addendum := p.get("handoff_addendum"):
        label = "Additional information already sent" if en else "Дополнение уже отправлено туристу"
        lines.append(label + "\n" + addendum)
    if p.get("budget"):
        budget = p["budget"]
        label = "Declared budget" if en else "Бюджет туриста"
        lines.append(f"{label}: {budget['amount']} {budget['currency']}")
    preferences = {
        "duration_days": ("Длительность поездки, дней", "Tour duration in days"),
        "interests": ("Интересы", "Interests"), "accommodation": ("Размещение", "Accommodation"),
        "departure_city": ("Место отправления", "Departure city"),
        "special_conditions": ("Пожелания", "Special requests"),
    }
    for name, labels in preferences.items():
        if value := p.get(name):
            text = ", ".join(value) if name == "interests" else str(value)
            lines.append(f"{labels[en]}: {text}")
    if change := p.get("fare_change"):
        lines.append(dialogue.fare_change_text(c, change["previous"], change["current"]))
        lines.append("The new fare has not been agreed." if en else "Новые условия пока не согласованы.")
    if change := p.get("agreed_fare_change"):
        lines.append(dialogue.fare_change_text(c, change["previous"], change["current"]))
    if card and card.get("checked"):
        source = card.get("source") or card.get("url", "")
        lines.append(("Source and time checked: " if en else "Источник и время проверки: ") +
                     " · ".join(filter(None, (source, card["checked"]))))
    unconfirmed = p.get('unconfirmed_departure')
    if unconfirmed:
        label = 'Requested departure to verify' if en else 'Желаемый выезд для проверки'
        stamp = unconfirmed.get('checked', '')
        lines.append(f"{label}: {unconfirmed['title']} · {unconfirmed['date']} · {stamp}".rstrip(' ·'))
    lines.append('Staff to confirm price and availability.' if en else 'Уточнить итоговую стоимость и наличие.')
    return '\n'.join(lines)


def ensure_topic(db,c,chat):
    new=db.execute('INSERT INTO topics(staff_id,case_id) VALUES(%s,%s) ON CONFLICT DO NOTHING RETURNING staff_id',(chat,c['id'])).fetchone()
    if new:
        p=c['state']
        name=f"№{c['id']} · "+p.get('chosen',{}).get('title',p.get('route','Виаполь'))
        queue(db,'staff',chat,'createForumTopic',{'name':name[:128]},c['id'])


def deliver_summary(db,c,transfer,chat,*,admin_summary=False):
    new=db.execute('INSERT INTO transfer_recipients VALUES(%s,%s) ON CONFLICT DO NOTHING RETURNING chat',(transfer['id'],chat)).fetchone()
    if not new:return
    ensure_topic(db,c,chat)
    buttons=[[{'text':'Переписка','callback_data':'/history'},{'text':'Взять диалог','callback_data':f"/take {c['assignment_version']}"}]]
    cfg = config(db)
    due = transfer['due_at']
    text = transfer_summary(db, c, transfer["requested"], due, cfg)
    staff_text(db,chat,c['id'],text,buttons,transfer=transfer['id'],admin_summary=admin_summary)
    db.execute("INSERT INTO tasks(case_id,staff_id,kind) VALUES(%s,%s,'reply') ON CONFLICT DO NOTHING",
               (c['id'],chat))


def transfer_summary(db, case, request, due, cfg):
    text = summary(case, case["state"], request)
    latest = db.execute("""
        SELECT body FROM messages WHERE case_id=%s AND author='tourist' ORDER BY id DESC LIMIT 1
    """, (case["id"],)).fetchone()
    if latest:
        label = 'Latest tourist message' if case['lang'] == 'en' else 'Последнее сообщение туриста'
        text += '\n' + label + ' · ' + tourist_turn_text(latest['body'], case['lang'])
    if due is not None:
        if due <= datetime.now(due.tzinfo):
            label = 'Urgent · original deadline' if case['lang']=='en' else 'Срочно · срок ответа'
        else:
            label = 'Expected reply by' if case['lang']=='en' else 'Ориентир ответа'
        zone = ZoneInfo(cfg['work_calendar']['timezone'])
        text += '\n' + label + ' · ' + due.astimezone(zone).strftime('%d.%m.%Y %H:%M %Z')
    return text


def waiting_terms_changed(before, after):
    return any(before.get(key) != after.get(key) for key in (
        'people', 'party_sizes', 'party_decision_date', 'route', 'start', 'end', 'date_options', 'chosen', 'phone',
        'unconfirmed_departure', 'budget', 'duration_days', 'interests', 'priority', 'accommodation', 'special_conditions',
    ))


def deliver_to_recipients(db, case, transfer, cfg, day):
    ready = {record['chat'] for record in db.execute("""
        SELECT chat FROM staff WHERE available AND checked=%s AND chat=ANY(%s::bigint[])
    """, (day, cfg['staff']['telegram_ids']))}
    administrators = set(administrator_chats(db, cfg))
    recipients = ready | administrators
    for chat in sorted(recipients):
        deliver_summary(db, case, transfer, chat, admin_summary=chat not in ready)
    from .team import refresh_case
    refresh_case(db, case, cfg)
    return bool(recipients)


def communication_language(case):
    return case["state"].get("communication_lang", case["lang"])


def handoff(db,c,p,request,*,reopening=None):
    from .calendar import ReplyDeadline, deadline

    settings = db.execute("SELECT revision,value FROM settings WHERE id").fetchone()
    cfg = settings["value"]
    today = datetime.now(ZoneInfo(cfg["work_calendar"]["timezone"]))
    c = db.execute("""
        UPDATE cases SET mode='waiting',owner=NULL,state=%s,assignment_version=assignment_version+1,inactivity_due_at=NULL
        WHERE id=%s RETURNING *
    """, (Jsonb(p), c["id"])).fetchone()
    promised = deadline(cfg, today)
    if reopening and reopening["due_at"]:
        extra = cfg["handoff"]["reopened_question_extra_minutes"]
        promised = ReplyDeadline(due_at=reopening["due_at"] + timedelta(minutes=extra),
                                 basis_at=reopening["due_at"], basis="clarification", wait_minutes=extra)
    transfer = db.execute("""
        INSERT INTO transfers(id,case_id,requested,due_at,revision,basis_at,deadline_basis,wait_minutes)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s) RETURNING *
    """, (uuid.uuid4(), c["id"], request, promised.due_at, settings["revision"], promised.basis_at,
          promised.basis, promised.wait_minutes)).fetchone()
    has_recipient = deliver_to_recipients(db, c, transfer, cfg, today.date())
    english = communication_language(c) == "en"
    if not has_recipient and not cfg["staff"]["telegram_ids"]:
        body = ("Your request has been saved. Staff delivery is currently unavailable." if english
                else "Обращение сохранено. Сейчас передать его сотруднику не удаётся.")
    elif promised.due_at and promised.due_at > today:
        label = promised.due_at.astimezone(today.tzinfo).strftime("%d.%m.%Y %H:%M %Z")
        body = ("A member of staff will contact you. Expected by " if english
                else "Сотрудник Виаполя свяжется с вами. Ориентир ответа — до ") + label + "."
    elif promised.due_at:
        body = ("I’m sending your clarification to staff. The original response window has passed." if english
                else "Передаю уточнение сотруднику. Первоначальный срок ответа уже прошёл.")
    else:
        body = ("Your request has been saved. Staff will confirm when they can respond." if english
                else "Обращение принято. Сотрудник уточнит время ответа.")
    if promised.remaining_minutes is not None:
        minutes = promised.remaining_minutes
        body += (f" The office closes in {minutes} min; staff may reply today." if english else
                 f" До закрытия {minutes} мин. Если сотрудники успеют, ответят сегодня.")
    if promised.basis == "opening":
        label = promised.basis_at.strftime("%d.%m.%Y %H:%M %Z")
        body += (" The office next opens at " if english else " Ближайшее открытие — ") + label + "."
    public(db, c, "system", body)
    return transfer['id']


def tourist(db,c,text,cfg):
    lang=c['lang'];p=c['state'].copy()
    message_id = message(db,c['id'],'tourist',tourist_turn_text(text, lang))
    tourist_wait.accepted(db, c["id"], queued=False)
    if c['mode']=='human':
        forward_to_owner(db, c, text, message_id=message_id)
        return
    turn=dialogue.build_graph(db).invoke({'text':text,'cfg':cfg,'lang':lang,'profile':p,'case_id':c['id']})
    publish_turn(db,c,text,cfg,turn,message_id=message_id)


def forward_to_owner(db,c,text,*,message_id=None):
    text = tourist_turn_text(text, c["lang"])
    if re.search(r'ответь\w* (?:здесь|в чате)|reply (?:here|in chat)|answer (?:here|in chat)', text, re.IGNORECASE):
        resumed = db.execute("""
            UPDATE transfers SET outcome=NULL,answered=NULL
            WHERE id=(SELECT id FROM transfers WHERE case_id=%s ORDER BY opened DESC,id DESC LIMIT 1)
                AND outcome='phone' RETURNING due_at
        """,(c['id'],)).fetchone()
        if resumed and resumed['due_at']:
            label = resumed['due_at'].astimezone(ZoneInfo(config(db)['work_calendar']['timezone']))
            public(db,c,'system',
                   ('A member of staff will reply here by ' if communication_language(c)=='en' else 'Сотрудник ответит здесь до ')
                   + label.strftime('%d.%m.%Y %H:%M %Z') + '.')
    db.execute("""
        UPDATE transfers SET answered=NULL,outcome=NULL WHERE id=(
            SELECT id FROM transfers WHERE case_id=%s ORDER BY opened DESC,id DESC LIMIT 1)
            AND outcome IN ('booked','text','administrator')
    """, (c['id'],))
    staff_text(db, c['owner'], c['id'], text, forwarded_input=message_id)
    if message_id is not None:
        from . import tourist_feedback

        tourist_feedback.forwarding(db, c, message_id)
    db.execute("INSERT INTO tasks(case_id,staff_id,kind) VALUES(%s,%s,'reply') ON CONFLICT DO NOTHING",(c['id'],c['owner']))
    from .team import refresh_case
    refresh_case(db, c, config(db))


def publish_turn(db,c,text,cfg,turn,*,message_id=None):
    from . import tour_choice

    tour_choice.publish(db, cfg, c, turn, message_id)
    p = turn["profile"]
    lang = turn.get("lang", p.get("communication_lang", c["lang"]))
    en = lang == "en"
    reply = turn["reply"]
    if turn.get("unavailable"):
        reply = reply.removesuffix(dialogue.unavailable_text({"lang": lang})) + dialogue.unavailable_text(c)
    if turn.get("cards"):
        p["selection_lang"] = lang
    selection_version = c['selection_version'] if turn.get('cards') else None
    candidates = turn.get("fact_candidates", [])
    company = list(company_facts.current_lines(db, candidates, lang, "company"))[:1] if candidates else []
    applied = [fact for _, fact in company] if company else []
    if company and (turn.get("company_reply") or not turn.get("cards")):
        facts = "\n".join(value for value, _ in company)
        reply = facts if turn.get("company_reply") else reply + "\n\n" + facts
    question_only = p.get("pending_clarification", {}).get("question") == reply
    first_reply = (not question_only and not p.get("contact_offered") and turn.get("primary_answer", True)
                   and turn.get("substantive", True)
                   and not turn.get("handoff") and turn.get("intent") not in {
                       "model_unavailable", "staff", "staff_question", "resume_assistant", "tour_choice",
                       "retired_selection",
                   })
    if first_reply:
        if not p.get('phone'):
            reply+='\n'+('You can leave a phone number for a callback, or continue here.' if en else 'Можете оставить номер для звонка или продолжить здесь.')
        p['contact_offered']=True
    actions = localized_actions(turn.get("actions") or [], c["lang"])
    buttons = [[{'text': action['text'], 'callback_data': action['action']}] for action in actions]
    if actions:
        p['actions'] = actions
    else:
        p.pop('actions', None)
    primary_answer = turn.get('primary_answer', True)
    reply_id = public(db,c,'ai',reply,buttons=buttons,selection_version=selection_version,primary_answer=primary_answer)
    if primary_answer and c['mode'] == 'ai':
        p.pop('handoff_addendum', None)
        tourist_wait.publish(db, c, turn, cfg, reply_id, message_id)
    cards = turn.get('cards', [])
    turn['published_cards'] = []
    for index, card in enumerate(cards):
        official = turn.get("card_evidence", {}).get(programs.program_url(card.get("url"))) or {}
        advantages = list(assessment.lines(card, lang))
        meal = questions.official_meal(official)
        if meal == "included":
            advantages.append("Обед включён по программе." if not en else "Lunch is included in the published program.")
        if "reference_price_group" in card:
            group = card["reference_price_group"]
            difference = card["reference_difference"]
            currency = card["reference_currency"]
            if group == 0:
                advantages.append("Та же цена за человека." if not en else "Same price per person.")
            else:
                change = ("дешевле" if group < 0 else "дороже") if not en else ("cheaper" if group < 0 else "more")
                advantages.append(f"{difference} {currency} {change}" if en
                                  else f"На {difference} {currency} {change} за человека.")
        if candidates:
            for line, fact in company_facts.current_lines(db, candidates, lang, "route", card):
                advantages.append(line)
                applied.append(fact)
        if advantages:
            card["advantages"] = advantages
        if c["origin_channel"] == "telegram":
            card["_telegram_version"] = selection_version
        body=card_text(card,lang)
        if advantages:
            body += "\n" + "\n".join(advantages)
        if company and index + 1 == len(cards):
            lines = [value for value, _ in company]
            card["after_cards"] = lines
            body += "\n\n" + "\n".join(lines)
        label=departure_button_text(c['lang'])
        card_buttons = [[{'text':label,'callback_data':'pick:'+card['key']}]]
        if cfg["catalog"]["show_website_link"] and card.get("url"):
            card_buttons.append([{"text": "Viapol website" if c["lang"] == "en" else "На сайт Виаполь", "url": card["url"]}])
        card_id = publish_departure_card(db, c, card, body, card_buttons, cfg["transport"], selection_version)
        turn["published_cards"].append(card_id)
    if applied:
        company_facts.remember(db, reply_id, applied)
    transfer = None
    if c['mode'] == 'waiting':
        transfer = db.execute(
            'SELECT * FROM transfers WHERE case_id=%s AND answered IS NULL ORDER BY opened DESC LIMIT 1',
            (c['id'],),
        ).fetchone()
    if transfer:
        changed = waiting_terms_changed(c['state'], p)
        if changed or turn.get('handoff'):
            request = turn.get('handoff_request',text) if turn.get('handoff') else transfer['requested']
            if turn.get('handoff'):
                db.execute('UPDATE transfers SET requested=%s WHERE id=%s', (request, transfer['id']))
            label = 'Tourist update: ' if en else 'Уточнение туриста: '
            text_for_staff = label + (('Departure selected' if en else 'Выбран выезд')
                                      if text.startswith('pick:') else text)
            revised = text_for_staff + '\n' + summary(c, p, request)
            staff_ids = set(cfg['staff']['telegram_ids'])
            permitted = staff_ids | set(administrator_chats(db, cfg))
            for recipient in db.execute('SELECT chat FROM transfer_recipients WHERE transfer=%s',
                                        (transfer['id'],)):
                chat = recipient['chat']
                if chat in permitted:
                    staff_text(db, chat, c['id'], revised, admin_summary=chat not in staff_ids)
    elif turn.get('handoff'):
        from .knowledge import reopened_question
        reopening = reopened_question(db,c,p,text)
        handoff(db,c,p,turn.get('handoff_request',text),reopening=reopening)
        return reply_id
    db.execute('UPDATE cases SET state=%s WHERE id=%s',(Jsonb(p),c['id']))
    from .team import refresh_case
    refresh_case(db, c, cfg)
    return reply_id


def public_menu_text(text):
    if text in {"Выбор по параметрам", "Choose by preferences"}:
        return "/manual"
    for start, requests in PUBLIC_MENU.values():
        if text == start:
            return "/start"
        if text == requests:
            return "/cases"
    return text


def public_navigation(text):
    text = public_menu_text(text)
    return (text == "/start" or text.partition(" ")[0] in {"/cases", "/continue", "/confirm", "/switch", "/history", "/combine"}
            or text.startswith("/start link_"))


def conversation_status(db, case):
    en = case["lang"] == "en"
    if case["mode"] == "human":
        return ("A staff member is handling this conversation. Your messages go to them." if en
                else "Диалог ведёт сотрудник Виаполя. Ваши сообщения поступают ему.")
    if case["mode"] == "waiting":
        confirmed = db.execute("""
            SELECT 1 FROM deliveries WHERE transfer=(
                SELECT id FROM transfers WHERE case_id=%s ORDER BY opened DESC, id DESC LIMIT 1)
        """, (case["id"],)).fetchone()
        if confirmed:
            return ("Your request has been sent to the Viapol team. They’ll reply here." if en
                    else "Обращение передано команде Виаполя. Ответ придёт сюда.")
        return ("Your request is being passed to the Viapol team." if en
                else "Передаём обращение команде Виаполя.")
    if case["mode"] == "closed":
        return "This conversation has ended." if en else "Диалог завершён."
    return "The assistant is here to help." if en else "Сейчас вам отвечает помощник."


LANGUAGE_BUTTONS = {"🇷🇺 Русский": "ru", "🇬🇧 English": "en"}


def localized_actions(actions, lang):
    result = []
    for item in actions:
        command = item["action"]
        if command == "/staff" or command.startswith(("staff-question:", "/fare ")):
            item = item | {"text": tourist_turn_text("staff-question:" if command == "/staff" else command, lang)}
        result.append(item)
    return result


def language_hint(text):
    return text.casefold() in ("/ru", "/en")


def language_control(db, case, text, bot):
    if language_hint(text):
        if case["lang"] == "en":
            control = "language buttons" if bot == "public" else "language switch"
            hint = f"To change the interface language, use the {control}. You can write to me in Russian or English."
        else:
            control = "кнопками выбора языка" if bot == "public" else "переключателем языка"
            hint = (f"Чтобы изменить язык интерфейса, воспользуйтесь {control}. "
                    "Вы можете писать мне по-русски или по-английски")
        public(db, case, "system", hint)
        return True
    if bot != "public" or text not in LANGUAGE_BUTTONS:
        return False
    lang = LANGUAGE_BUTTONS[text]
    db.execute("UPDATE cases SET lang=%s WHERE id=%s", (lang, case["id"]))
    args = public_welcome(lang)
    if db.execute("SELECT FROM messages WHERE case_id=%s AND author='tourist' LIMIT 1", (case["id"],)).fetchone():
        args["text"] = "Interface language set to English." if lang == "en" else "Выбран русский язык интерфейса."
    queue(db, "public", int(case["origin_identity"]), "sendMessage", args, case["id"])
    return True


def public_welcome(lang):
    start, requests = PUBLIC_MENU[lang]
    welcome = ("The bot is ready. Tell me what you're interested in or ask a question about your trip."
               if lang == "en" else "Бот запущен. Напишите, что вас интересует, или задайте вопрос о поездке.")
    return {"text": welcome, "reply_markup": {
        "keyboard": [[{"text": start}, {"text": requests}], [{"text": label} for label in LANGUAGE_BUTTONS]], "resize_keyboard": True, "is_persistent": True,
    }}


def case_access_filter(kind, identity):
    if kind == "telegram":
        return "c.origin_channel='telegram' AND c.origin_identity=%s", (identity,)
    return ("""
        c.origin_identity=%s AND EXISTS (SELECT 1 FROM web_sessions w
            WHERE w.identity=c.origin_identity AND w.channel=c.origin_channel)
    """, (identity,))


def channel_case_authorizer(db, kind, identity, cfg):
    matches, args = case_access_filter(kind, identity)
    retention = retention_parameters(cfg)

    def authorized(case_id):
        return db.execute(f"""
            SELECT 1 FROM cases c WHERE c.id=%s AND {matches} AND ({CASE_NOT_EXPIRED})
        """, (case_id, *args, *retention)).fetchone() is not None
    return authorized


def message_scope_filter(kind, identity, cfg):
    allowed, params = case_access_filter(kind, identity)
    return (f"""
        NOT EXISTS (
          SELECT 1 FROM combined_reply_scope s WHERE s.message_id=m.id AND (
            s.itinerary_id IS NULL OR NOT EXISTS (
              SELECT 1 FROM combined_itinerary_members a WHERE a.itinerary_id=s.itinerary_id
            ) OR EXISTS (
              SELECT 1 FROM combined_itinerary_members a JOIN cases c ON c.id=a.case_id
              WHERE a.itinerary_id=s.itinerary_id AND NOT ({allowed} AND ({CASE_NOT_EXPIRED}))
            )
          )
        )
    """, (*params, *retention_parameters(cfg)))


def telegram_cases(db, lang, identity, page, cfg):
    count = max(1, cfg["handoff"]["staff_history_page_size"])
    before = int(page) if page.isdecimal() and len(page) < 19 else None
    permitted, params = case_access_filter("telegram", identity)
    rows = db.execute(f"""
        SELECT c.id FROM cases c WHERE {permitted} AND ({CASE_NOT_EXPIRED})
          AND (%s::bigint IS NULL OR c.id<%s)
        ORDER BY c.id DESC LIMIT %s
    """, (*params, *retention_parameters(cfg), before, before, count + 1)).fetchall()
    visible = rows[:count]
    buttons = [[{"text": f"№{row['id']}", "callback_data": f"/switch {row['id']}"}] for row in visible]
    if len(rows) > count:
        buttons.append([{"text": "Earlier requests" if lang == "en" else "Предыдущие обращения",
                         "callback_data": f"/cases {visible[-1]['id']}"}])
    if not buttons:
        return {"text": "You have no requests yet." if lang == "en" else "У вас пока нет обращений."}
    return {"text": PUBLIC_MENU[lang][1], "reply_markup": {"inline_keyboard": buttons}}


def tourist_history(db, case, arg, cfg, identity):
    count = cfg['handoff']['staff_history_page_size']
    before = int(arg) if arg.isdecimal() and len(arg)<19 else None
    scope, params = message_scope_filter("telegram", identity, cfg)
    rows = db.execute(f"""
        SELECT m.id,m.author,m.body,s.itinerary_id FROM messages m
        LEFT JOIN combined_reply_scope s ON s.message_id=m.id
        WHERE m.case_id=%s AND public AND (%s::bigint IS NULL OR m.id<%s) AND {scope}
        ORDER BY m.id DESC LIMIT %s
    """, (case['id'],before,before,*params,count+1)).fetchall()
    en = case['lang'] == 'en'
    labels = {'tourist': 'You' if en else 'Вы', 'ai': 'Assistant' if en else 'Помощник',
              'staff': 'Viapol staff' if en else 'Сотрудник Виаполя',
              'admin': 'Viapol administrator' if en else 'Администратор Виаполя',
              'system': 'Viapol' if en else 'Виаполь'}
    page = rows[:count]
    lines = [labels.get(row['author'], labels['system']) + ' · ' + visible_message(row, case['lang'])['body']
             for row in reversed(page)]
    args = {'text': ('\n\n'.join(lines) or ('No messages yet.' if en else 'В диалоге пока нет сообщений.'))
                   [:cfg['transport']['message_characters']]}
    if scopes := sorted({row['itinerary_id'] for row in page if row['itinerary_id'] is not None}):
        args['navigation_scope'] = scopes
    if len(rows)>count:
        args['reply_markup'] = {'inline_keyboard': [[{
            'text': 'Earlier messages' if en else 'Показать предыдущие',
            'callback_data': f"/history {page[-1]['id']}",
        }]]}
    args.setdefault('reply_markup', {'inline_keyboard': []})['inline_keyboard'].append([{
        'text': 'My conversations' if en else 'Мои диалоги', 'callback_data': '/cases',
    }])
    return args


def handle(db,bot,update,*,accepted_case=None):
    cfg=config(db)
    callback=update.get('callback_query',{})
    m=callback.get('message') or update.get('message',{})
    who=callback.get('from') or m.get('from',{})
    chat=m.get('chat',{})
    if chat.get('type')!='private' or who.get('id')!=chat.get('id'):return
    if bot == "staff":
        try:
            incoming = StaffInput(chat=chat.get("id"), sender=who.get("id"), thread=m.get("message_thread_id"),
                                  text=callback.get("data", "") if callback else m.get("text", ""))
        except ValidationError:
            return
        chat_id, thread, text = incoming.chat, incoming.thread, incoming.text.strip()
    else:
        chat_id=chat['id']
        text=(callback.get('data') or m.get('text') or '').strip()
    if bot == "staff" and callback and text.startswith("/retry "):
        from .failure_cycles import retry_callback

        target, status = retry_callback(db, chat_id, text.removeprefix("/retry "))
        queue(db, bot, chat_id, "answerCallbackQuery", {"callback_query_id": callback["id"], "text": status[:200]})
        return target
    if callback:queue(db,bot,chat_id,'answerCallbackQuery',{'callback_query_id':callback['id']})
    if not text and not callback:return
    if bot=='public':
        if not text:
            return
        text = public_menu_text(text)
        lang='en' if who.get('language_code','').startswith('en') else 'ru'
        action, _, argument = text.partition(" ")
        if text == "/start" or action in {"/cases", "/combine"}:
            locale = db.execute(f"""
                SELECT c.id,c.lang,c.mode FROM channels h JOIN cases c ON c.id=h.case_id
                WHERE h.kind='telegram' AND h.identity=%s AND c.origin_channel='telegram' AND c.origin_identity=h.identity
                    AND ({CASE_NOT_EXPIRED})
            """, (str(chat_id), *retention_parameters(cfg))).fetchone()
            lang = locale["lang"] if locale else lang
            if text == "/start":
                args = public_welcome(lang)
                if locale:
                    args["text"] += "\n" + conversation_status(db, locale)
            elif action == "/cases":
                args = telegram_cases(db, lang, str(chat_id), argument, cfg)
            else:
                args = {"text": "Combining requests is no longer available." if lang == "en"
                        else "Объединение обращений больше недоступно."}
            queue(db, "public", chat_id, "sendMessage", args)
            return
        if action in {"/continue", "/confirm"} or text.startswith("/start link_"):
            reply = "This link is no longer available." if lang == "en" else "Эта ссылка больше недоступна."
            queue(db, bot, chat_id, "sendMessage", {"text": reply})
            return
        if action == "/switch":
            if argument.isascii() and argument.isdecimal() and len(argument) < 19:
                num = int(argument)
                permitted, params = case_access_filter("telegram", str(chat_id))
                active = db.execute(f"""
                    SELECT c.* FROM cases c WHERE c.id=%s AND {permitted} AND ({CASE_NOT_EXPIRED})
                """, (num, *params, *retention_parameters(cfg))).fetchone()
                if active:
                    db.execute("""
                        INSERT INTO channels VALUES('telegram',%s,%s)
                        ON CONFLICT(kind,identity) DO UPDATE SET case_id=excluded.case_id
                    """, (str(chat_id), num))
                    history = tourist_history(db, active, "", cfg, str(chat_id))
                    history["text"] = (conversation_status(db, active) + "\n\n" + history["text"])[:cfg["transport"]["message_characters"]]
                    queue(db, bot, chat_id, "sendMessage", history, num)
                    return
            reply = "Conversation unavailable." if lang == "en" else "Диалог недоступен."
            queue(db, bot, chat_id, "sendMessage", {"text": reply})
            return
        c=channel_case(db,'telegram',str(chat_id),lang)
        if language_control(db, c, text, "public"):
            return
        if action == '/history':
            queue(db,bot,chat_id,'sendMessage',tourist_history(db,c,argument,cfg,str(chat_id)),c['id'])
            return
        tourist(db,c,text,cfg);return

    if not callback and text in {"Старт", "▶️ Старт"}:
        text = "/start"
    if not callback:
        return handle_staff(db, chat_id, thread, text, cfg, False, accepted_case)
    topic = db.execute("SELECT case_id FROM topics WHERE staff_id=%s AND thread=%s",
                       (chat_id, thread)).fetchone() if thread is not None else None
    feedback = StaffFeedback(chat_id, thread, topic["case_id"] if topic else None)
    current = staff_feedback.set(feedback)
    try:
        result = handle_staff(db, chat_id, thread, text, cfg, True, accepted_case)
        if not feedback.sent:
            args = {"text": feedback.fallback}
            if feedback.thread is not None:
                args["message_thread_id"] = feedback.thread
            queue(db, "staff", chat_id, "sendMessage", args)
        return result
    finally:
        staff_feedback.reset(current)


def handle_staff(db,chat_id,thread,text,cfg,callback,accepted_case):
    if not text:
        return
    from .staff_navigation import card_payload, navigate, private_message, refresh_cards
    from .team import command, current_staff

    show_card = text == "📋 Карточка обращения"
    feedback = staff_feedback.get()
    if chat_id not in current_staff(db, cfg):
        if text == "/start":
            from .availability import change_availability
            change_availability(db, cfg, chat_id, text, callback, thread=thread)
            return
        denied = "Действие требует доступа к служебному боту. Обратитесь к администратору."
        if feedback:
            feedback.fallback = denied
        elif show_card or text.partition(" ")[0] == "/note":
            private_message(db, chat_id, denied)
        return
    from .availability import change_availability
    if change_availability(db,cfg,chat_id,text,callback,thread=thread):
        return
    if not show_card and navigate(db,chat_id,text,thread,cfg):
        return
    c=db.execute(f"""
        SELECT c.*, ({CASE_NOT_EXPIRED}) AS history_available FROM topics t JOIN cases c ON c.id=t.case_id
        WHERE t.staff_id=%s AND t.thread=%s FOR UPDATE OF c,t
    """, (*retention_parameters(cfg), chat_id, thread)).fetchone()
    if accepted_case is not None and (not c or c["id"] != accepted_case):
        c = None
    if (show_card or text.partition(" ")[0] == "/note") and (not c or not c["history_available"]):
        if feedback:
            feedback.thread = None
        private_message(db, chat_id, "Откройте нужную тему обращения через служебный список.")
        return
    if not c:
        if thread is not None and not callback and accepted_case is None:
            # Recovery may resolve the association after a delayed creation receipt.
            raise ValueError('Unmapped staff message thread')
        if feedback and thread is not None:
            feedback.thread = None
            feedback.fallback = "Эта тема больше не привязана к обращению. Откройте актуальную тему через служебный список."
        return
    if not c["history_available"]:
        return
    if show_card:
        queue(db, "staff", chat_id, "sendMessage", card_payload(db, c, chat_id, cfg), c["id"], True)
        return
    if callback and text == "/ai":
        staff_text(db, chat_id, c["id"], "Откройте актуальную карточку обращения.")
        return
    if callback and not text.startswith("/"):
        return
    if command(db,c,chat_id,text,cfg):
        refresh_cards(db,c['id'],[chat_id,c['owner']],cfg)
        return
    if text.startswith('/kbcheck '):
        if feedback:
            feedback.fallback = "Запрос на проверку источника принят."
        return {'kb_check': (c['id'], chat_id, text.removeprefix('/kbcheck '))}
    if text.startswith('/kbedit '):
        from .knowledge import edit_draft
        edit_draft(db,c,chat_id,text.removeprefix('/kbedit '))
        return
    if text.startswith('/kbpublish '):
        from .knowledge import publish_draft
        publish_draft(db,c,chat_id,text.removeprefix('/kbpublish '))
        return
    if text.startswith('/kbsource '):
        from .knowledge import staff_source
        staff_source(db,c,chat_id,text.removeprefix('/kbsource '))
        return
    if text.startswith("/editor-facts "):
        company_facts.show(db, c, chat_id, text.removeprefix("/editor-facts "))
        return
    if not text.startswith('/'):
        from .team import capture_note, public_reply
        if capture_note(db, c, chat_id, text, cfg):
            return
        public_reply(db,c,chat_id,text,cfg)
        refresh_cards(db,c['id'],[chat_id],cfg)
