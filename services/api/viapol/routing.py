import uuid
from datetime import datetime
from zoneinfo import ZoneInfo

from psycopg.types.json import Jsonb
from . import dialogue
from .store import channel_case, config, message


def queue(db, bot, chat, method, args, case=None, topic=False, transfer=None, selection_version=None):
    result=db.execute('INSERT INTO outbox(bot,target,method,args,case_id,in_topic,transfer,selection_version) VALUES(%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id',
               (bot,chat,method,Jsonb(args),case,topic,transfer,selection_version)).fetchone()
    db.execute("SELECT pg_notify('viapol_delivery','')")
    return result['id']


def public(db,c,author,body,buttons=None,selection_version=None):
    message(db,c['id'],author,body)
    for channel in db.execute("SELECT identity FROM channels WHERE kind='telegram' AND case_id=%s",(c['id'],)):
        args={'text':body}
        if buttons:args['reply_markup']={'inline_keyboard':buttons}
        queue(db,'public',int(channel['identity']),'sendMessage',args,c['id'],selection_version=selection_version)


def staff_text(db,chat,case,text,buttons=None,transfer=None):
    args={'text':text}
    if buttons:args['reply_markup']={'inline_keyboard':buttons}
    queue(db,'staff',chat,'sendMessage',args,case,True,transfer)


def card_text(card,lang):
    en=lang=='en'
    lines=[card['title'],card['route'],card['date']+' · '+card['price'],
           ('Published availability: ' if en else 'На сайте мест: ')+card['seats']]
    if card.get('cached'):lines.append(('Last checked: ' if en else 'Сохранённые данные от ')+card['checked'])
    return '\n'.join(lines)


def summary(c, p, request):
    en = c['lang'] == 'en'
    card = p.get('chosen')
    if request.startswith('pick:'):
        request = 'Reserve this departure' if en else 'Зарезервировать выезд'
    lines = [
        ('Request: ' if en else 'Просьба: ') + request,
        f"№{c['id']} · " + (card['title'] if card else p.get('route', 'Виаполь')),
        ('Group: ' if en else 'Участники: ') + str(p.get('people', '?')),
        ('Contact: ' if en else 'Контакт: ') + p.get('phone', '—'),
        card_text(card, c['lang']) if card else p.get('start', '—'),
    ]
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


def deliver_summary(db,c,transfer,chat):
    new=db.execute('INSERT INTO transfer_recipients VALUES(%s,%s) ON CONFLICT DO NOTHING RETURNING chat',(transfer['id'],chat)).fetchone()
    if not new:return
    ensure_topic(db,c,chat)
    buttons=[[{'text':'Переписка','callback_data':'/history'},{'text':'Взять диалог','callback_data':f"/take {c['assignment_version']}"}]]
    staff_text(db,chat,c['id'],summary(c,c['state'],transfer['requested']),buttons,transfer=transfer['id'])
    db.execute("INSERT INTO tasks(case_id,staff_id,kind) VALUES(%s,%s,'reply') ON CONFLICT DO NOTHING",(c['id'],chat))


def handoff(db,c,p,request,cfg):
    from .calendar import deadlines
    today=datetime.now(ZoneInfo(cfg['work_calendar']['timezone']))
    c=db.execute("UPDATE cases SET mode='waiting',owner=NULL,state=%s,assignment_version=assignment_version+1 WHERE id=%s RETURNING *",(Jsonb(p),c['id'])).fetchone()
    alert,due,remaining=deadlines(cfg,today)
    transfer=db.execute("INSERT INTO transfers(id,case_id,requested,alert_at,due_at,revision) VALUES(%s,%s,%s,%s,%s,(SELECT revision FROM settings)) RETURNING *",(uuid.uuid4(),c['id'],request,alert,due)).fetchone()
    if due:
        label=due.strftime('%d.%m.%Y %H:%M %Z')
        body=('A member of staff will contact you. Expected by ' if c['lang']=='en' else 'Сотрудник свяжется с вами в ближайшее время. Ориентир ответа — до ')+label+'.'
        if remaining is not None:
            body+=(f' The office closes in {remaining} min; staff may reply today.' if c['lang']=='en' else f' До закрытия {remaining} мин. Если сотрудники успеют, ответят сегодня.')
        public(db,c,'system',body)
    chats=db.execute('SELECT chat FROM staff WHERE available AND checked=%s AND chat=ANY(%s::bigint[])',(today.date(),cfg['staff']['telegram_ids'])).fetchall()
    for staff in chats:deliver_summary(db,c,transfer,staff['chat'])


def tourist(db,c,text,cfg):
    lang=c['lang']; en=lang=='en';p=c['state'].copy()
    message(db,c['id'],'tourist',text)
    db.execute('UPDATE cases SET last_tourist=now() WHERE id=%s',(c['id'],))
    if c['mode']=='human':
        forward_to_owner(db, c, text)
        return
    turn=dialogue.build_graph(db).invoke({'text':text,'cfg':cfg,'lang':lang,'profile':p,'case_id':c['id']})
    publish_turn(db,c,text,cfg,turn)


def forward_to_owner(db,c,text):
    staff_text(db,c['owner'],c['id'],text)
    db.execute("INSERT INTO tasks(case_id,staff_id,kind) VALUES(%s,%s,'reply') ON CONFLICT DO NOTHING",(c['id'],c['owner']))


def publish_turn(db,c,text,cfg,turn):
    lang=c['lang']; en=lang=='en'; p=turn['profile'];reply=turn['reply']
    selection_version = c['selection_version'] if turn.get('cards') else None
    if not p.get('contact_offered') and not p.get('phone'):
        reply+='\n'+('You can leave a phone number for a callback, or continue here.' if en else 'Можете оставить номер для звонка или продолжить здесь.')
        p['contact_offered']=True
    public(db,c,'ai',reply,selection_version=selection_version)
    for card in turn.get('cards',[]):
        body=card_text(card,lang)
        label='I want to go' if en else 'Хочу поехать'
        public(db,c,'ai',body,[[{'text':label,'callback_data':'pick:'+card['key']}]],selection_version=selection_version)
    transfer = None
    if c['mode'] == 'waiting':
        transfer = db.execute(
            'SELECT * FROM transfers WHERE case_id=%s AND answered IS NULL ORDER BY opened DESC LIMIT 1',
            (c['id'],),
        ).fetchone()
    if transfer:
        changed = any(c['state'].get(key) != p.get(key) for key in
                      ('people', 'route', 'start', 'end', 'chosen', 'phone', 'unconfirmed_departure'))
        if changed or turn.get('handoff'):
            request = text if turn.get('handoff') else transfer['requested']
            if turn.get('handoff'):
                db.execute('UPDATE transfers SET requested=%s WHERE id=%s', (text, transfer['id']))
            label = 'Tourist update: ' if en else 'Уточнение туриста: '
            text_for_staff = label + (('Departure selected' if en else 'Выбран выезд')
                                      if text.startswith('pick:') else text)
            revised = text_for_staff + '\n' + summary(c, p, request)
            for recipient in db.execute('SELECT chat FROM transfer_recipients WHERE transfer=%s',
                                        (transfer['id'],)):
                staff_text(db, recipient['chat'], c['id'], revised)
    elif turn.get('handoff'):
        handoff(db,c,p,text,cfg)
    db.execute('UPDATE cases SET state=%s WHERE id=%s',(Jsonb(p),c['id']))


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
        if text.startswith(('/continue ', '/start link_', '/confirm ', '/switch ')) or text=='/cases':
            from . import links
            try:
                if text.startswith('/start link_'):
                    code=links.claim(db,text.split('link_',1)[1],'telegram',str(chat_id))
                    reply=('Confirm in your original channel: ' if lang=='en' else 'Введите код в исходном канале: ')+code
                elif text.startswith('/confirm '):
                    links.confirm(db,'telegram',str(chat_id),text.split()[1]);reply='OK'
                elif text=='/cases':
                    nums=db.execute("SELECT case_id FROM memberships WHERE kind='telegram' AND identity=%s",(str(chat_id),))
                    reply=' / '.join('/switch '+str(n['case_id']) for n in nums) or str(c['id'])
                elif text.startswith('/switch '):
                    num=int(text.split()[1])
                    if not db.execute("SELECT FROM memberships WHERE kind='telegram' AND identity=%s AND case_id=%s",(str(chat_id),num)).fetchone():raise ValueError()
                    db.execute("UPDATE channels SET case_id=%s WHERE kind='telegram' AND identity=%s",(num,str(chat_id)));reply=f"№{num}"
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
    if chat_id not in cfg['staff']['telegram_ids']+cfg['team']['administrator_telegram_ids']:return
    from .availability import change_availability
    if change_availability(db,cfg,chat_id,text,bool(callback)):
        return
    if text in ('/queue','/urgent','/all'):
        if text=='/all':
            rows=db.execute('SELECT id AS case_id,mode AS label FROM cases ORDER BY id DESC').fetchall()
        else:
            rows=db.execute("SELECT case_id, CASE WHEN urgent THEN 'Срочно · ' ELSE '' END || kind AS label FROM tasks WHERE staff_id=%s AND closed IS NULL AND (%s=false OR urgent) ORDER BY opened,id",(chat_id,text=='/urgent')).fetchall()
        queue(db,'staff',chat_id,'sendMessage',{'text':'\n'.join(f"№{r['case_id']} · {r['label']}" for r in rows) or 'Нет задач.'})
        return
    if text.startswith('/open '):
        number=text.removeprefix('/open ').strip()
        if number.isdigit():
            case=db.execute('SELECT * FROM cases WHERE id=%s',(int(number),)).fetchone()
            if case:
                ensure_topic(db,case,chat_id)
                staff_text(db,chat_id,case['id'],summary(case,case['state'],'Просмотр'),[[{'text':'Переписка','callback_data':'/history'},{'text':'Взять диалог','callback_data':f"/take {case['assignment_version']}"}]])
        return
    c=db.execute('SELECT c.* FROM topics t JOIN cases c ON c.id=t.case_id WHERE t.staff_id=%s AND t.thread=%s FOR UPDATE OF c',(chat_id,m.get('message_thread_id'))).fetchone()
    if not c:
        if m.get('message_thread_id') is not None:
            # Recovery may resolve the association after a delayed creation receipt.
            raise ValueError('Unmapped staff message thread')
        return
    from .team import command
    if command(db,c,chat_id,text,cfg):return
    if text=='/history':
        rows=db.execute("SELECT author,body FROM messages WHERE case_id=%s AND (author!='draft' OR actor=%s) ORDER BY id DESC LIMIT %s",(c['id'],chat_id,cfg['handoff']['staff_history_page_size'])).fetchall()
        staff_text(db,chat_id,c['id'],'\n'.join(r['author']+' · '+r['body'] for r in reversed(rows)) or '—');return
    if text.startswith('/note '):
        message(db,c['id'],'staff_note',text[6:],False,chat_id);return
    if c['owner'] not in (None,chat_id):
        message(db,c['id'],'draft',text,False,chat_id)
        staff_text(db,chat_id,c['id'],'Диалог уже ведёт другой сотрудник. Ваш ответ не отправлен. Черновик: '+text)
        return
    if text=='/ai' and c['owner']==chat_id:
        db.execute("UPDATE cases SET mode='ai',owner=NULL WHERE id=%s",(c['id'],))
        public(db,c,'system','Back with the assistant.' if c['lang']=='en' else 'Подбор снова ведёт помощник.');return
    if c['mode'] not in ('human','waiting'):return
    db.execute("UPDATE cases SET mode='human',owner=%s,assignment_version=assignment_version+CASE WHEN owner IS NULL THEN 1 ELSE 0 END WHERE id=%s",(chat_id,c['id']))
    db.execute("UPDATE tasks SET closed=now() WHERE case_id=%s AND kind='reply' AND closed IS NULL",(c['id'],))
    db.execute("UPDATE transfers SET answered=now(),outcome='text' WHERE case_id=%s AND answered IS NULL",(c['id'],))
    public(db,c,'staff',('Viapol staff' if c['lang']=='en' else 'Сотрудник Виаполя')+' · '+text)
