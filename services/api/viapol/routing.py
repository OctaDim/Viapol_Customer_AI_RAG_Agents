import re
import uuid
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from psycopg.types.json import Jsonb
from . import dialogue
from .delivery import CASE_NOT_EXPIRED, retention_parameters
from .store import channel_case, config, message
from .staff_access import administrator_chats


PUBLIC_MENU = {
    "ru": ("Выбор по параметрам", "Мои обращения"),
    "en": ("Choose by preferences", "My requests"),
}
STAFF_ICONS = {
    "/ready": "🟢", "/resume": "🟢", "/break": "⏸️", "/take": "👤",
    "/history": "💬", "/history-case": "💬", "/queue": "📥", "/all": "📋", "/urgent": "⚠️", "/open": "↗️",
    "/note": "📝", "/internal": "📝", "/add": "✉️", "/ask": "❓", "/answer": "💬",
    "/translate": "🌐", "/translate-summary": "🌐", "/translate-reply": "🌐",
    "/transfer": "🔁", "/return_staff": "🔁", "/invite": "🤝", "/withdraw": "↩️",
    "/accept": "✅", "/decline": "✖️", "/phone": "☎️", "/finish": "🏁", "/ai": "🤖",
    "/book": "📅", "/move": "📅", "/number": "🔢", "/cancel-menu": "✖️",
    "/cancel-reason": "✖️", "/refuse": "✖️", "/retry": "🔄", "/shown": "🕓",
    "/kbcheck": "🔎", "/kbedit": "📝", "/kbpublish": "📤", "/kbsource": "📄",
    "/draft": "📝", "/send-draft": "✉️", "/reply": "✉️", "/confirm": "✅",
}


@dataclass
class StaffFeedback:
    chat: int
    thread: int | None
    case: int | None
    sent: bool = False
    fallback: str = "Действие недоступно. Откройте актуальную карточку обращения и попробуйте снова."


staff_feedback = ContextVar("staff_feedback", default=None)
public_itinerary_scope = ContextVar("public_itinerary_scope", default=None)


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
            icon = ("▶️" if button["text"] == "Старт" else "↗️" if button.get("url")
                    else STAFF_ICONS.get(command, "▪️"))
            buttons.append(button if button["text"].startswith(icon + " ")
                           else button | {"text": icon + " " + button["text"]})
        rows.append(buttons)
    return args | {"reply_markup": markup | {keyboard: rows}}


def departure_button_text(lang):
    return "I want to go" if lang == "en" else "Хочу поехать"


def tourist_turn_text(text, lang):
    if text.startswith("staff-question:"):
        return "Talk to Viapol staff" if lang == "en" else "Поговорить с сотрудником"
    if text.startswith("keep:"):
        return "Choose a trip" if lang == "en" else "Выбор поездки"
    return departure_button_text(lang) if text.startswith("pick:") else text


def visible_message(row, lang):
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
    mark_public_scope(db, ident)
    for channel in db.execute("SELECT identity FROM channels WHERE kind='telegram' AND case_id=%s",(c['id'],)):
        if not telegram_public_message_allowed(db, ident, channel["identity"]):
            continue
        args={'text':body}
        if buttons:args['reply_markup']={'inline_keyboard':buttons}
        queue(db,'public',int(channel['identity']),'sendMessage',args,c['id'],
              selection_version=selection_version,public_message=ident)
    if author in {'staff', 'admin'}:
        for channel in db.execute("""
            SELECT m.identity FROM memberships m JOIN channels a ON a.kind=m.kind AND a.identity=m.identity
            WHERE m.kind='telegram' AND m.case_id=%s AND a.case_id<>%s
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


def mark_public_scope(db, message_id):
    from . import combined_itinerary
    if (scope := public_itinerary_scope.get()) is not None:
        combined_itinerary.mark_message(db, message_id, scope)


def telegram_public_message_allowed(db, message_id, chat):
    from . import combined_itinerary
    if not (scope := db.execute("SELECT itinerary_id FROM combined_reply_scope WHERE message_id=%s",
                                (message_id,)).fetchone()):
        return True
    authorize = channel_case_authorizer(db, "telegram", str(chat), config(db))
    return combined_itinerary.can_read_scope(db, scope["itinerary_id"], authorize=authorize)


def staff_text(db,chat,case,text,buttons=None,transfer=None,admin_summary=False,*,translatable_summary=False):
    args={'text':text}
    if buttons:args['reply_markup']={'inline_keyboard':buttons}
    command = queue(db,'staff',chat,'sendMessage',args,case,True,transfer,admin_summary=admin_summary)
    if translatable_summary:
        args["reply_markup"] = {"inline_keyboard": [*(buttons or []), [{
            "text": "Перевести резюме", "callback_data": f"/translate-summary {command}",
        }]]}
        db.execute("UPDATE outbox SET args=%s WHERE id=%s", (Jsonb(args), command))


def card_text(card,lang):
    en=lang=='en'
    lines=[card['title'],card['route'],card['date']+' · '+card['price'],
           ('Published availability: ' if en else 'На сайте мест: ')+card['seats']]
    from .pricing import explanation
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


def handoff_request_text(c, p, request):
    en = c["lang"] == "en"
    if request.startswith('pick:'):
        if p.get('move_requested'):
            return 'Move the booking to this departure' if en else 'Перенести бронь на выбранный выезд'
        return 'Reserve this departure' if en else 'Зарезервировать выезд'
    return request


def summary(c, p, request):
    en = c['lang'] == 'en'
    card = p.get('chosen')
    lines = [
        ('Request: ' if en else 'Просьба: ') + handoff_request_text(c, p, request),
        f"№{c['id']} · " + (card['title'] if card else p.get('route', 'Виаполь')),
        ('Group: ' if en else 'Участники: ') + str(p.get('people', '?')),
        ('Contact: ' if en else 'Контакт: ') + p.get('phone', '—'),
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
    if len(p.get("selected_departures", [])) > 1:
        label = "Combined itinerary" if en else "Совместный маршрут"
        lines.append(label + ": " + "; ".join(
            item["title"] + " · " + item["date"] for item in p["selected_departures"]))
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
    original = p.get("original_booking")
    if p.get("move_requested") and original:
        departure = original["departure"]
        label = "Current booking" if en else "Исходная бронь"
        lines.append(f"{label} · {original['number'] or '—'} · {departure['title']} · {departure['date']}")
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
    from . import combined_itinerary

    new=db.execute('INSERT INTO transfer_recipients VALUES(%s,%s) ON CONFLICT DO NOTHING RETURNING chat',(transfer['id'],chat)).fetchone()
    if not new:return
    ensure_topic(db,c,chat)
    buttons=[[{'text':'Переписка','callback_data':'/history'},{'text':'Взять диалог','callback_data':f"/take {c['assignment_version']}"}]]
    cfg = config(db)
    retention = retention_parameters(cfg)

    def retained(case_id):
        return db.execute(f"SELECT 1 FROM cases c WHERE id=%s AND ({CASE_NOT_EXPIRED})",
                          (case_id, *retention)).fetchone() is not None

    group = combined_itinerary.snapshot(db, c, authorize=retained)
    profile = c['state']
    if group:
        profile = profile | {"selected_departures": group["selected_departures"]}
    text = summary(c, profile, transfer['requested'])
    due = transfer['due_at']
    urgent = due is not None and due <= datetime.now(due.tzinfo)
    if due is not None:
        if urgent:
            label = 'Urgent · original deadline' if c['lang']=='en' else 'Срочно · срок ответа'
        else:
            label = 'Expected reply by' if c['lang']=='en' else 'Ориентир ответа'
        zone = ZoneInfo(cfg['work_calendar']['timezone'])
        text += '\n' + label + ' · ' + due.astimezone(zone).strftime('%d.%m.%Y %H:%M %Z')
    staff_text(db,chat,c['id'],text,buttons,transfer=transfer['id'],admin_summary=admin_summary,translatable_summary=True)
    db.execute("INSERT INTO tasks(case_id,staff_id,kind,urgent) VALUES(%s,%s,'reply',%s) ON CONFLICT DO NOTHING",
               (c['id'],chat,urgent))


def deliver_to_recipients(db, case, transfer, cfg, day):
    ready = {record['chat'] for record in db.execute("""
        SELECT chat FROM staff WHERE available AND checked=%s AND chat=ANY(%s::bigint[])
    """, (day, cfg['staff']['telegram_ids']))}
    administrators = set(administrator_chats(db, cfg))
    recipients = ready | administrators
    for chat in sorted(recipients):
        deliver_summary(db, case, transfer, chat, admin_summary=chat not in ready)
    return bool(recipients)


def handoff(db,c,p,request,cfg,*,reopening=None, itinerary=None):
    from .calendar import deadlines
    today=datetime.now(ZoneInfo(cfg['work_calendar']['timezone']))
    if p.get("move_requested"):
        booking = db.execute("SELECT number, departure FROM bookings WHERE case_id=%s AND status!='cancelled'",
                             (c["id"],)).fetchone()
        if booking:
            p = p | {"original_booking": booking}
    stored = local_itinerary_profile(p, itinerary, c["id"])
    c=db.execute("UPDATE cases SET mode='waiting',owner=NULL,state=%s,assignment_version=assignment_version+1 WHERE id=%s RETURNING *",(Jsonb(stored),c['id'])).fetchone()
    alert,due,remaining=deadlines(cfg,today)
    if reopening:
        extra = timedelta(minutes=cfg['handoff']['reopened_question_extra_minutes'])
        alert = reopening['alert_at'] + extra if reopening['alert_at'] else None
        due = reopening['due_at'] + extra if reopening['due_at'] else None
        remaining = None
    transfer=db.execute("INSERT INTO transfers(id,case_id,requested,alert_at,due_at,revision) VALUES(%s,%s,%s,%s,%s,(SELECT revision FROM settings)) RETURNING *",(uuid.uuid4(),c['id'],request,alert,due)).fetchone()
    has_recipient = deliver_to_recipients(db, c | {"state": p}, transfer, cfg, today.date())
    if not has_recipient and not cfg['staff']['telegram_ids']:
        body = ('Your request has been saved. Staff delivery is currently unavailable.' if c['lang']=='en'
                else 'Обращение сохранено. Сейчас передать его сотруднику не удаётся.')
        public(db,c,'system',body)
    elif due and due > today:
        due=due.astimezone(today.tzinfo)
        label=due.strftime('%d.%m.%Y %H:%M %Z')
        body=('A member of staff will contact you. Expected by ' if c['lang']=='en' else 'Сотрудник свяжется с вами в ближайшее время. Ориентир ответа — до ')+label+'.'
        if remaining is not None:
            body+=(f' The office closes in {remaining} min; staff may reply today.' if c['lang']=='en' else f' До закрытия {remaining} мин. Если сотрудники успеют, ответят сегодня.')
        public(db,c,'system',body)
    elif due:
        body = ('I’m sending your clarification to staff. The original response window has passed.' if c['lang']=='en'
                else 'Передаю уточнение сотруднику. Первоначальный срок ответа уже прошёл.')
        public(db,c,'system',body)


def tourist(db,c,text,cfg):
    lang=c['lang'];p=c['state'].copy()
    message_id = message(db,c['id'],'tourist',tourist_turn_text(text, lang))
    db.execute('UPDATE cases SET last_tourist=now() WHERE id=%s',(c['id'],))
    if c['mode']=='human':
        forward_to_owner(db, c, text, message_id=message_id)
        return
    turn=dialogue.build_graph(db).invoke({'text':text,'cfg':cfg,'lang':lang,'profile':p,'case_id':c['id']})
    publish_turn(db,c,text,cfg,turn,message_id=message_id)


def forward_to_owner(db,c,text,*,message_id=None):
    text = tourist_turn_text(text, c["lang"])
    if re.search(r'ответь\w* (?:здесь|в чате)|reply (?:here|in chat)|answer (?:here|in chat)', text, re.I):
        resumed = db.execute("""
            UPDATE transfers SET outcome=NULL,answered=NULL
            WHERE id=(SELECT id FROM transfers WHERE case_id=%s ORDER BY opened DESC,id DESC LIMIT 1)
                AND outcome='phone' RETURNING due_at
        """,(c['id'],)).fetchone()
        if resumed and resumed['due_at']:
            label = resumed['due_at'].astimezone(ZoneInfo(config(db)['work_calendar']['timezone']))
            public(db,c,'system',
                   ('A member of staff will reply here by ' if c['lang']=='en' else 'Сотрудник ответит здесь до ')
                   + label.strftime('%d.%m.%Y %H:%M %Z') + '.')
    buttons = tourist_translation_buttons(c, text, message_id)
    staff_text(db,c['owner'],c['id'],text,buttons)
    db.execute("INSERT INTO tasks(case_id,staff_id,kind) VALUES(%s,%s,'reply') ON CONFLICT DO NOTHING",(c['id'],c['owner']))
    from .staff_navigation import refresh_cards
    refresh_cards(db,c['id'],[c['owner']],config(db))


def tourist_translation_buttons(case, text, message_id):
    if message_id is None:
        return None
    from .staff_translation import message_translation_button
    return [[message_translation_button(message_id, text, case["lang"])]]


def continue_buttons(lang):
    website, app = ("Continue on the website", "Continue in the app") if lang == "en" else (
        "Продолжить на сайте", "Продолжить в приложении")
    return [
        [{"text": website, "callback_data": "/continue widget"}],
        [{"text": app, "callback_data": "/continue pwa"}],
    ]


def local_itinerary_profile(profile, itinerary, case_id):
    from . import combined_itinerary
    return combined_itinerary.local_profile(profile, itinerary, case_id)


def visible_itinerary_options(profile, itinerary):
    scope = profile.get("options_scope")
    if scope is not None and (itinerary is None or itinerary["id"] != scope):
        blocked = {"options", "previous_options", "actions", "options_scope", "program_question"}
        return {key: value for key, value in profile.items() if key not in blocked}
    return profile


def publish_turn(db,c,text,cfg,turn,*,message_id=None, itinerary=None, handoff_case=None):
    lang=c['lang']; en=lang=='en'; p=turn['profile'];reply=turn['reply']
    selection_version = c['selection_version'] if turn.get('cards') else None
    first_reply = not p.get('contact_offered') and turn.get("intent") != "model_unavailable"
    if first_reply:
        if not p.get('phone'):
            reply+='\n'+('You can leave a phone number for a callback, or continue here.' if en else 'Можете оставить номер для звонка или продолжить здесь.')
        p['contact_offered']=True
    actions = turn.get('actions') or []
    buttons = [[{'text': action['text'], 'callback_data': action['action']}] for action in actions]
    if actions:
        p['actions'] = actions
    else:
        p.pop('actions', None)
    if itinerary and (actions or "cards" in turn):
        p["options_scope"] = itinerary["id"]
    if first_reply:
        buttons.extend(continue_buttons(lang))
    primary_answer = turn.get('primary_answer', True)
    reply_id = public(db,c,'ai',reply,buttons=buttons,selection_version=selection_version,primary_answer=primary_answer)
    if primary_answer and c['mode'] == 'ai':
        p.pop('handoff_addendum', None)
        db.execute("""
            UPDATE cases c SET inactivity_due_at=m.created_at+%s*interval '1 minute'
            FROM messages m WHERE c.id=%s AND m.id=%s
        """, (cfg['handoff']['tourist_inactivity_minutes'], c['id'], reply_id))
    if handoff_case and handoff_case["id"] != c["id"] and turn.get("handoff"):
        from . import combined_itinerary
        target = combined_itinerary.profile(handoff_case["state"], itinerary) | {
            "chosen": p["chosen"], "move_requested": True,
        }
        request = "Перенести оформленную бронь" if handoff_case["lang"] == "ru" else "Move the confirmed booking"
        handoff(db, handoff_case, target, request, cfg, itinerary=itinerary)
        local = local_itinerary_profile(p | {"chosen": c["state"].get("chosen")}, itinerary, c["id"])
        db.execute("UPDATE cases SET state=%s WHERE id=%s", (Jsonb(local), c["id"]))
        return reply_id
    if turn.get('answer_basis'):
        book_answer_audit(db,c,p,text,reply,turn['answer_basis'])
    for card in turn.get('cards',[]):
        body=card_text(card,lang)
        label=departure_button_text(c['lang'])
        card_buttons = [[{'text':label,'callback_data':'pick:'+card['key']}]]
        if cfg["catalog"]["show_website_link"] and card.get("url"):
            card_buttons.append([{"text": "Viapol website" if en else "На сайт Виаполь", "url": card["url"]}])
        if card.get("photo") and len(body) <= cfg["transport"]["photo_caption_characters"]:
            ident = message(db,c['id'],'ai',body)
            mark_public_scope(db, ident)
            for channel in db.execute("SELECT identity FROM channels WHERE kind='telegram' AND case_id=%s",(c['id'],)):
                if not telegram_public_message_allowed(db, ident, channel["identity"]):
                    continue
                queue(db,'public',int(channel['identity']),'sendPhoto',
                      {'photo':card['photo'],'caption':body,'reply_markup':{'inline_keyboard':card_buttons}},
                      c['id'],selection_version=selection_version,public_message=ident)
        else:
            public(db,c,'ai',body,card_buttons,selection_version=selection_version)
    transfer = None
    if c['mode'] == 'waiting':
        transfer = db.execute(
            'SELECT * FROM transfers WHERE case_id=%s AND answered IS NULL ORDER BY opened DESC LIMIT 1',
            (c['id'],),
        ).fetchone()
    if transfer:
        changed = any(c['state'].get(key) != p.get(key) for key in
                      ('people', 'party_sizes', 'route', 'start', 'end', 'date_options', 'chosen', 'phone', 'unconfirmed_departure'))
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
                    buttons = tourist_translation_buttons(c, tourist_turn_text(text, lang), message_id)
                    staff_text(db, chat, c['id'], revised, buttons, admin_summary=chat not in staff_ids,
                               translatable_summary=True)
    elif turn.get('handoff'):
        from .knowledge import reopened_question
        reopening = reopened_question(db,c,p,text)
        handoff(db,c,p,turn.get('handoff_request',text),cfg,reopening=reopening,itinerary=itinerary)
        return reply_id
    db.execute('UPDATE cases SET state=%s WHERE id=%s',(Jsonb(local_itinerary_profile(p, itinerary, c["id"])),c['id']))
    return reply_id


def book_answer_audit(db, case, profile, question, reply, basis):
    last = db.execute("""
        SELECT e.actor FROM booking_events e JOIN bookings b ON b.case_id=e.case_id
        WHERE e.case_id=%s AND b.status!='cancelled' AND e.kind IN ('book','move')
        ORDER BY e.id DESC LIMIT 1
    """, (case['id'],)).fetchone()
    if not last:
        return
    chat = last['actor']
    confirmed_by = basis.get('staff_confirmation')
    if confirmed_by:
        record = db.execute('SELECT actor FROM messages WHERE id=%s AND case_id=%s',
                            (confirmed_by,case['id'])).fetchone()
        if record and record['actor']:
            chat = record['actor']
    cfg = config(db)
    if chat not in set(cfg['staff']['telegram_ids']) | set(administrator_chats(db,cfg)):
        return
    ensure_topic(db,case,chat)
    reference = basis.get('program') or basis['text']
    staff_text(db,chat,case['id'],f"Вопрос туриста\n{question}\n\nОтвет помощника\n{reply}\n\nОснование\n{reference}")
    profile['booking_answer_recipient'] = chat


def public_menu_text(text):
    for parameters, requests in PUBLIC_MENU.values():
        if text == parameters:
            return "/manual"
        if text == requests:
            return "/cases"
    return text


def public_navigation(text):
    text = public_menu_text(text)
    return (text == "/start" or text.partition(" ")[0] in {"/cases", "/continue", "/confirm", "/switch", "/history", "/combine"}
            or text.startswith("/start link_"))


def public_welcome(lang):
    _, requests = PUBLIC_MENU[lang]
    welcome = ("The bot is ready. Tell me what you're interested in or ask a question about your trip."
               if lang == "en" else "Бот запущен. Напишите, что вас интересует, или задайте вопрос о поездке.")
    return {"text": welcome, "reply_markup": {
        "keyboard": [[{"text": requests}]], "resize_keyboard": True, "is_persistent": True,
    }}


def case_access_filter(kind, identity):
    return ("""
        (EXISTS (SELECT 1 FROM channels WHERE kind=%s AND identity=%s AND case_id=c.id)
         OR EXISTS (SELECT 1 FROM memberships WHERE kind=%s AND identity=%s AND case_id=c.id))
    """, (kind, identity, kind, identity))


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


def telegram_cases(db, lang, active_case, identity, page, cfg):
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
    if active_case is not None:
        combine_label = "Combine with request" if lang == "en" else "Совместить с обращением"
        buttons.extend([{"text": f"{combine_label} №{row['id']}",
                         "callback_data": f"/combine {active_case} {row['id']}"}]
                       for row in visible if row["id"] != active_case)
    if len(rows) > count:
        buttons.append([{"text": "Earlier requests" if lang == "en" else "Предыдущие обращения",
                         "callback_data": f"/cases {visible[-1]['id']}"}])
    if not buttons:
        return {"text": "You have no requests yet." if lang == "en" else "У вас пока нет обращений."}
    return {"text": PUBLIC_MENU[lang][1], "reply_markup": {"inline_keyboard": buttons}}


def offer_combination(db, case, identity, requested, cfg, *, callback=False):
    from . import combined_itinerary
    en = case["lang"] == "en"
    source, separator, target = requested.partition(" ")
    if separator or callback:
        if source != str(case["id"]) or not target:
            return {"text": "Open this request before combining it." if en else
                            "Откройте исходное обращение перед объединением."}
        requested = target
    if not requested or len(requested) >= 19 or not requested.isdecimal():
        return {"text": "Choose a request to combine with this one." if en else "Выберите обращение для совместной поездки."}
    try:
        combined = combined_itinerary.combine(
            db, case["id"], int(requested), cfg["itinerary"],
            authorize=channel_case_authorizer(db, "telegram", identity, cfg),
        )
    except PermissionError:
        return {"text": "That request is unavailable." if en else "Это обращение недоступно."}
    except combined_itinerary.InvalidCombination:
        return {"text": "These requests cannot be combined." if en else "Эти обращения нельзя объединить."}
    numbers = ", ".join(f"№{number}" for number in combined["case_ids"])
    text = ("Combined requests: " if en else "Объединены обращения: ") + numbers + "."
    if conflict := combined["departure_conflict"]:
        actions = dialogue.departure_conflict_actions(conflict["requested"], conflict["existing"])
        text += "\n" + ("Which trip would you like to keep on that date?" if en
                        else "Какую поездку оставить на спорную дату?")
        return {"text": text, "navigation_scope": [combined["id"]], "reply_markup": {"inline_keyboard": [
            [{"text": action["text"], "callback_data": action["action"]}] for action in actions
        ]}}
    return {"text": text, "navigation_scope": [combined["id"]]}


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


def handle(db,bot,update):
    cfg=config(db)
    callback=update.get('callback_query',{})
    m=callback.get('message') or update.get('message',{})
    who=callback.get('from') or m.get('from',{})
    chat=m.get('chat',{})
    if chat.get('type')!='private' or who.get('id')!=chat.get('id'):return
    chat_id=chat['id']
    text=(callback.get('data') or m.get('text') or '').strip()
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
                SELECT c.id,c.lang FROM channels h JOIN cases c ON c.id=h.case_id
                WHERE h.kind='telegram' AND h.identity=%s AND ({CASE_NOT_EXPIRED})
            """, (str(chat_id), *retention_parameters(cfg))).fetchone()
            lang = locale["lang"] if locale else lang
            if text == "/start":
                args = public_welcome(lang)
            elif action == "/cases":
                args = telegram_cases(db, lang, locale["id"] if locale else None, str(chat_id), argument, cfg)
            elif locale:
                args = offer_combination(db, locale, str(chat_id), argument, cfg, callback=bool(callback))
            else:
                args = {"text": "Open a request first." if lang == "en" else "Сначала откройте обращение."}
            queue(db, "public", chat_id, "sendMessage", args,
                  locale["id"] if locale and "navigation_scope" in args else None)
            return
        c=channel_case(db,'telegram',str(chat_id),lang)
        if text.lower() in ('/en','/ru'):
            c['lang']=text[1:].lower()
            db.execute('UPDATE cases SET lang=%s WHERE id=%s',(c['lang'],c['id']))
        if public_navigation(text):
            from . import links
            if text == '/continue':
                en = c['lang'] == 'en'
                queue(db,bot,chat_id,'sendMessage',{
                    'text': 'Choose where to continue.' if en else 'Выберите, где продолжить диалог.',
                    'reply_markup': {'inline_keyboard': continue_buttons(c['lang'])},
                })
                return
            if text.split(' ',1)[0] == '/history':
                queue(db,bot,chat_id,'sendMessage',tourist_history(db,c,text.partition(' ')[2],cfg,str(chat_id)),c['id'])
                return
            try:
                if text.startswith('/start link_'):
                    code=links.claim(db,text.split('link_',1)[1],'telegram',str(chat_id))
                    reply=('Confirm in your original channel: ' if lang=='en' else 'Введите код в исходном канале: ')+code
                elif text.startswith('/confirm '):
                    links.confirm(db,'telegram',str(chat_id),text.split()[1]);reply='OK'
                elif text.startswith('/switch '):
                    num=int(text.split()[1])
                    permitted, params = case_access_filter("telegram", str(chat_id))
                    active = db.execute(f"""
                        SELECT c.* FROM cases c WHERE c.id=%s AND {permitted} AND ({CASE_NOT_EXPIRED})
                    """, (num, *params, *retention_parameters(cfg))).fetchone()
                    if not active:
                        raise ValueError()
                    db.execute("INSERT INTO memberships VALUES('telegram',%s,%s) ON CONFLICT DO NOTHING",
                               (str(chat_id), c["id"]))
                    db.execute("UPDATE channels SET case_id=%s WHERE kind='telegram' AND identity=%s",(num,str(chat_id)))
                    queue(db,bot,chat_id,'sendMessage',tourist_history(db,active,'',cfg,str(chat_id)),num)
                    return
                else:
                    target=text.split()[1]
                    if target not in ('widget','pwa'):raise ValueError()
                    reply=links.create(db,c['id'],'telegram',str(chat_id),target)
            except (ValueError,IndexError):reply='Link unavailable / Ссылка недействительна'
            queue(db,bot,chat_id,'sendMessage',{'text':reply});return
        tourist(db,c,text,cfg);return

    thread = m.get("message_thread_id")
    if not callback and text in {"Старт", "▶️ Старт"}:
        text = "/start"
    if not callback:
        return handle_staff(db, chat_id, thread, text, cfg, False)
    topic = db.execute("SELECT case_id FROM topics WHERE staff_id=%s AND thread=%s",
                       (chat_id, thread)).fetchone() if thread is not None else None
    feedback = StaffFeedback(chat_id, thread, topic["case_id"] if topic else None)
    current = staff_feedback.set(feedback)
    try:
        result = handle_staff(db, chat_id, thread, text, cfg, True)
        if not feedback.sent:
            args = {"text": feedback.fallback}
            if thread is not None:
                args["message_thread_id"] = thread
            queue(db, "staff", chat_id, "sendMessage", args)
        return result
    finally:
        staff_feedback.reset(current)


def handle_staff(db,chat_id,thread,text,cfg,callback):
    if not text:
        return
    authorized = chat_id in cfg['staff']['telegram_ids'] + administrator_chats(db,cfg)
    feedback = staff_feedback.get()
    if not authorized:
        if text == "/start":
            from .availability import change_availability
            change_availability(db, cfg, chat_id, text, callback, thread=thread)
            return
        if feedback:
            feedback.fallback = "Действие требует доступа к служебному боту. Обратитесь к администратору."
        return
    if callback and text.startswith('/retry '):
        from .failure_cycles import restart
        candidate=text.removeprefix('/retry ')
        if candidate.isdecimal():
            restarted = restart(db,int(candidate),chat=chat_id)
            if feedback:
                feedback.fallback = ("Повторная обработка запущена." if restarted
                                     else "Повтор недоступен. Проверьте текущий статус обработки в карточке.")
            return restarted
        return
    from .availability import change_availability
    if change_availability(db,cfg,chat_id,text,callback,thread=thread):
        return
    from .staff_navigation import navigate, refresh_cards
    if navigate(db,chat_id,text,thread,cfg):
        return
    c=db.execute(f"""
        SELECT c.*, ({CASE_NOT_EXPIRED}) AS history_available FROM topics t JOIN cases c ON c.id=t.case_id
        WHERE t.staff_id=%s AND t.thread=%s FOR UPDATE OF c
    """, (*retention_parameters(cfg), chat_id, thread)).fetchone()
    if not c:
        if thread is not None and not callback:
            # Recovery may resolve the association after a delayed creation receipt.
            raise ValueError('Unmapped staff message thread')
        return
    if not c["history_available"]:
        return
    from .team import command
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
    if text.startswith('/shown '):
        from .web_receipts import time_details
        ident = text.removeprefix('/shown ')
        if ident.isdigit():
            staff_text(db,chat_id,c['id'],time_details(db,int(ident),c['id']))
        return
    if not text.startswith('/'):
        from .team import public_reply
        public_reply(db,c,chat_id,text,cfg)
        refresh_cards(db,c['id'],[chat_id],cfg)
