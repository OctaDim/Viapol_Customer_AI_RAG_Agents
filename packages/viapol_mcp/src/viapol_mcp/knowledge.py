"""Data and transport shared by the two authenticated knowledge tools."""

import os
from datetime import UTC, datetime
from time import monotonic
from typing import Literal
from urllib.parse import urlsplit

import httpx
from pydantic import Field

from .models import CheckedAt, DepartureDate, MCPModel, ReadTimeout
from .protocol import LOOPBACK


class Fragment(MCPModel):
    document_id: str
    title: str
    text: str
    route: str
    departure: str


class Fields(MCPModel):
    results: str
    document_id: str
    title: str
    text: str
    route: str
    departure: str


class Lookup(MCPModel):
    question: str = Field(min_length=1, max_length=1000)
    route: str | None = Field(default=None, max_length=400)
    departure: DepartureDate | None = None
    lang: Literal["ru", "en"] | None = None


class SourceLookup(MCPModel):
    url: str
    fields: Fields
    query: Lookup
    timeout_seconds: ReadTimeout


class SearchStarted(MCPModel):
    started_at: CheckedAt


class SearchResult(SearchStarted):
    elapsed_seconds: float = Field(ge=0, allow_inf_nan=False)
    available: bool
    fragments: list[Fragment]


def endpoint(raw):
    parts = urlsplit(raw)
    if (parts.scheme not in {"http", "https"} or not parts.hostname
            or parts.username or parts.password or parts.fragment or parts.query):
        raise ValueError("Invalid knowledge source address")
    port = parts.port or (443 if parts.scheme == "https" else 80)
    return parts.scheme, parts.hostname, port


async def search(command: SourceLookup, *, notify=None):
    origin = endpoint(command.url)
    token = os.environ.get("VIAPOL_KB_TOKEN")
    headers = {}
    if token:
        intended = os.environ.get("VIAPOL_KB_TOKEN_ORIGIN", "")
        if origin != endpoint(intended) or (origin[0] != "https" and origin[1] not in LOOPBACK):
            raise ValueError("Knowledge credentials require the configured origin")
        headers["Authorization"] = "Bearer " + token
    fields = command.fields
    started = datetime.now(UTC).isoformat()
    if notify:
        await notify(SearchStarted(started_at=started))
    timer = monotonic()
    try:
        async with httpx.AsyncClient(headers=headers, timeout=command.timeout_seconds,
                                     follow_redirects=False, trust_env=False) as client:
            reply = await client.post(command.url, json=command.query.model_dump(exclude_none=True))
            reply.raise_for_status()
            rows = reply.json()[fields.results]
        if not isinstance(rows, list):
            raise TypeError("Expected an array of fragments")
        fragments = []
        for row in rows:
            if isinstance(row, dict):
                values = {key: row.get(getattr(fields, key), "") for key in Fragment.model_fields}
                if all(isinstance(value, str) for value in values.values()):
                    fragments.append(Fragment.model_validate(values))
        return SearchResult(started_at=started, elapsed_seconds=monotonic() - timer,
                            available=True, fragments=fragments)
    except (httpx.HTTPError, TypeError, ValueError, KeyError):
        return SearchResult(started_at=started, elapsed_seconds=monotonic() - timer,
                            available=False, fragments=[])
