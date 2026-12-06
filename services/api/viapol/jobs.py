import json
import os
import subprocess
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo
from . import catalog, routing
from .store import config


def run(db,name,scheduled=False,*,operation=None):
    cfg=config(db)
    now=datetime.now(ZoneInfo(cfg['work_calendar']['timezone']))
    if scheduled:
        db.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",('schedule:'+name,))
        last=db.execute('SELECT finished FROM job_ticks WHERE name=%s',(name,)).fetchone()
        interval=cfg['scheduler']['maintenance_minutes']
        if name=='catalog':interval=cfg['catalog']['departures_refresh_minutes']
        if name=='knowledge-recovery':interval=cfg['knowledge_base']['recovery_probe_interval_minutes']
        if name=='recover-events':interval=cfg['telegram_ingress']['recovery_interval_minutes']
        if name=='backup-application':interval=cfg['backup']['application']['interval_minutes']
        if last and (now-last['finished']).total_seconds()<interval*60:return 'not due'
        if name in ('programs','retention'):
            at=cfg['catalog']['programs_refresh_local_time'] if name=='programs' else cfg['scheduler']['retention_local_time']
            if now.strftime('%H:%M')<at or (last and last['finished'].astimezone(now.tzinfo).date()==now.date()):return 'not due'
        db.execute('INSERT INTO job_ticks VALUES(%s,%s) ON CONFLICT(name) DO UPDATE SET finished=excluded.finished',(name,now))
    if name == 'backup-application':
        return backup_application(cfg['backup']['application'], operation)
    if name=='escalations':
        pending=db.execute('SELECT * FROM transfers WHERE answered IS NULL AND alerted IS NULL AND alert_at<=now() FOR UPDATE SKIP LOCKED').fetchall()
        for transfer in pending:
            c=db.execute('UPDATE cases SET escalated=true WHERE id=%s RETURNING *',(transfer['case_id'],)).fetchone()
            for chat in cfg['team']['administrator_telegram_ids']:
                routing.ensure_topic(db,c,chat)
                routing.staff_text(db,chat,c['id'],'Ожидает ответа · '+routing.summary(c,c['state'],transfer['requested']),[[{'text':'Взять диалог','callback_data':f"/take {c['assignment_version']}"}]])
            db.execute('UPDATE transfers SET alerted=now() WHERE id=%s',(transfer['id'],))
        return len(pending)
    if name=='recover-events':
        from .ingress import process_one
        return [process_one(bot) for bot in ('public','staff')]
    if name=='knowledge-recovery':
        from .knowledge import recover
        return recover(db,cfg)
    if name in ('catalog','programs'):
        return len(catalog.refresh(db,cfg))
    if name=='retention':
        return db.execute("""DELETE FROM cases WHERE last_tourist<now()-
            (CASE WHEN escalated THEN %s ELSE %s END)*interval '1 day'""",
            (cfg['conversation']['admin_history_retention_days'],cfg['conversation']['history_retention_days'])).rowcount
    if name=='health-check':
        from .availability import health_check
        return health_check(db,cfg)
    cases=db.execute("""SELECT c.* FROM cases c WHERE mode='ai' AND state ? 'phone' AND
        (SELECT max(created_at) FROM messages WHERE case_id=c.id AND author='ai')<=now()-%s*interval '1 minute' FOR UPDATE SKIP LOCKED""",(cfg['handoff']['tourist_inactivity_minutes'],)).fetchall()
    for c in cases:routing.handoff(db,c,c['state'],'Обратный звонок / Callback',cfg)
    return len(cases)


def backup_application(settings, operation):
    if not settings["enabled"]:
        return "disabled"
    directory = Path(__file__).resolve().parents[1] / "backup"
    env = os.environ.copy()
    for key in ("endpoint", "bucket", "installation", "retention_days"):
        env["VIAPOL_BACKUP_" + key.upper()] = str(settings[key])
    command = [str(directory / ".venv/bin/python"), str(directory / "archive.py")]
    try:
        created = subprocess.run([*command, "create", "--operation", operation],
                                 env=env, check=True, capture_output=True, text=True)
        subprocess.run([*command, "prune"], env=env, check=True, capture_output=True, text=True)
        return json.loads(created.stdout)
    except (OSError, subprocess.SubprocessError, ValueError):
        # The archive script owns structured diagnostics. Do not log subprocess bodies.
        raise RuntimeError("Application PostgreSQL backup did not complete") from None
