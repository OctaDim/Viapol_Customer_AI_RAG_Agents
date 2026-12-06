"""Read itinerary facts from the official program pages."""
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from urllib.parse import urlsplit

import httpx
from bs4 import BeautifulSoup
from psycopg.types.json import Jsonb


def program_url(raw):
    try:
        url = urlsplit(raw)
        if (url.scheme == "https" and url.hostname in {"viapol.by", "www.viapol.by"}
                and url.port in (None, 443) and not (url.username or url.password)):
            return url._replace(query="",fragment="").geturl()
    except (TypeError, ValueError):
        pass
    return None


def normalize(element):
    return " ".join(element.get_text(" ", strip=True).replace("\xad", "").split())


def parse_program(content):
    dom = BeautifulSoup(content, "html.parser")
    description = [normalize(node) for node in dom.select(".ptourtextbr") if normalize(node)]
    includes = [normalize(node) for node in dom.select(".ptextcostinclude") if normalize(node)]
    title = dom.select_one(".psubtitle")
    if not (description or includes) or title is None:
        raise ValueError("Program format not recognized")
    return {"title": normalize(title), "included": includes, "description": description}


def fetch(url, timeout):
    try:
        response = httpx.get(url, timeout=timeout)
        response.raise_for_status()
        if program_url(str(response.url)) != url:
            return None
        return parse_program(response.content)
    except (httpx.HTTPError, ValueError):
        return None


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
        for url, data in zip(urls, pool.map(lambda url: fetch(url, timeout), urls)):
            if not data:
                continue
            db.execute("""
                INSERT INTO program_snapshots VALUES (%s,%s,%s)
                ON CONFLICT(url) DO UPDATE SET checked=excluded.checked,data=excluded.data
            """, (url, datetime.now(timezone.utc), Jsonb(data)))
            saved += 1
    return {"checked": len(urls), "saved": saved, "unavailable": len(urls)-saved}


def read(db, url, cfg):
    canonical = program_url(url)
    if not canonical:
        return None
    old = db.execute("SELECT data FROM program_snapshots WHERE url=%s", (canonical,)).fetchone()
    if old:
        return old["data"]
    result = fetch(canonical, cfg["timeouts"]["viapol_website_seconds"])
    if result:
        db.execute("""
            INSERT INTO program_snapshots VALUES (%s,now(),%s) ON CONFLICT DO NOTHING
        """, (canonical, Jsonb(result)))
    return result


def meal_included(data):
    for section in data.get("included", []):
        # The first segment is a section heading, not a service.
        for value in re.split(r"[•\n]", section):
            if not re.search(r"\b(?:обед|lunch)\b", value, re.I):
                continue
            if not re.search(r"(?:доплат|не\s+включ|отдельно|additional|extra|not\s+included)",
                             value, re.I):
                return True
    return False
