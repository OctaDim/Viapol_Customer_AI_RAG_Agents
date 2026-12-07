"""Budget comparisons use published fares and optional dated NBRB quotations."""
import re
from datetime import date
from decimal import Decimal, InvalidOperation

import httpx

AMOUNT = r"(\d{1,3}(?:[ \u00a0\u202f]\d{3})+(?:[.,]\d{1,2})?|\d+(?:[.,]\d{1,2})?)"
CURRENCY = {
    "byn": "BYN", "руб. бел.": "BYN", "бел. руб.": "BYN",
    "rub": "RUB", "рос. руб.": "RUB", "₽": "RUB",
    "usd": "USD", "$": "USD", "eur": "EUR", "€": "EUR",
    "pln": "PLN", "cny": "CNY", "gbp": "GBP",
}
CURRENCIES = "|".join(re.escape(name) for name in CURRENCY)
MONEY = re.compile(AMOUNT + r"\s*(" + CURRENCIES + r")(?!\w)", re.I)
BUDGET = re.compile(r'\b(?:до|бюджет|budget|up to|under|at most)\s*[:=]?\s*', re.I)
ALL = re.compile(r'за всех|на всех|за семью|total|for all|whole group', re.I)
PERSON = re.compile(r'за человека|с человека|на человека|per person|each', re.I)
CHILDREN = re.compile(r'(?:(\d+)\s*(?:реб[её]н\w*|дет\w*|child(?:ren)?)|\bреб[её]н(?:ок|ка)\b|\ba child\b)', re.I)
ADULTS = re.compile(r'(\d+)\s*(?:взросл\w*|adults?)', re.I)


def money(text):
    results = []
    for hit in MONEY.finditer(text):
        raw, currency = hit.groups()
        amount = Decimal("".join(raw.split()).replace(",", "."))
        results.append((amount, CURRENCY[currency.lower()]))
    return results


def extract(profile, text):
    marker = BUDGET.search(text)
    if marker:
        match = MONEY.match(text, marker.end())
        if match:
            value, currency = money(match.group())[0]
            basis = "group" if ALL.search(text) else "person" if PERSON.search(text) else None
            profile["budget"] = {"amount": str(value), "currency": currency, "basis": basis}
    elif profile.get("budget") and not profile["budget"]["basis"]:
        basis = "group" if ALL.search(text) else "person" if PERSON.search(text) else None
        if basis:
            profile["budget"] = profile["budget"] | {"basis": basis}
    adult = ADULTS.search(text)
    child = CHILDREN.search(text)
    if adult:
        profile["adults"] = int(adult[1])
        if not child:
            profile.pop("children", None)
    if child:
        profile["children"] = int(child[1] or 1)
        if adult:
            profile["people"] = int(adult[1]) + profile["children"]


def rate(currency, cfg, day, cache):
    if currency == "BYN":
        return Decimal(1)
    if currency not in cache:
        timeout = cfg["timeouts"]["exchange_rates_seconds"]
        url = cfg["exchange_rates"]["endpoint"].rstrip("/") + "/" + currency
        try:
            r = httpx.get(url, params={"parammode": 2, "ondate": day.isoformat()}, timeout=timeout)
            r.raise_for_status()
            quote = r.json()
            if quote["Cur_Abbreviation"].upper() != currency or quote["Date"][:10] != day.isoformat():
                raise ValueError("Unexpected quotation")
            factor = Decimal(str(quote["Cur_OfficialRate"])) / Decimal(quote["Cur_Scale"])
            cache[currency] = factor if factor.is_finite() and factor > 0 else None
        except (httpx.HTTPError, KeyError, ValueError, InvalidOperation, TypeError, ZeroDivisionError):
            cache[currency] = None
    return cache[currency]


def estimate(card, profile, cfg, rates, day=None):
    budget = profile.get("budget")
    if not budget or not budget["basis"]:
        return None
    day = day or date.today()
    known = money(card["price"])
    result = {"budget": budget, "status": "unknown", "source": "published"}
    by_currency = dict((currency, amount) for amount, currency in known)
    if not known or len(by_currency) != len(known) or card.get("price_basis") != "person":
        return result
    adults = profile.get("adults")
    children = profile.get("children", 0)
    if adults is None and children:
        return result
    adults = profile["people"] if adults is None else adults
    multiplier = adults if budget["basis"] == "group" else 1
    price, currency = known[0]
    subtotal = price * multiplier
    result |= {"amount": str(subtotal), "currency": currency, "count": multiplier}
    if currency == budget["currency"]:
        converted = Decimal(budget["amount"])
    else:
        from_rate = rate(budget["currency"], cfg, day, rates)
        into_rate = rate(currency, cfg, day, rates)
        if not from_rate or not into_rate:
            return result | {"status": "rate_unavailable"}
        converted = Decimal(budget["amount"]) * from_rate / into_rate
        result |= {"converted_budget": f"{converted:.2f}", "rate_date": day.isoformat()}
    if subtotal > converted:
        return result | {"status": "above_budget"}
    return result | {"status": "missing_child_fare" if children else "within_budget"}


def explanation(estimate, lang):
    if not estimate:
        return ""
    en = lang == "en"
    status = estimate["status"]
    if status == "unknown":
        return (" Staff must verify the fare conditions for this group." if en else
                " Сотрудник уточнит применимые условия тарифа для вашей группы.")
    amount = f'{estimate["amount"]} {estimate["currency"]}'
    body = (" Published subtotal: " if en else " Известная часть стоимости — ") + amount + "."
    if status == "missing_child_fare":
        body += (" The child fare is not published. Staff will confirm whether the trip fits your budget." if en else
                 " Детский тариф не опубликован. Сотрудник уточнит его и проверит, укладывается ли поездка в ваш бюджет.")
    elif status == "missing_participant_fare":
        body += (" Staff will verify fares for the remaining participants." if en else
                 " Сотрудник уточнит тарифы остальных участников.")
    elif status == "above_budget":
        body += (" Above the stated budget." if en else " Этот вариант превышает указанный бюджет.")
    elif status == "rate_unavailable":
        body += (" The exchange rate is unavailable, so the fare is shown in the published currency." if en else
                 " Курс недоступен, поэтому цена показана в валюте тура.")
    if estimate.get("rate_date"):
        body += (" Indicative NBRB rate on " if en else " Ориентировочный курс НБРБ на ") + estimate["rate_date"] + "."
    return body + (" Viapol staff will confirm the final price and rate." if en else
                   " Итоговую стоимость и применимый курс подтвердит сотрудник Виаполя.")
