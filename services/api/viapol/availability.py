"""Daily staff availability and reassignment of unattended conversations."""
from datetime import datetime, timedelta
from uuid import uuid4
from zoneinfo import ZoneInfo

from .calendar import intervals


def health_check(db, cfg, now=None):
    from .routing import queue, deliver_summary

    calendar=cfg["work_calendar"]
    now=now or datetime.now(ZoneInfo(calendar["timezone"]))
    today=now.date()
    shifts=sorted(intervals(calendar,today))
    if not shifts:
        return 0
    opening=shifts[0][0]
    earliest=opening-timedelta(minutes=calendar["staff_check_lead_minutes"])
    if not earliest <= now < shifts[-1][1]:
        return 0
    staff_ids=cfg["staff"]["telegram_ids"]
    issued=0
    for chat in staff_ids:
        nonce=uuid4()
        row=db.execute("""
            UPDATE staff SET check_date=%s,check_nonce=%s,available=false
            WHERE chat=%s AND check_date IS DISTINCT FROM %s RETURNING chat
        """,(today,nonce,chat,today)).fetchone()
        if row:
            queue(db,"staff",chat,"sendMessage",{
                "text":f"Проверка связи на {today:%d.%m.%Y}. Готовы получать обращения туристов?",
                "reply_markup":{"inline_keyboard":[[{"text":"Я на работе","callback_data":"/ready "+str(nonce)}]]}})
            issued+=1
    if now < opening+timedelta(minutes=calendar["previous_owner_check_grace_minutes"]):
        return issued
    # A new round keeps the previous deadlines and conversation identity.
    unattended=db.execute("""
       SELECT c.* FROM cases c JOIN staff s ON s.chat=c.owner
       WHERE c.mode='human' AND c.owner=ANY(%s::bigint[])
         AND c.assigned_at<%s AND s.checked IS DISTINCT FROM %s
       ORDER BY c.id FOR UPDATE OF c SKIP LOCKED
    """,(staff_ids,datetime.combine(today,datetime.min.time(),now.tzinfo),today)).fetchall()
    for case in unattended:
        previous=db.execute("""SELECT * FROM transfers WHERE case_id=%s
                            ORDER BY opened DESC,id DESC LIMIT 1""",(case["id"],)).fetchone()
        if not previous or previous["outcome"] == "phone":
            continue
        case=db.execute("""UPDATE cases SET mode='waiting',owner=NULL,
                         assignment_version=assignment_version+1 WHERE id=%s RETURNING *""",
                        (case["id"],)).fetchone()
        db.execute("UPDATE tasks SET closed=now() WHERE case_id=%s AND closed IS NULL AND kind IN ('reply','accept')",(case["id"],))
        db.execute("UPDATE invitations SET state='expired' WHERE case_id=%s AND state='pending'",(case["id"],))
        transfer=db.execute("""
           INSERT INTO transfers(id,case_id,requested,alert_at,due_at,revision)
             VALUES(%s,%s,%s,%s,%s,%s) RETURNING *
        """,(uuid4(),case["id"],previous["requested"],previous["alert_at"],previous["due_at"],previous["revision"])).fetchone()
        recipients=db.execute("""SELECT chat FROM staff WHERE available AND checked=%s
                              AND chat=ANY(%s::bigint[])""",(today,staff_ids)).fetchall()
        for recipient in recipients:
            deliver_summary(db,case,transfer,recipient["chat"])
    return issued


def change_availability(db,cfg,chat,text,is_button):
    from .routing import deliver_summary, queue

    action,_,nonce=text.partition(" ")
    if action not in ("/start","/break","/ready","/resume"):
        return False
    if action == "/start":
        queue(db,"staff",chat,"sendMessage",{"text":"Подтвердите выход кнопкой утренней проверки. /queue — нужен мой ответ, /all — все диалоги."})
        return True
    today=datetime.now(ZoneInfo(cfg["work_calendar"]["timezone"])).date()
    if action == "/ready":
        if not is_button:
            return True
        changed=db.execute("""UPDATE staff SET checked=%s,available=true
                            WHERE chat=%s AND check_date=%s AND check_nonce::text=%s
                              AND checked IS DISTINCT FROM %s RETURNING chat""",
                           (today,chat,today,nonce,today)).fetchone()
    else:
        available=action=="/resume"
        changed=db.execute("""UPDATE staff SET available=%s WHERE chat=%s AND checked=%s
                            AND available IS DISTINCT FROM %s RETURNING chat""",
                           (available,chat,today,available)).fetchone()
    if not changed:
        return True
    if action!="/break":
        for case in db.execute("SELECT * FROM cases WHERE mode='waiting' AND owner IS NULL ORDER BY id FOR UPDATE"):
            transfer=db.execute("""SELECT * FROM transfers WHERE case_id=%s AND answered IS NULL
                                  ORDER BY opened DESC,id DESC LIMIT 1""",(case['id'],)).fetchone()
            if transfer:
                deliver_summary(db,case,transfer,chat)
    button={"text":"Снова на работе","callback_data":"/resume"} if action=="/break" else {
        "text":"Приостановить новые обращения","callback_data":"/break"}
    queue(db,"staff",chat,"sendMessage",{"text":"Перерыв." if action=="/break" else "Вы принимаете обращения.",
                                        "reply_markup":{"inline_keyboard":[[button]]}})
    return True
