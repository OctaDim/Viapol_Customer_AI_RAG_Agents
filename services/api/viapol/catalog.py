"""Read published departure rows. No script from the source page is executed."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime
from itertools import batched

import httpx
from psycopg.types.json import Jsonb
from viapol_mcp.site import parse_page as parse_page  # noqa: PLC0414 - existing parser interface
from viapol_mcp.site import read_schedule
from viapol_mcp.timing import measure

from . import source_mcp

_progress = ContextVar("catalog_progress", default=None)


@contextmanager
def report_progress(callback):
    token = _progress.set(callback)
    try:
        yield
    finally:
        _progress.reset(token)


def phase(name):
    callback = _progress.get()
    if callback:
        callback(name)


class Departures(list):
    def __init__(self, rows, complete_sources):
        super().__init__(rows)
        self.complete_sources = complete_sources


def departure_identity(row):
    return row["key"], row["url"], row["date"], row.get("start_time", "")


def matching_departures(rows, reference):
    # The numeric suffix of an HTML link is its position on that page.
    return [row for row in rows if row["url"] == reference["url"] and row["date"] == reference["date"]
            and (not reference.get("start_time") or row.get("start_time") == reference["start_time"])]


def snapshot_rows(saved, source, *, cached=False):
    return [row | {"checked": row.get("checked") or saved["checked"].isoformat(),
                   "cached": cached or row.get("cached", False), "source": source}
            for row in saved["rows"]]


def store_observation(db, source, rows, observation, complete, checked):
    current = [row | {"checked": checked.isoformat(), "cached": False, "source": source} for row in rows]
    with db.transaction():
        db.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", ("catalog:" + source,))
        saved = db.execute("SELECT * FROM snapshots WHERE source=%s", (source,)).fetchone()
        if saved and saved["observation"] >= observation:
            return snapshot_rows(saved, source), False
        if saved and not complete:
            observed = {departure_identity(row) for row in current}
            current.extend(row for row in snapshot_rows(saved, source, cached=True)
                           if departure_identity(row) not in observed)
        db.execute("""
            INSERT INTO snapshots(source,checked,rows,observation) VALUES(%s,%s,%s,%s)
            ON CONFLICT(source) DO UPDATE SET checked=excluded.checked,rows=excluded.rows,
                observation=excluded.observation
            WHERE snapshots.observation < excluded.observation
        """, (source, checked, Jsonb(current), observation))
    return current, complete


def _read_schedule(url, timeout):
    try:
        if source_mcp.enabled():
            with measure("schedule_mcp"):
                return source_mcp.schedule(url, timeout)
        return read_schedule(url, timeout)
    except (httpx.HTTPError, ValueError):
        return None


def refresh(db, cfg):
    all_rows = {}
    complete_sources = set()
    urls = list(dict.fromkeys(cfg["source"].values()))
    if not urls:
        return Departures([], complete_sources)
    phase("searching")
    workers = min(len(urls), cfg.get("itinerary", {}).get("dialogue_parallel_reads", 4))
    timeout = cfg["timeouts"]["viapol_website_seconds"]
    results = {}
    with measure("catalog_reads") as timing, ThreadPoolExecutor(max_workers=workers) as pool:
        for batch in batched(urls, workers):
            # Never allocate observation numbers for a later batch behind blocked reads.
            pending = {}
            for url in batch:
                observation = db.execute("SELECT nextval('catalog_observations') AS id").fetchone()["id"]
                pending[url] = observation, pool.submit(_read_schedule, url, timeout)
            for url, (observation, future) in pending.items():
                results[url] = observation, future.result()
        successes = sum(data is not None for _, data in results.values())
        if successes < len(urls):
            timing.result = "partial" if successes else "failed"
    for url, (observation, result) in results.items():
        if result is not None:
            with measure("catalog_snapshot"):
                rows = [row.model_dump() for row in result.rows]
                departures, confirmed = store_observation(
                    db, url, rows, observation, result.complete, datetime.fromisoformat(result.checked_at),
                )
            if confirmed:
                complete_sources.add(url)
            elif any(row["cached"] for row in departures):
                phase("saved_schedule")
        else:
            phase("saved_schedule")
            saved = db.execute("SELECT * FROM snapshots WHERE source=%s", (url,)).fetchone()
            if not saved:
                continue
            departures = snapshot_rows(saved, url, cached=True)
        for departure in departures:
            identity = departure_identity(departure)
            prior = all_rows.get(identity)
            # A live source wins over an unreachable overlapping calendar.
            if prior is None or (not departure["cached"] and prior["cached"]) or (
                    departure["cached"] == prior["cached"]
                    and datetime.fromisoformat(departure["checked"]) > datetime.fromisoformat(prior["checked"])):
                all_rows[identity] = departure
    return Departures(all_rows.values(), complete_sources)
