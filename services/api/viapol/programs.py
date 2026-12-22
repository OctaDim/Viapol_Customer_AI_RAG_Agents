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


def current_versions(db, turn):
    versions = turn.get("program_versions")
    if not versions:
        return True
    from .case_context import fingerprint

    # The program reader stores the observation before returning it. Lock
    # any later refresh out until the publication transaction is committed.
    rows = db.execute("""
        SELECT url, checked, data FROM program_snapshots WHERE url=ANY(%s) ORDER BY url FOR SHARE
    """, (list(versions),)).fetchall()
    content = turn.get("program_content")
    for row in rows:
        url = row["url"]
        checked = datetime.fromisoformat(versions[url])
        # Older staged commands only have a timestamp. Concurrent readers may
        # advance it safely only when the entire observed program still matches.
        if content is None:
            if row["checked"] != checked:
                return False
        elif row["checked"] < checked or content.get(url) != fingerprint(row["data"]):
            return False
    return len(rows) == len(versions)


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


_LETTERS = str.maketrans(dict(zip("абвгдеёжзийклмнопрстуфхцчшщъыьэюя",
    ["a", "b", "v", "g", "d", "e", "e", "zh", "z", "i", "y", "k", "l", "m", "n", "o", "p", "r", "s", "t", "u", "f", "kh", "ts", "ch", "sh", "shch", "_", "y", "_", "e", "yu", "ya"], strict=True)))
_FORMS = {"minska": "minsk", "minske": "minsk", "minsku": "minsk",
          "dudutkakh": "dudutki", "dudutok": "dudutki", "dudutkam": "dudutki",
          "nesvizha": "nesvizh", "nesvizhe": "nesvizh", "mira": "mir", "mire": "mir",
          "bresta": "brest", "breste": "brest", "hrodna": "grodno"}


def normalized_name(value):
    words = re.findall(r"\w+", value.casefold().translate(_LETTERS).replace("_", ""))
    return " ".join(_FORMS.get(word, word) for word in words)


def matches_route(row, destination):
    if not destination:
        return True
    key = normalized_name(destination)
    return bool(key) and any(f" {key} " in f" {normalized_name(row.get(field) or '')} "
                             for field in ("title", "route"))


def start_time(row):
    return row.get("start_time") or row.get("program_start_time") or ""


def needs_details(row, profile):
    return bool((profile.get("duration_days") and not row.get("duration_days"))
                or (profile.get("departure_city") and not row.get("departure_city"))
                or (profile.get("earliest_departure") and not start_time(row)))


def with_program(row, details):
    canonical = program_url(row.get("url"))
    if not canonical or not details or details.get("source", canonical) != canonical:
        return row
    merged = row | {"program_id": canonical}
    if details.get("start_time") and row.get("start_time") and details["start_time"] != row["start_time"]:
        return merged
    for key in ("duration_days", "duration_minutes", "departure_city", "end_city", "end_time"):
        if not merged.get(key) and details.get(key):
            merged[key] = details[key]
    if details.get("checked_at"):
        merged["program_checked"] = details["checked_at"]
        merged["program_cached"] = details.get("cached", False)
    if not row.get("start_time") and details.get("start_time"):
        merged["program_start_time"] = details["start_time"]
    start, end = start_time(merged), merged.get("end_time")
    if start and end and not merged.get("duration_days"):
        minutes = merged.get("duration_minutes")
        if minutes and minutes < 1440 and end != start:
            merged["duration_days"] = 1 if end > start else 2
    elif (start and merged.get("end_city") and not merged.get("duration_days")
          and merged.get("duration_minutes")):
        # A published start and complete trip including a named endpoint
        # establish the calendar boundary without publishing a guessed end time.
        hour, minute = map(int, start.split(":"))
        merged["duration_days"] = 1 + (60 * hour + minute + merged["duration_minutes"]) // 1440
    return merged


def availability(value, lang):
    if lang == "en" and value and value.casefold().strip() == "много":
        return "many (exact number not published)"
    return value


def duration_label(card, lang):
    minutes = card.get("duration_minutes")
    days = card.get("duration_days")
    if minutes:
        hours, remainder = divmod(minutes, 60)
        label = f"{hours} h {remainder} min" if lang == "en" else f"{hours} ч {remainder} мин"
        if not days:
            label += " (return day unknown)" if lang == "en" else " (дата возвращения неизвестна)"
        return label
    if days:
        return f"{days} дн." if lang == "ru" else f"{days} day" + ("s" if days != 1 else "")
    return ""
