import json
import os
import subprocess
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo
from . import catalog, routing
from .delivery import CASE_NOT_EXPIRED, retention_parameters
from .store import config
from .staff_access import administrator_chats


def claim_scheduled_run(db, name, cfg):
    now = datetime.now(ZoneInfo(cfg["work_calendar"]["timezone"]))
    db.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", ("schedule:" + name,))
    last = db.execute("SELECT finished FROM job_ticks WHERE name=%s", (name,)).fetchone()
    section, key = {
        "catalog": ("catalog", "departures_refresh_minutes"),
        "knowledge-recovery": ("knowledge_base", "recovery_probe_interval_minutes"),
        "recover-events": ("telegram_ingress", "recovery_interval_minutes"),
        "backup-application": ("backup", "application"),
    }.get(name, ("scheduler", "maintenance_minutes"))
    interval = cfg[section][key]
    if name == "backup-application":
        interval = interval["interval_minutes"]
    if last and (now - last["finished"]).total_seconds() < interval * 60:
        return False
    if name in {"programs", "retention"}:
        at = (cfg["catalog"]["programs_refresh_local_time"] if name == "programs"
              else cfg["scheduler"]["retention_local_time"])
        if now.strftime("%H:%M") < at or (last and last["finished"].astimezone(now.tzinfo).date() == now.date()):
            return False
    db.execute("""
        INSERT INTO job_ticks VALUES(%s,%s) ON CONFLICT(name) DO UPDATE SET finished=excluded.finished
    """, (name, now))
    return True


def run(db,name,scheduled=False,*,operation=None):
    cfg=config(db)
    if scheduled and not claim_scheduled_run(db, name, cfg):
        return "not due"
    if name == 'backup-application':
        return backup_application(cfg['backup']['application'], operation)
    if name == "escalations":
        return alert_cases(db, cfg)
    if name == "invitation-reminders":
        from .team import remind_invitations
        return remind_invitations(db)
    if name=='recover-events':
        from .ingress import process_one
        results = []
        for bot in (None, "staff"):
            while (result := process_one(bot)).get("claimed"):
                results.append(result)
        return results
    if name=='knowledge-recovery':
        from .knowledge import recover
        return recover(db,cfg)
    if name=='catalog':
        return len(catalog.refresh(db,cfg))
    if name=='programs':
        from .programs import refresh
        return refresh(db,cfg)
    if name=='retention':
        from .delivery import expire_cases
        db.execute("DELETE FROM staff_drafts WHERE case_id IS NULL AND created_at < now() - %s * interval '1 hour'",
                   (cfg['conversation']['draft_ttl_hours'],))
        return expire_cases(db,cfg)
    if name=='health-check':
        from .availability import health_check
        return health_check(db,cfg)
    cases=db.execute(f"""
        SELECT c.* FROM cases c WHERE mode='ai' AND state ? 'phone' AND inactivity_due_at<=now()
            AND last_tourist <= (SELECT max(created_at) FROM messages WHERE case_id=c.id AND primary_answer)
            AND ({CASE_NOT_EXPIRED})
        FOR UPDATE SKIP LOCKED
    """, retention_parameters(cfg)).fetchall()
    for c in cases:routing.handoff(db,c,c['state'],'Обратный звонок / Callback',cfg)
    return len(cases)


def alert_cases(db, cfg):
    from .staff_access import administrator_chats

    admins = administrator_chats(db, cfg)
    pending = db.execute(f"""
        SELECT c.*, t.id AS transfer_id, t.requested,
               t.answered IS NULL AND t.alerted IS NULL AND t.alert_at<=now() AS overdue,
               t.delivery_alerted_at IS NULL AND NOT EXISTS (
                   SELECT FROM deliveries d WHERE d.transfer=t.id
               ) AND EXISTS (
                   SELECT FROM outbox o WHERE o.transfer=t.id AND o.first_failure <=
                       now()-%s*interval '1 minute'
               ) AS delivery_failure
        FROM cases c JOIN LATERAL (
            SELECT * FROM transfers WHERE case_id=c.id ORDER BY opened DESC,id DESC LIMIT 1
        ) t ON true
        WHERE c.mode!='closed' AND (t.answered IS NULL OR t.delivery_alerted_at IS NULL)
            AND ({CASE_NOT_EXPIRED})
        FOR UPDATE OF c SKIP LOCKED
    """, (cfg['telegram_delivery']['attention_minutes'], *retention_parameters(cfg))).fetchall()
    count = 0
    for case in pending:
        if not (case["overdue"] or case["delivery_failure"]):
            continue
        if case["overdue"]:
            db.execute("UPDATE cases SET escalated=true,escalated_at=COALESCE(escalated_at,now()) WHERE id=%s",
                       (case["id"],))
            db.execute("UPDATE transfers SET alerted=now() WHERE id=%s", (case["transfer_id"],))
            db.execute("UPDATE tasks SET urgent=true WHERE case_id=%s AND closed IS NULL AND kind='reply'",
                       (case["id"],))
        if case["delivery_failure"]:
            db.execute("UPDATE transfers SET delivery_alerted_at=now() WHERE id=%s", (case["transfer_id"],))
        lead = "Требует внимания · доставка" if case["delivery_failure"] else "Ожидает ответа"
        for chat in admins:
            routing.ensure_topic(db,case,chat)
            routing.staff_text(db,chat,case["id"],lead+" · "+routing.summary(case,case["state"],case["requested"]),
                               [[{'text':'Взять диалог','callback_data':f"/take {case['assignment_version']}"}]],
                               admin_summary=True, translatable_summary=True)
        count += 1
    return count


def backup_application(settings, operation, *, prune=True):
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
        if prune:
            subprocess.run([*command, "prune"], env=env, check=True, capture_output=True, text=True)
        return json.loads(created.stdout)
    except (OSError, subprocess.SubprocessError, ValueError):
        # The archive script owns structured diagnostics. Do not log subprocess bodies.
        raise RuntimeError("Application PostgreSQL backup did not complete") from None
