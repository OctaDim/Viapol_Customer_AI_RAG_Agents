"""Read and reauthorize editor facts by exact saved value and scope."""

import asyncio
import re
from typing import Literal

from psycopg.types.json import Jsonb
from viapol_mcp.models import MCPModel

from . import programs, source_mcp, store


class Fact(MCPModel):
    key: str
    text_ru: str
    text_en: str
    source: str
    scope: str


class Facts(MCPModel):
    facts: list[Fact]


def approved(cfg):
    return Facts(facts=[Fact(key=key, **{field: record[field] for field in Fact.model_fields if field != "key"})
                        for key, record in cfg["company_facts"].items() if record["approved_for_tourists"]])


def read(turn):
    if not source_mcp.enabled():
        return approved(turn["cfg"]).model_dump()["facts"] if "company_facts" in turn["cfg"] else []
    from . import domain_mcp

    try:
        return asyncio.run(domain_mcp.call_tool(
            "read_facts", {}, {"read_facts"}, turn["cfg"]["transport"]["request_timeout_seconds"],
        )).model_dump()["facts"]
    except (ValueError, ExceptionGroup):
        return []


def current_lines(db, candidates, lang: Literal["ru", "en"], scope, card=None):
    cfg = db.execute("SELECT value FROM settings WHERE id FOR SHARE").fetchone()["value"]
    current = {fact.key: fact for fact in approved(cfg).facts}
    applicable = {"company"} if scope == "company" else {
        str(card.get("route", "")).casefold(), "route:" + str(card.get("route", "")).casefold(),
        "program:" + str(programs.program_url(card.get("url")) or ""),
    } - {""}
    for candidate in sorted(candidates, key=lambda item: (item["key"] != "operator_history", item["key"])):
        fact = Fact.model_validate(candidate)
        if current.get(fact.key) != fact or fact.scope.casefold() not in applicable:
            continue
        text = fact.text_en if lang == "en" else fact.text_ru
        # Published tour conditions can only be stated from the official program.
        if re.search(r"обед|питан|билет|наличие мест|цена|стоимость|lunch|meal|ticket|price|seats", text, re.IGNORECASE):
            continue
        source = programs.program_url(fact.source)
        yield text + (" " + source if source else ""), fact


def remember(db, message_id, facts):
    records = {fact.key: fact.model_dump() for fact in facts}
    db.execute("UPDATE messages SET editor_facts=%s WHERE id=%s", (Jsonb(list(records.values())), message_id))


def show(db, case, chat, reference):
    from .routing import staff_text

    row = None
    if reference.isascii() and reference.isdecimal() and len(reference) < 19:
        row = db.execute("SELECT editor_facts FROM messages WHERE case_id=%s AND id=%s",
                         (case["id"], int(reference))).fetchone()
    if not row or not row["editor_facts"]:
        staff_text(db, chat, case["id"], "Сохранённые факты редактора недоступны.")
        return
    lines = []
    for item in row["editor_facts"]:
        fact = Fact.model_validate(item)
        text = fact.text_en if case["lang"] == "en" else fact.text_ru
        version = store.digest(fact.model_dump_json())[:16]
        lines.append(f"{fact.key} · {version}\n{text}\n{fact.source}")
    limit = store.config(db)["transport"]["message_characters"]
    staff_text(db, chat, case["id"], "\n\n".join(lines)[:limit])
