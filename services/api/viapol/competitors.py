"""Normalize the facts that can be compared with a Viapol departure."""

import re
from typing import Literal

from viapol_mcp.comparison import ComparisonPage, read_page
from viapol_mcp.models import MCPModel

from . import source_mcp
from .pricing import money


class ReferencePrice(MCPModel):
    amount: str
    currency: str
    basis: Literal["person", "group"]


class Offer(ComparisonPage):
    reference: ReferencePrice | None
    duration_days: int | None
    meal: str | None
    included: str | None


def meal_condition(text):
    if re.search(r"\b(?:обед|lunch|meal)\b[^.!?;]{0,55}(?:отдельно|доплат|не включ|extra|not included|separately)", text, re.IGNORECASE):
        return "extra"
    if re.search(r"\b(?:обед|lunch|meal)\b[^.!?;]{0,40}(?:включ[её]н|входит|included)|в стоимость входит[^.!?;]{0,80}\bобед", text, re.IGNORECASE):
        return "included"
    return None


def normalize(page):
    body = page.text
    match = re.search(r"(?:цена|стоимость|price)\s*[:—-]?\s*([^.!?\n]{1,65})", body, re.IGNORECASE)
    prices = money(match[1]) if match else []
    quote = None
    if len(prices) == 1:
        amount, currency = prices[0]
        if re.search(r"с\s+человека|за\s+человека|на\s+человека|per\s+person", match[1], re.IGNORECASE):
            quote = ReferencePrice(amount=str(amount), currency=currency, basis="person")
        elif re.search(r"за\s+группу|per\s+group", match[1], re.IGNORECASE):
            quote = ReferencePrice(amount=str(amount), currency=currency, basis="group")
    duration = re.search(r"\b(\d{1,2})\s*(?:дн(?:ей|я)?|день|days?)\b", body, re.IGNORECASE)
    days = int(duration[1]) if duration else 1 if re.search(r"один день|одноднев|one.day|single day", body, re.IGNORECASE) else None
    included = re.search(r"(?:в стоимость вход(?:ит|ят)|в цену включено|included services|price includes)"
                         r"\s*[:—-]?\s*([^.!?]{1,260})", body, re.IGNORECASE)
    return Offer(**page.model_dump(), reference=quote, duration_days=days, meal=meal_condition(body),
                 included=included[1].strip() if included else None)


def read(url, cfg):
    if source_mcp.enabled():
        import asyncio

        from . import domain_mcp

        deadline = cfg["timeouts"]["viapol_website_seconds"] * (cfg["comparison"]["redirect_limit"] + 2)
        try:
            result = asyncio.run(domain_mcp.call_tool("read_comparison", {"url": url}, {"read_comparison"}, deadline))
        except (ValueError, ExceptionGroup):
            return None
    else:
        page = read_page(url, cfg["timeouts"]["viapol_website_seconds"], cfg["comparison"]["redirect_limit"],
                         cfg["comparison"]["page_limit_bytes"])
        result = normalize(page) if page else None
    return result.model_dump() if result else None
