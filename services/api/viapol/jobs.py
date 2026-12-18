import asyncio
import json
import os
import subprocess
from datetime import UTC, datetime, time, timedelta
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, NonNegativeInt

from . import catalog, routing, source_mcp
from .delivery import CASE_NOT_EXPIRED, retention_parameters
from .store import config
from .staff_access import administrator_chats


def claim_scheduled_run(db, name, cfg):
    db.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", ("schedule:" + name,))
    zone = ZoneInfo(cfg["work_calendar"]["timezone"])
    now = datetime.now(zone)
    last = db.execute("SELECT finished FROM job_ticks WHERE name=%s", (name,)).fetchone()
    previous = last["finished"] if last else None
    if name in {"programs", "retention"}:
        at = (cfg["catalog"]["programs_refresh_local_time"] if name == "programs"
              else cfg["scheduler"]["retention_local_time"])
        slot = datetime.combine(now.date(), time.fromisoformat(at), zone)
        if now < slot:
            if previous is None:
                return False
            slot -= timedelta(days=1)
        if previous is not None and previous >= slot:
            return False
        if name == "programs":
            catalog_tick = db.execute("SELECT finished FROM job_ticks WHERE name='catalog'").fetchone()
            if not catalog_tick or now.astimezone(UTC) - catalog_tick["finished"] >= timedelta(
                minutes=schedule_interval(cfg, "catalog"),
            ):
                # Both jobs may resume together. Use the catalog refreshed by the
                # catalog job, including its saved snapshot when the site failed.
                return False
    else:
        interval = schedule_interval(cfg, name)
        if previous is not None and now.astimezone(UTC) - previous < timedelta(minutes=interval):
            return False
    db.execute("""
        INSERT INTO job_ticks VALUES(%s,%s) ON CONFLICT(name) DO UPDATE SET finished=excluded.finished
    """, (name, now))
    return True


def schedule_interval(cfg, name):
    section, key = {
        "catalog": ("catalog", "departures_refresh_minutes"),
        "knowledge-recovery": ("knowledge_base", "recovery_probe_interval_minutes"),
        "recover-events": ("telegram_ingress", "recovery_interval_minutes"),
        "backup-application": ("backup", "application"),
    }.get(name, ("scheduler", "maintenance_minutes"))
    value = cfg[section][key]
    return value["interval_minutes"] if name == "backup-application" else value


class CatalogRefresh(BaseModel):
    fresh_sources: NonNegativeInt
    expected_sources: NonNegativeInt
    departures: NonNegativeInt
    saved_departures: NonNegativeInt
    status: Literal["verified", "limited", "unavailable"]


def refresh_catalog(db, cfg):
    sources = set(cfg["source"].values())
    if source_mcp.enabled():
        from . import domain_mcp

        timeout = cfg["timeouts"]["viapol_website_seconds"] * (len(sources) + 1)
        try:
            observation = asyncio.run(domain_mcp.call_tool("read_catalog", {}, {"read_catalog"}, timeout))
            rows = [row.model_dump() for row in observation.rows]
            fresh = len(sources.intersection(observation.complete_sources))
        except (ValueError, ExceptionGroup):
            rows = [row for snapshot in db.execute(
                "SELECT source,checked,rows FROM snapshots WHERE source=ANY(%s)", (list(sources),)
            ) for row in catalog.snapshot_rows(snapshot, snapshot["source"], cached=True)]
            fresh = 0
    else:
        rows = catalog.refresh(db, cfg)
        fresh = len(rows.complete_sources)
    status = "verified" if fresh == len(sources) else "limited" if rows or fresh else "unavailable"
    return CatalogRefresh(fresh_sources=fresh, expected_sources=len(sources), departures=len(rows),
                          saved_departures=sum(row["cached"] for row in rows), status=status).model_dump()


def refresh_programs(db, cfg):
    from . import programs

    if source_mcp.enabled():
        from . import domain_mcp

        urls = programs.upcoming_urls(db, cfg)
        batches = (len(urls) - 1) // cfg["programs"]["parallel_requests"] + 1
        timeout = cfg["timeouts"]["viapol_website_seconds"] * (max(batches, 1) + 1)
        try:
            result = asyncio.run(domain_mcp.call_tool("refresh_programs", {}, {"refresh_programs"}, timeout))
        except (ValueError, ExceptionGroup):
            saved = len(programs.cached_urls(db, urls))
            result = programs.ProgramRefresh(fresh=0, cached=saved, unavailable=len(urls) - saved)
    else:
        result = programs.refresh(db, cfg)
    return result.model_dump()


def run(db,name,scheduled=False,*,operation=None):
    cfg=config(db)
    if scheduled and not claim_scheduled_run(db, name, cfg):
        return "not due"
    if name == 'backup-application':
        return backup_application(cfg['backup']['application'], operation)
    if name == "escalations":
        return alert_cases(db, cfg)
    if name=='recover-events':
        from .ingress import recover

        return recover(db)
    if name=='knowledge-recovery':
        from .knowledge import recover
        return recover(db,cfg)
    if name=='catalog':
        return refresh_catalog(db, cfg)
    if name=='programs':
        return refresh_programs(db, cfg)
    if name=='retention':
        from .delivery import expire_cases
        db.execute("DELETE FROM staff_drafts WHERE case_id IS NULL AND created_at < now() - %s * interval '1 hour'",
                   (cfg['handoff']['staff_draft_ttl_hours'],))
        return expire_cases(db,cfg)
    if name=='health-check':
        from .availability import health_check
        return health_check(db,cfg)
    cases=db.execute(f"""
        SELECT c.* FROM cases c WHERE mode='ai' AND NULLIF(state->>'phone','') IS NOT NULL AND inactivity_due_at<=now()
            AND last_tourist <= (SELECT max(created_at) FROM messages WHERE case_id=c.id AND primary_answer)
            AND ({CASE_NOT_EXPIRED})
        FOR UPDATE SKIP LOCKED
    """, retention_parameters(cfg)).fetchall()
    for case in cases:
        routing.handoff(db, case, case["state"], "Callback" if case["lang"] == "en" else "Обратный звонок")
    return len(cases)


def alert_cases(db, cfg):
    pending = db.execute(f"""
        SELECT c.*, t.id AS transfer_id, t.requested, t.due_at
        FROM cases c JOIN LATERAL (
            SELECT * FROM transfers WHERE case_id=c.id ORDER BY opened DESC,id DESC LIMIT 1
        ) t ON true
        WHERE c.mode!='closed' AND t.delivery_alerted_at IS NULL AND ({CASE_NOT_EXPIRED})
            AND NOT EXISTS (SELECT FROM deliveries d WHERE d.transfer=t.id)
            AND EXISTS (SELECT FROM outbox o WHERE o.transfer=t.id
                AND o.first_failure<=now()-%s*interval '1 minute')
        FOR UPDATE OF c SKIP LOCKED
    """, (*retention_parameters(cfg), cfg["telegram_delivery"]["attention_minutes"])).fetchall()
    for case in pending:
        db.execute("UPDATE transfers SET delivery_alerted_at=now() WHERE id=%s", (case["transfer_id"],))
        for chat in administrator_chats(db, cfg):
            routing.ensure_topic(db, case, chat)
            body = routing.transfer_summary(db, case, case["requested"], case["due_at"], cfg)
            routing.staff_text(db, chat, case["id"], "Требует внимания · доставка\n" + body, admin_summary=True,
                               translatable_summary=True)
    return len(pending)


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
