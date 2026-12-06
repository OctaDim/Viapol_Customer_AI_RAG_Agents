import uuid
from datetime import datetime
from zoneinfo import ZoneInfo
from psycopg.types.json import Jsonb

from .store import message
from .routing import public,staff_text,ensure_topic,handoff


def assign(db,c,chat):
    old=c['owner']
    db.execute("UPDATE cases SET owner=%s,mode='human',assignment_version=assignment_version+1 WHERE id=%s",(chat,c['id']))
    db.execute("UPDATE invitations SET state='expired' WHERE case_id=%s AND state='pending'",(c['id'],))
    pending=db.execute("UPDATE tasks SET closed=now() WHERE case_id=%s AND kind IN ('reply','accept') AND closed IS NULL RETURNING kind",(c['id'],)).fetchall()
    if any(t['kind']=='reply' for t in pending):
        db.execute("INSERT INTO tasks(case_id,staff_id,kind) VALUES(%s,%s,'reply')",(c['id'],chat))
    if old and old!=chat:staff_text(db,old,c['id'],'Ведущий изменился.')
    public(db,c,'system','A member of Viapol staff is now with you.' if c['lang']=='en' else 'Разговор продолжает сотрудник Виаполя.')


def command(db,c,chat,text,cfg):
    name,_,arg=text.partition(' ')
    if name not in ('/take','/transfer','/accept','/decline','/ask','/internal','/add','/book','/move','/cancel','/number','/phone','/return_staff','/finish'):return False
    notify=lambda body:staff_text(db,chat,c['id'],body)
    today=datetime.now(ZoneInfo(cfg['work_calendar']['timezone'])).date()
    admins=cfg['team']['administrator_telegram_ids']
    if name=='/take':
        if arg and arg!=str(c['assignment_version']):notify('Назначение уже изменилось.');return True
        if c['owner']!=chat:assign(db,c,chat)
        return True
    if name=='/add' and chat in admins and arg:
        public(db,c,'admin',('Viapol administrator · ' if c['lang']=='en' else 'Администратор Виаполя · ')+arg)
        if c['owner'] and c['owner']!=chat:staff_text(db,c['owner'],c['id'],'Администратор Виаполя · '+arg)
        return True
    if name in ('/accept','/decline'):
        inv=db.execute("SELECT * FROM invitations WHERE id::text=%s AND recipient=%s AND case_id=%s AND state='pending' FOR UPDATE",(arg,chat,c['id'])).fetchone()
        available=db.execute('SELECT FROM staff WHERE chat=%s AND available AND checked=%s',(chat,today)).fetchone()
        if not inv or inv['version']!=c['assignment_version'] or not available:notify('Приглашение недоступно.');return True
        db.execute('UPDATE invitations SET state=%s WHERE id=%s',('accepted' if name=='/accept' else 'declined',inv['id']))
        if name=='/accept':assign(db,c,chat)
        else:
            db.execute("UPDATE tasks SET closed=now() WHERE case_id=%s AND staff_id=%s AND kind='accept' AND closed IS NULL",(c['id'],chat))
            staff_text(db,inv['sender'],c['id'],'Сотрудник отклонил приглашение.')
        return True
    if name in ('/ask','/internal'):
        target,_,body=arg.partition(' ')
        if not target.isdecimal() or int(target) not in cfg['staff']['telegram_ids']+admins or not body:notify('Укажите ID коллеги и текст.');return True
        peer=int(target)
        ensure_topic(db,c,peer);message(db,c['id'],'staff_note',body,False,chat)
        staff_text(db,peer,c['id'],f'Только команда · {chat}: '+body)
        if name=='/ask':
            db.execute("INSERT INTO tasks(case_id,staff_id,kind) VALUES(%s,%s,%s) ON CONFLICT DO NOTHING",(c['id'],peer,'colleague:'+str(chat)))
        else:db.execute('UPDATE tasks SET closed=now() WHERE case_id=%s AND staff_id=%s AND kind=%s AND closed IS NULL',(c['id'],chat,'colleague:'+target))
        return True
    if c['owner']!=chat:notify('Для операции требуется ведущий.');return True
    if name=='/transfer':
        choices=db.execute('SELECT chat FROM staff WHERE chat<>%s AND chat=ANY(%s::bigint[]) AND checked=%s AND available',(chat,cfg['staff']['telegram_ids'],today)).fetchall()
        if not arg:
            buttons=[[{'text':str(r['chat']),'callback_data':'/transfer '+str(r['chat'])}] for r in choices]
            staff_text(db,chat,c['id'],'Выберите получателя.' if buttons else 'Нет доступных сотрудников.',buttons)
            return True
        if arg not in [str(r['chat']) for r in choices]:notify('Сотрудник недоступен. Обновите список.');return True
        target=int(arg);inv=uuid.uuid4()
        db.execute("UPDATE invitations SET state='expired' WHERE case_id=%s AND state='pending'",(c['id'],))
        db.execute("UPDATE tasks SET closed=now() WHERE case_id=%s AND kind='accept' AND closed IS NULL",(c['id'],))
        db.execute('INSERT INTO invitations(id,case_id,sender,recipient,version) VALUES(%s,%s,%s,%s,%s)',(inv,c['id'],chat,target,c['assignment_version']))
        ensure_topic(db,c,target)
        from .routing import summary
        staff_text(db,target,c['id'],summary(c,c['state'],'Принять передачу'),[[{'text':'Принять','callback_data':'/accept '+str(inv)},{'text':'Отклонить','callback_data':'/decline '+str(inv)}]])
        db.execute("INSERT INTO tasks(case_id,staff_id,kind) VALUES(%s,%s,'accept') ON CONFLICT DO NOTHING",(c['id'],target))
    elif name=='/phone':
        db.execute("UPDATE transfers SET outcome='phone',answered=coalesce(answered,now()) WHERE id=(SELECT id FROM transfers WHERE case_id=%s ORDER BY opened DESC LIMIT 1)",(c['id'],))
        db.execute("UPDATE tasks SET closed=now() WHERE case_id=%s AND kind='reply' AND closed IS NULL",(c['id'],))
        message(db,c['id'],'system','Общение переведено в звонок.',False,chat);notify('Принято · телефонный звонок')
    elif name=='/return_staff':handoff(db,c,c['state'],'Завершить бронирование',cfg)
    elif name=='/finish':
        db.execute("UPDATE cases SET mode='closed',owner=NULL,assignment_version=assignment_version+1 WHERE id=%s",(c['id'],))
        notify('Консультация завершена.')
    elif name in ('/book','/move','/number','/cancel'):
        booking=db.execute('SELECT * FROM bookings WHERE case_id=%s',(c['id'],)).fetchone()
        dep=c['state'].get('chosen')
        if name=='/book' and booking and booking['status']!='cancelled':notify('Бронь уже оформлена.');return True
        if name!='/book' and (not booking or booking['status']=='cancelled'):notify('Нет действующей брони.');return True
        if name in ('/book','/move') and not dep:notify('Сначала выберите выезд.');return True
        if name=='/number' and not arg:notify('Введите исправленный номер.');return True
        if name=='/cancel' and not arg:notify('Введите причину отказа.');return True
        if name=='/move' and dep['key']==booking['departure']['key']:notify('Нужен согласованный новый выезд.');return True
        labels={'/book':('Бронь оформлена','Booking confirmed'),'/move':('Перенос брони','Booking moved'),'/number':('Номер брони исправлен','Booking number corrected'),'/cancel':('Бронь отменена','Booking cancelled')}
        if name=='/book':
            db.execute("""INSERT INTO bookings(case_id,status,number,departure) VALUES(%s,'booked',%s,%s) ON CONFLICT(case_id) DO UPDATE SET status='booked',number=excluded.number,departure=excluded.departure,reason=''""",(c['id'],arg,Jsonb(dep)))
        elif name=='/move':db.execute("UPDATE bookings SET status='moved',departure=%s WHERE case_id=%s",(Jsonb(dep),c['id']))
        elif name=='/number':db.execute('UPDATE bookings SET number=%s WHERE case_id=%s',(arg,c['id']))
        else:db.execute("UPDATE bookings SET status='cancelled',reason=%s WHERE case_id=%s",(arg,c['id']))
        db.execute('INSERT INTO booking_events(case_id,kind,actor) VALUES(%s,%s,%s)',(c['id'],name[1:],chat))
        actual=dep if name in ('/book','/move') else booking['departure']
        body=labels[name][c['lang']=='en']+' · '+actual['title']+' · '+actual['date']
        if name=='/move':body+=' ('+booking['departure']['date']+' → '+actual['date']+')'
        if name in ('/number','/book') and arg:body+=' · № '+arg
        public(db,c,'staff',body)
    return True
