"""Keep published program observations in the application database."""

import re
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

import httpx
from psycopg.types.json import Jsonb
from viapol_mcp.site import parse_program as parse_program  # noqa: PLC0414 - existing parser interface
from viapol_mcp.site import program_url, read_program

from . import source_mcp


def fetch(url, timeout):
    reader = source_mcp.program if source_mcp.enabled() else read_program
    try:
        return reader(url, timeout)
    except (httpx.HTTPError, ValueError):
        return None


def save(db, result):
    db.execute("""
        INSERT INTO program_snapshots VALUES (%s,%s,%s)
        ON CONFLICT(url) DO UPDATE SET checked=excluded.checked,data=excluded.data
        WHERE program_snapshots.checked < excluded.checked
    """, (result.source, result.checked_at, Jsonb(result.data.model_dump())))


def refresh(db, cfg):
    sources = db.execute("""
        SELECT DISTINCT row->>'url' AS url
        FROM snapshots CROSS JOIN LATERAL jsonb_array_elements(rows) row
        WHERE row->>'date' >= to_char(current_date, 'YYYY-MM-DD')
    """).fetchall()
    urls = list(dict.fromkeys(filter(None, (program_url(source["url"]) for source in sources))))
    timeout = cfg["timeouts"]["viapol_website_seconds"]
    workers = cfg["programs"]["parallel_requests"]
    saved = 0
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for data in pool.map(lambda url: fetch(url, timeout), urls):
            if not data:
                continue
            save(db, data)
            saved += 1
    return {"checked": len(urls), "saved": saved, "unavailable": len(urls)-saved}


def observation(db, url, cfg, *, prefer_saved=False):
    canonical = program_url(url)
    if not canonical:
        return None
    current = None
    if not prefer_saved:
        current = fetch(canonical, cfg["timeouts"]["viapol_website_seconds"])
        if current:
            save(db, current)
    saved = db.execute("SELECT checked,data FROM program_snapshots WHERE url=%s", (canonical,)).fetchone()
    if saved:
        checked = saved["checked"].isoformat()
        fresh = current is not None and saved["checked"] == datetime.fromisoformat(current.checked_at)
        return {"source": canonical, "checked_at": checked, "data": saved["data"], "cached": not fresh}
    if prefer_saved:
        return observation(db, canonical, cfg)
    return None


def read(db, url, cfg):
    if source_mcp.enabled():
        from . import catalog_workflow, domain_mcp

        if not (canonical := program_url(url)):
            return None
        try:
            return catalog_workflow.read({"cfg": cfg}, "read_program", {"url": canonical}).data.model_dump()
        except domain_mcp.ToolResultUnavailable:
            return None
    result = observation(db, url, cfg, prefer_saved=True)
    return result["data"] if result else None


def meal_included(data):
    for section in data.get("included", []):
        # The first segment is a section heading, not a service.
        for value in re.split(r"[•\n]", section):
            if not re.search(r"\b(?:обед|lunch)\b", value, re.IGNORECASE):
                continue
            if not re.search(r"(?:доплат|не\s+включ|отдельно|additional|extra|not\s+included)",
                             value, re.IGNORECASE):
                return True
    return False
