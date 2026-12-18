"""Keep published program observations in the application database."""

import re
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from zoneinfo import ZoneInfo

import httpx
from psycopg.types.json import Jsonb
from pydantic import NonNegativeInt
from viapol_mcp.models import MCPModel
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


class ProgramRefresh(MCPModel):
    fresh: NonNegativeInt
    cached: NonNegativeInt
    unavailable: NonNegativeInt


def upcoming_urls(db, cfg):
    day = datetime.now(ZoneInfo(cfg["work_calendar"]["timezone"])).date().isoformat()
    sources = db.execute("""
        SELECT DISTINCT row->>'url' AS url
        FROM snapshots CROSS JOIN LATERAL jsonb_array_elements(rows) row
        WHERE row->>'date' >= %s AND source=ANY(%s)
    """, (day, list(set(cfg["source"].values())))).fetchall()
    return sorted({url for row in sources if (url := program_url(row["url"]))})


def cached_urls(db, urls):
    return {row["url"] for row in db.execute("SELECT url FROM program_snapshots WHERE url=ANY(%s)", (urls,))}


def refresh(db, cfg):
    urls = upcoming_urls(db, cfg)
    timeout = cfg["timeouts"]["viapol_website_seconds"]
    workers = cfg["programs"]["parallel_requests"]
    failed = []
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for url, data in zip(urls, pool.map(lambda url: fetch(url, timeout), urls), strict=True):
            if data is None:
                failed.append(url)
            else:
                save(db, data)
    cached = len(cached_urls(db, failed))
    return ProgramRefresh(fresh=len(urls) - len(failed), cached=cached, unavailable=len(failed) - cached)


def observation(db, url, cfg, *, prefer_saved=False, allow_fetch=True):
    canonical = program_url(url)
    if not canonical:
        return None
    current = None
    if allow_fetch and not prefer_saved:
        current = fetch(canonical, cfg["timeouts"]["viapol_website_seconds"])
        if current:
            save(db, current)
    saved = db.execute("SELECT checked,data FROM program_snapshots WHERE url=%s", (canonical,)).fetchone()
    if saved:
        checked = saved["checked"].isoformat()
        fresh = current is not None and saved["checked"] == datetime.fromisoformat(current.checked_at)
        return {"source": canonical, "checked_at": checked, "data": saved["data"], "cached": not fresh}
    if prefer_saved and allow_fetch:
        return observation(db, canonical, cfg)
    return None


def read(db, url, cfg):
    if source_mcp.enabled():
        from . import catalog_workflow

        if not (canonical := program_url(url)):
            return None
        try:
            result = catalog_workflow.read({"cfg": cfg}, "read_program", {"url": canonical})
            return result.data.model_dump() | {"source": result.source, "checked_at": result.checked_at, "cached": result.cached}
        except (ValueError, ExceptionGroup):
            return None
    result = observation(db, url, cfg, prefer_saved=True)
    return result["data"] | {key: result[key] for key in ("source", "checked_at", "cached")} if result else None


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
