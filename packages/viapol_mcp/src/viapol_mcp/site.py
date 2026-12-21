"""Read and parse published Viapol schedules and programs."""

import asyncio
import html
import re
from datetime import UTC, date, datetime
from functools import lru_cache
from urllib.parse import urljoin, urlsplit

import httpx
from bs4 import BeautifulSoup

from .models import Program, ProgramResult, ScheduleResult
from .timing import measure

GROUP_FARE = re.compile(r"(?:за|на)\s+(?:всю\s+)?группу|\bper\s+group\b", re.IGNORECASE)
PERSON_FARE = re.compile(r"(?:за|на|с)\s+(?:1\s+)?человека|\bper\s+person\b", re.IGNORECASE)
BARE_PRICE = re.compile(r"(?:от\s+)?\d[\d\s]*(?:[.,]\d{1,2})?", re.IGNORECASE)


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
    parts = re.split(r'<tr\b(?=[^>]*\bclass=["\']?tourTr(?:belassmb|crushregular|crushnewyear|nowidthupheader)\b)', text, flags=re.IGNORECASE)
    for row in parts[1:]:
        header = re.match(r'[^>]*class=["\']?tourTrnowidthupheader',row,re.IGNORECASE)
        if header:
            match = re.search(r'\b(20\d{2})\s*г',clean(row[:450]))
            if match: year = int(match[1])
            departure = None
            continue
        row = re.split(r'<div\s+id=viapolGraphicPage_TABLEEND|<script',row,maxsplit=1,flags=re.IGNORECASE)[0]
        link = re.search(r'<a\b[^>]*id="VApublish_ahref_t(\d+)"[^>]*href="([^"]+)"[^>]*>(.*?)</a>', row, re.DOTALL | re.IGNORECASE)
        if not link: continue
        dep = re.search(r'id="VApublish_pldc_(\d{4}-\d{2}-\d{2})"[^>]*>(.*?)</div>', row, re.DOTALL)
        if dep:
            departure = date.fromisoformat(dep[1])
        elif year:
            label = re.search(r'class=tourTd(?:belassmb|crushregular)1\b[^>]*>.*?<nobr_>(.*?)</nobr_>',row,re.DOTALL)
            if re.search(r'class=["\']?tourTd(?:belassmb|crushregular)1\b', row, re.IGNORECASE):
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
        def cell(n, occurrence=0, *, cells=row, cell_prefix=prefix):
            matches = re.findall(fr'class=["\']?{cell_prefix}{n}\b[^>]*>(.*?)(?=<td\b|<tr\b|$)',
                                 cells, flags=re.IGNORECASE | re.DOTALL)
            return clean(matches[occurrence]) if len(matches) > occurrence else ""
        photo = re.search(r'<img[^>]*src="([^"]+)"', row)
        seats = clean(dep[2]) if dep else cell(7 if excursion or seasonal else 6).split("var VA_")[0].strip()
        seats = seats.split("</")[0][:50]
        address = official(url, link[2])
        if not address:
            continue
        start = re.fullmatch(r"(\d{1,2})[.:](\d{2})", cell(3)) if excursion else None
        start_time = f"{int(start[1]):02d}:{start[2]}" if start else ""
        title = clean(link[3])
        duration = re.search(r"(?<!\d)(\d+)\s*(?:дн(?:я|ей)?|день)\b", title, re.IGNORECASE)
        price = cell(6) if excursion else cell(5, 1 if seasonal else 0)
        if excursion and BARE_PRICE.fullmatch(price):
            price += " BYN"
        if GROUP_FARE.search(price):
            basis = "group"
        elif excursion or seasonal or PERSON_FARE.search(price):
            basis = "person"
        else:
            basis = "unknown"
        route = cell(5 if excursion or seasonal else 4)
        rows.append({
            "key": link[1], "program_id": program_url(address), "title": title, "url": address, "start_time": start_time,
            "duration_days": int(duration[1]) if duration else None,
            "date": departure.isoformat(), "seats": seats,
            "price": price, "price_basis": basis, "route": route,
            "photo": official(url, photo[1]) if photo else "",
        })
    if not rows:
        raise ValueError("schedule format")
    return rows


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


_DURATION = re.compile(
    r"(?:продолжительность|длительность|duration)(?:\s+(?:экскурсии|тура|поездки))?\s*[:—–-]?\s*"
    r"(?:\d+\s*км\s*,\s*)?(\d{1,3})\s*(?:час(?:а|ов)?|ч|hours?|h)\b\.?(?:\s*([0-5]?\d)\s*(?:мин\w*|min\w*))?",
    re.IGNORECASE,
)
_TIME = r"([01]?\d|2[0-3])[:.]([0-5]\d)\b"


def _published_time(label, text):
    times = {f"{int(m[1]):02d}:{m[2]}" for m in re.finditer(
        rf"\b(?:{label})\b[^.!?;\n\d]{{0,60}}{_TIME}", text, re.IGNORECASE)}
    return times.pop() if len(times) == 1 else None


def trip_facts(text):
    durations = {int(m[1]) * 60 + int(m[2] or 0) for m in _DURATION.finditer(text)}
    days = {int(m[1]) for m in re.finditer(r"\b(\d+)\s*(?:дн(?:я|ей)?|день|days?)\b", text, re.IGNORECASE)}
    cities = {m[1] for m in re.finditer(
        r"\b(?:выезд из|отправление из|departure from|departs from)\s+([а-яёa-z-]+)", text, re.IGNORECASE)}
    cities.update(m[3] for m in re.finditer(
        rf"место начала экскурсии:\s*{_TIME},\s*([а-яёa-z-]+)", text, re.IGNORECASE))
    ends = set(re.findall(r"место окончания:\s*([а-яёa-z-]+)", text, re.IGNORECASE))
    return {
        "end_city": ends.pop() if len(ends) == 1 else None,
        "duration_minutes": durations.pop() if len(durations) == 1 else None,
        "duration_days": days.pop() if len(days) == 1 else None,
        "departure_city": cities.pop() if len(cities) == 1 else None,
        "start_time": _published_time("место начала экскурсии|отправление|выезд|departure|departs", text),
        "end_time": _published_time("возвращение|возврат|return|returns", text),
    }


def parse_program(content):
    dom = BeautifulSoup(content, "html.parser")
    description = [normalize(node) for node in dom.select(".ptourtextbr") if normalize(node)]
    includes = [normalize(node) for node in dom.select(".ptextcostinclude") if normalize(node)]
    title = dom.select_one(".psubtitle")
    if not (description or includes) or title is None:
        raise ValueError("Program format not recognized")
    name = normalize(title)
    text = "\n".join([name, *description])
    return Program(title=name, included=includes, description=description,
                   **trip_facts(text)).model_dump(exclude_none=True)


async def _download(url: str, timeout: float) -> httpx.Response:
    async with asyncio.timeout(timeout), httpx.AsyncClient(timeout=timeout) as client:
        return await client.get(url)


def fetch(url: str, timeout: float) -> httpx.Response:
    # The MCP server invokes this synchronous parser in a worker thread.
    try:
        return asyncio.run(_download(url, timeout))
    except TimeoutError:
        raise httpx.ReadTimeout("Official page deadline exceeded") from None


@lru_cache(maxsize=3)
def _parse_schedule(url: str, content: bytes):
    # Only the parser output is reusable. Never cache the observation or its timestamp.
    with measure("schedule_parse"):
        encoding = "cp1251" if b"windows-1251" in content[:3000].lower() else "utf-8"
        document = content.decode(encoding)
        rows = parse_page(document, url)
        links = list(re.finditer(r'\bid="VApublish_ahref_t\d+"', document, re.IGNORECASE))
        complete = len(links) == len(rows) and bool(re.search(r"</html\s*>", document[links[-1].end():], re.IGNORECASE))
        return rows, complete


def read_schedule(url: str, timeout: float) -> ScheduleResult:
    with measure("schedule_download"):
        response = fetch(url, timeout=timeout)
        response.raise_for_status()
    checked = datetime.now(UTC).isoformat()
    rows, complete = _parse_schedule(url, response.content)
    with measure("schedule_validation"):
        return ScheduleResult.model_validate({
            "source": url, "checked_at": checked, "complete": complete, "rows": rows,
        })


def read_program(url: str, timeout: float) -> ProgramResult:
    with measure("program_download"):
        response = fetch(url, timeout=timeout)
        response.raise_for_status()
        if str(response.url) != url:
            raise ValueError("Unexpected program address")
    checked = datetime.now(UTC).isoformat()
    with measure("program_parse"):
        return ProgramResult.model_validate({
            "source": url, "checked_at": checked, "data": parse_program(response.content),
        })
