import re
import uuid
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from psycopg.types.json import Jsonb
from . import dialogue
from .delivery import CASE_NOT_EXPIRED, retention_parameters
from .store import channel_case, config, message
from .staff_access import administrator_chats


def departure_button_text(lang):
    return "I want to go" if lang == "en" else "Хочу поехать"


def tourist_turn_text(text, lang):
    return departure_button_text(lang) if text.startswith("pick:") else text


def visible_message(row, lang):
    if row["author"] == "tourist":
        return row | {"body": tourist_turn_text(row["body"], lang)}
    return row


def queue(db, bot, chat, method, args, case=None, topic=False, transfer=None, selection_version=None, public_message=None, admin_summary=False):
    result=db.execute('INSERT INTO outbox(bot,target,method,args,case_id,in_topic,transfer,selection_version,public_message,admin_summary) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id',
               (bot,chat,method,Jsonb(args),case,topic,transfer,selection_version,public_message,admin_summary)).fetchone()
    db.execute("SELECT pg_notify('viapol_delivery','')")
    return result['id']


def public(db,c,author,body,buttons=None,selection_version=None,actor=None,*,primary_answer=False):
    actor = actor if actor is not None else c.get("owner") if author == "staff" else None
    ident = message(db,c['id'],author,body,actor=actor,primary_answer=primary_answer)
    for channel in db.execute("SELECT identity FROM channels WHERE kind='telegram' AND case_id=%s",(c['id'],)):
        args={'text':body}
        if buttons:args['reply_markup']={'inline_keyboard':buttons}
        queue(db,'public',int(channel['identity']),'sendMessage',args,c['id'],
              selection_version=selection_version,public_message=ident)
    if author in {'staff', 'admin'}:
        for channel in db.execute("""
            SELECT m.identity FROM memberships m JOIN channels a ON a.kind=m.kind AND a.identity=m.identity
            WHERE m.kind='telegram' AND m.case_id=%s AND a.case_id<>%s
        """,(c['id'],c['id'])):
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


def staff_text(db,chat,case,text,buttons=None,transfer=None,admin_summary=False):
    args={'text':text}
    if buttons:args['reply_markup']={'inline_keyboard':buttons}
    queue(db,'staff',chat,'sendMessage',args,case,True,transfer,admin_summary=admin_summary)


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
        confirmed, possible = sizes
        additional = possible - confirmed
        group = (f"{confirmed} confirmed, {additional} more may join." if en else
                 f"{confirmed} подтвердили, ещё {additional} могут присоединиться.")
        if date := p.get("party_decision_date"):
            group += (" Decision expected on " if en else " Срок решения — ") + date + "."
        group += (" Please verify whether participants can join later." if en else
                  " Уточнить возможность присоединиться позже.")
        lines.insert(3, group)
    if len(p.get("selected_departures", [])) > 1:
        label = "Combined itinerary" if en else "Совместный маршрут"
        lines.append(label + ": " + "; ".join(
            item["title"] + " · " + item["date"] for item in p["selected_departures"]))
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
    new=db.execute('INSERT INTO transfer_recipients VALUES(%s,%s) ON CONFLICT DO NOTHING RETURNING chat',(transfer['id'],chat)).fetchone()
    if not new:return
    ensure_topic(db,c,chat)
    buttons=[[{'text':'Переписка','callback_data':'/history'},{'text':'Взять диалог','callback_data':f"/take {c['assignment_version']}"}]]
    text = summary(c,c['state'],transfer['requested'])
    due = transfer['due_at']
    urgent = due is not None and due <= datetime.now(due.tzinfo)
    if due is not None:
        if urgent:
            label = 'Urgent · original deadline' if c['lang']=='en' else 'Срочно · срок ответа'
        else:
            label = 'Expected reply by' if c['lang']=='en' else 'Ориентир ответа'
        zone = ZoneInfo(config(db)['work_calendar']['timezone'])
        text += '\n' + label + ' · ' + due.astimezone(zone).strftime('%d.%m.%Y %H:%M %Z')
    staff_text(db,chat,c['id'],text,buttons,transfer=transfer['id'],admin_summary=admin_summary)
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


def handoff(db,c,p,request,cfg,*,reopening=None):
    from .calendar import deadlines
    today=datetime.now(ZoneInfo(cfg['work_calendar']['timezone']))
    if p.get("move_requested"):
        booking = db.execute("SELECT number, departure FROM bookings WHERE case_id=%s AND status!='cancelled'",
                             (c["id"],)).fetchone()
        if booking:
            p = p | {"original_booking": booking}
    c=db.execute("UPDATE cases SET mode='waiting',owner=NULL,state=%s,assignment_version=assignment_version+1 WHERE id=%s RETURNING *",(Jsonb(p),c['id'])).fetchone()
    alert,due,remaining=deadlines(cfg,today)
    if reopening:
        extra = timedelta(minutes=cfg['handoff']['reopened_question_extra_minutes'])
        alert = reopening['alert_at'] + extra if reopening['alert_at'] else None
        due = reopening['due_at'] + extra if reopening['due_at'] else None
        remaining = None
    transfer=db.execute("INSERT INTO transfers(id,case_id,requested,alert_at,due_at,revision) VALUES(%s,%s,%s,%s,%s,(SELECT revision FROM settings)) RETURNING *",(uuid.uuid4(),c['id'],request,alert,due)).fetchone()
    has_recipient = deliver_to_recipients(db, c, transfer, cfg, today.date())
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
    lang=c['lang']; en=lang=='en';p=c['state'].copy()
    message(db,c['id'],'tourist',tourist_turn_text(text, lang))
    db.execute('UPDATE cases SET last_tourist=now() WHERE id=%s',(c['id'],))
    if c['mode']=='human':
        forward_to_owner(db, c, text)
        return
    turn=dialogue.build_graph(db).invoke({'text':text,'cfg':cfg,'lang':lang,'profile':p,'case_id':c['id']})
    publish_turn(db,c,text,cfg,turn)


def forward_to_owner(db,c,text):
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
    staff_text(db,c['owner'],c['id'],text)
    db.execute("INSERT INTO tasks(case_id,staff_id,kind) VALUES(%s,%s,'reply') ON CONFLICT DO NOTHING",(c['id'],c['owner']))
    from .staff_navigation import refresh_cards
    refresh_cards(db,c['id'],[c['owner']],config(db))


def continue_buttons(lang):
    website, app = ("Continue on the website", "Continue in the app") if lang == "en" else (
        "Продолжить на сайте", "Продолжить в приложении")
    return [
        [{"text": website, "callback_data": "/continue widget"}],
        [{"text": app, "callback_data": "/continue pwa"}],
    ]


def publish_turn(db,c,text,cfg,turn):
    lang=c['lang']; en=lang=='en'; p=turn['profile'];reply=turn['reply']
    selection_version = c['selection_version'] if turn.get('cards') else None
    first_reply = not p.get('contact_offered')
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
            for channel in db.execute("SELECT identity FROM channels WHERE kind='telegram' AND case_id=%s",(c['id'],)):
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
                      ('people', 'party_sizes', 'route', 'start', 'end', 'chosen', 'phone', 'unconfirmed_departure'))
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
        handoff(db,c,p,turn.get('handoff_request',text),cfg,reopening=reopening)
        return reply_id
    db.execute('UPDATE cases SET state=%s WHERE id=%s',(Jsonb(p),c['id']))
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


def public_navigation(text):
    return text == '/cases' or text.split(' ',1)[0] in {'/continue','/confirm','/switch','/history'} or text.startswith('/start link_')


def tourist_history(db, case, arg, cfg):
    count = cfg['handoff']['staff_history_page_size']
    before = int(arg) if arg.isdecimal() and len(arg)<19 else None
    rows = db.execute("""
        SELECT id,author,body FROM messages WHERE case_id=%s AND public AND (%s::bigint IS NULL OR id<%s)
        ORDER BY id DESC LIMIT %s
    """, (case['id'],before,before,count+1)).fetchall()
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
    if not text:return
    if bot=='public':
        lang='en' if who.get('language_code','').startswith('en') else 'ru'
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
                queue(db,bot,chat_id,'sendMessage',tourist_history(db,c,text.partition(' ')[2],cfg),c['id'])
                return
            try:
                if text.startswith('/start link_'):
                    code=links.claim(db,text.split('link_',1)[1],'telegram',str(chat_id))
                    reply=('Confirm in your original channel: ' if lang=='en' else 'Введите код в исходном канале: ')+code
                elif text.startswith('/confirm '):
                    links.confirm(db,'telegram',str(chat_id),text.split()[1]);reply='OK'
                elif text=='/cases':
                    nums = db.execute(f"""
                        SELECT m.case_id FROM memberships m JOIN cases c ON c.id=m.case_id
                        WHERE m.kind='telegram' AND m.identity=%s AND ({CASE_NOT_EXPIRED})
                        ORDER BY m.case_id DESC LIMIT %s
                    """, (str(chat_id), *retention_parameters(cfg), cfg['handoff']['staff_history_page_size'])).fetchall()
                    choices = [[{'text':f"№{row['case_id']}", 'callback_data':f"/switch {row['case_id']}"}] for row in nums]
                    queue(db,bot,chat_id,'sendMessage',{
                        'text':'My conversations' if c['lang']=='en' else 'Мои диалоги',
                        'reply_markup':{'inline_keyboard':choices or [[{'text':f"№{c['id']}",'callback_data':'/history'}]]},
                    })
                    return
                elif text.startswith('/switch '):
                    num=int(text.split()[1])
                    active = db.execute(f"""
                        SELECT c.* FROM memberships m JOIN cases c ON c.id=m.case_id
                        WHERE m.kind='telegram' AND m.identity=%s AND m.case_id=%s AND ({CASE_NOT_EXPIRED})
                    """, (str(chat_id), num, *retention_parameters(cfg))).fetchone()
                    if not active:
                        raise ValueError()
                    db.execute("UPDATE channels SET case_id=%s WHERE kind='telegram' AND identity=%s",(num,str(chat_id)))
                    queue(db,bot,chat_id,'sendMessage',tourist_history(db,active,'',cfg),num)
                    return
                else:
                    target=text.split()[1]
                    if target not in ('widget','pwa'):raise ValueError()
                    reply=links.create(db,c['id'],'telegram',str(chat_id),target)
            except (ValueError,IndexError):reply='Link unavailable / Ссылка недействительна'
            queue(db,bot,chat_id,'sendMessage',{'text':reply});return
        tourist(db,c,text,cfg);return
    if callback and text.startswith('/retry '):
        from .failure_cycles import restart
        candidate=text.removeprefix('/retry ')
        if candidate.isdecimal():
            return restart(db,int(candidate),chat=chat_id)
        return
    if chat_id not in cfg['staff']['telegram_ids']+administrator_chats(db,cfg):return
    from .availability import change_availability
    if change_availability(db,cfg,chat_id,text,bool(callback)):
        return
    from .staff_navigation import navigate, refresh_cards
    if navigate(db,chat_id,text,m.get('message_thread_id'),cfg):
        return
    c=db.execute(f"""
        SELECT c.*, ({CASE_NOT_EXPIRED}) AS history_available FROM topics t JOIN cases c ON c.id=t.case_id
        WHERE t.staff_id=%s AND t.thread=%s FOR UPDATE OF c
    """, (*retention_parameters(cfg), chat_id, m.get('message_thread_id'))).fetchone()
    if not c:
        if m.get('message_thread_id') is not None:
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
