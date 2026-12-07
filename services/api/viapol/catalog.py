"""Read published departure rows. No script from the source page is executed."""
import html
from contextlib import contextmanager
from contextvars import ContextVar
import re
from datetime import date, datetime, timezone
from urllib.parse import urljoin, urlsplit

import httpx
from psycopg.types.json import Jsonb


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


def clean(value):
    return " ".join(html.unescape(re.sub(r"<[^>]*>", " ", value)).split())


def official(base, href):
    url = urlsplit(urljoin(base, html.unescape(href)))
    if url.hostname not in {"viapol.by", "www.viapol.by"}:
        return ""
    return url._replace(scheme="https").geturl()


def parse_page(text, url):
    rows = []
    months = ("январ", "феврал", "март", "апрел", "ма", "июн", "июл", "август", "сентябр", "октябр", "ноябр", "декабр")
    year = None
    departure = None
    parts = re.split(r'<tr\b(?=[^>]*\bclass=["\']?tourTr(?:belassmb|crushregular|crushnewyear|nowidthupheader)\b)', text, flags=re.I)
    for row in parts[1:]:
        header = re.match(r'[^>]*class=["\']?tourTrnowidthupheader',row,re.I)
        if header:
            match = re.search(r'\b(20\d{2})\s*г',clean(row[:450]))
            if match: year = int(match[1])
            departure = None
            continue
        row = re.split(r'<div\s+id=viapolGraphicPage_TABLEEND|<script',row,maxsplit=1,flags=re.I)[0]
        link = re.search(r'<a\b[^>]*id="VApublish_ahref_t(\d+)"[^>]*href="([^"]+)"[^>]*>(.*?)</a>', row, re.S | re.I)
        if not link: continue
        dep = re.search(r'id="VApublish_pldc_(\d{4}-\d{2}-\d{2})"[^>]*>(.*?)</div>', row, re.S)
        if dep:
            departure = date.fromisoformat(dep[1])
        elif year:
            label = re.search(r'class=tourTd(?:belassmb|crushregular)1\b[^>]*>.*?<nobr_>(.*?)</nobr_>',row,re.S)
            if re.search(r'class=["\']?tourTd(?:belassmb|crushregular)1\b', row, re.I):
                departure = None
            if label:
                value = clean(label[1]).lower()
                numbers = re.match(r'(\d{1,2})',value)
                match = re.search(r'\b('+'|'.join(months)+')',value)
                month = months.index(match[1])+1 if match else None
                if numbers and month: departure = date(year,month,int(numbers[1]))
        if departure is None: continue
        excursion = 'tourTdbelassmb' in row
        seasonal = 'tourTdcrushnewyear' in row
        prefix = ("tourTdbelassmb" if excursion else
                  "tourTdcrushnewyear" if seasonal else "tourTdcrushregular")
        def cell(n, occurrence=0):
            matches = re.findall(fr'class=["\']?{prefix}{n}\b[^>]*>(.*?)(?=<td\b|<tr\b|$)',
                                 row, flags=re.I | re.S)
            return clean(matches[occurrence]) if len(matches) > occurrence else ""
        photo = re.search(r'<img[^>]*src="([^"]+)"', row)
        seats = clean(dep[2]) if dep else cell(7 if excursion or seasonal else 6).split("var VA_")[0].strip()
        seats = seats.split("</")[0][:50]
        program_url = official(url, link[2])
        if not program_url:
            continue
        start = re.fullmatch(r"(\d{1,2})[.:](\d{2})", cell(3)) if excursion else None
        start_time = f"{int(start[1]):02d}:{start[2]}" if start else ""
        title = clean(link[3])
        duration = re.search(r"(?<!\d)(\d+)\s*(?:дн(?:я|ей)?|день)\b", title, re.I)
        price = cell(6) + " BYN" if excursion else cell(5, 1 if seasonal else 0)
        route = cell(5 if excursion or seasonal else 4)
        rows.append(dict(key=link[1], title=title, url=program_url, start_time=start_time,
                         duration_days=int(duration[1]) if duration else None,
                         date=departure.isoformat(), seats=seats,
                         price=price, price_basis="person" if excursion or seasonal else "unknown", route=route,
                         photo=official(url, photo[1]) if photo else ""))
    if not rows:
        raise ValueError("schedule format")
    return rows


class Departures(list):
    def __init__(self, rows, complete_sources):
        super().__init__(rows)
        self.complete_sources = complete_sources


def departure_identity(row):
    return row["key"], row["url"], row["date"], row.get("start_time", "")


def snapshot_rows(saved, source, *, cached=False):
    return [row | {"checked": row.get("checked") or saved["checked"].isoformat(),
                   "cached": cached or row.get("cached", False), "source": source}
            for row in saved["rows"]]


def store_observation(db, source, rows, observation, complete):
    checked = datetime.now(timezone.utc)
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


def refresh(db, cfg):
    all_rows = {}
    complete_sources = set()
    for url in dict.fromkeys(cfg["source"].values()):
        phase("searching")
        try:
            observation = db.execute("SELECT nextval('catalog_observations') AS id").fetchone()["id"]
            response = httpx.get(url, timeout=cfg["timeouts"]["viapol_website_seconds"])
            response.raise_for_status()
            encoding = 'cp1251' if b'windows-1251' in response.content[:3000].lower() else 'utf-8'
            html = response.content.decode(encoding)
            rows = parse_page(html, url)
            entries = list(re.finditer(r'\bid="VApublish_ahref_t\d+"', html, re.I))
            complete = (len(entries) == len(rows) and
                        re.search(r'</html\s*>', html[entries[-1].end():], re.I) is not None)
            departures, confirmed = store_observation(db, url, rows, observation, complete)
            if confirmed:
                complete_sources.add(url)
            elif any(row["cached"] for row in departures):
                phase("saved_schedule")
        except (httpx.HTTPError, ValueError):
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
