"""Compare one published fare and a budget on the same terms."""
import re
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import BaseModel, Field, ValidationError

AMOUNT = r"(\d{1,3}(?:[ \u00a0\u202f]\d{3})+(?:[.,]\d{1,2})?|\d+(?:[.,]\d{1,2})?)"
CURRENCY = {
    "byn": "BYN", "руб. бел.": "BYN", "бел. руб.": "BYN",
    "rub": "RUB", "рос. руб.": "RUB", "₽": "RUB",
    "usd": "USD", "$": "USD", "eur": "EUR", "€": "EUR",
    "pln": "PLN", "cny": "CNY", "gbp": "GBP",
}
CURRENCIES = "|".join(re.escape(name) for name in CURRENCY)
MONEY = re.compile(AMOUNT + r"\s*(" + CURRENCIES + r")(?!\w)", re.IGNORECASE)
BUDGET = re.compile(r'\b(?:до|бюджет|budget|up to|under|at most)\s*[:=]?\s*', re.IGNORECASE)
ALL = re.compile(r'за всех|на всех|за семью|total|for all|whole group', re.IGNORECASE)
PERSON = re.compile(r'за человека|с человека|на человека|per person|each', re.IGNORECASE)
CHILDREN = re.compile(r'(?:(\d+)\s*(?:реб[её]н\w*|дет\w*|child(?:ren)?)|\bреб[её]н(?:ок|ка)\b|\ba child\b)', re.IGNORECASE)
ADULTS = re.compile(r'(\d+)\s*(?:взросл\w*|adults?)', re.IGNORECASE)
EXCLUDED_FARE = re.compile(r'\b(?:детск\w*|дети|детей|реб[её]н\w*|child\w*|доплат\w*|supplement)\b', re.IGNORECASE)
INDICATIVE = re.compile(r'^\s*(?:от|from)\s+', re.IGNORECASE)


class Budget(BaseModel):
    amount: Annotated[Decimal, Field(ge=0, allow_inf_nan=False)]
    currency: str
    basis: Literal["person", "group"] | None


class PublishedFare(BaseModel):
    amount: Annotated[Decimal, Field(ge=0, allow_inf_nan=False)]
    currency: str
    basis: Literal["person", "group"]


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


def published_fare(card):
    known = money(card["price"])
    if (len(known) != 1 or card.get("price_basis") not in {"person", "group"}
            or EXCLUDED_FARE.search(card["price"]) or INDICATIVE.search(card["price"])):
        return None
    (amount, currency), = known
    return PublishedFare(amount=amount, currency=currency, basis=card["price_basis"])


def visible_price(card, lang):
    raw = card["price"]
    if EXCLUDED_FARE.search(raw) or len(money(raw)) > 1:
        return "Fare to be confirmed" if lang == "en" else "Тариф уточняется"
    if fare := published_fare(card):
        suffix = {"person": ("на человека", "per person"), "group": ("за группу", "per group")}[fare.basis]
        return f"{fare.amount} {fare.currency} {suffix[lang == 'en']}"
    return raw


def estimate(card, profile):
    raw_budget = profile.get("budget")
    try:
        budget = Budget.model_validate(raw_budget) if raw_budget is not None else None
    except ValidationError:
        return None
    result = {"budget": budget.model_dump(mode="json") if budget else None, "status": "unknown", "source": "published"}
    fare = published_fare(card)
    if not fare:
        return result
    basis = "person" if fare.basis == "person" and budget and budget.basis == "person" else "group"
    multiplier = profile.get("people") if fare.basis == "person" and basis == "group" else 1
    if type(multiplier) is not int or multiplier < 1:
        return result
    total = fare.amount * multiplier
    result |= {"amount": str(total), "currency": fare.currency, "basis": basis}
    solo = profile.get("people") == 1 and budget and budget.basis is None
    if budget and budget.currency == fare.currency and (budget.basis == basis or solo):
        result["status"] = "above_budget" if total > budget.amount else "within_budget"
    return result


def basis_matters(profile, cards):
    budget = profile.get("budget")
    if not budget or budget.get("basis") or not profile.get("people"):
        return False
    for size in profile.get("party_sizes") or [profile["people"]]:
        if size <= 1:
            continue
        for card in cards:
            fare = published_fare(card)
            if not fare or fare.currency != budget["currency"]:
                continue
            cap = Decimal(budget["amount"])
            total = fare.amount * size if fare.basis == "person" else fare.amount
            if cap < total <= cap * size:
                return True
    return False


def unconfirmed_budget(card):
    estimate = card.get("cost_estimate") or {}
    return estimate.get("status") != "within_budget"


def explanation(estimate, lang):
    if not estimate:
        return ""
    en = lang == "en"
    status = estimate["status"]
    body = ""
    if estimate.get("amount") is not None and estimate.get("basis"):
        amount = f'{estimate["amount"]} {estimate["currency"]}'
        if estimate["basis"] == "group":
            body += f" For the group: {amount}." if en else f" За группу — {amount}."
        else:
            body += f" Per person: {amount}." if en else f" На человека — {amount}."
    budget = estimate.get("budget")
    if budget:
        amount = f'{budget["amount"]} {budget["currency"]}'
        body += f" Budget: {amount}." if en else f" Бюджет — {amount}."
    if status == "above_budget":
        body += (" Above the stated budget." if en else " Этот вариант превышает указанный бюджет.")
    elif status == "within_budget":
        body += (" Within the stated budget." if en else " Укладывается в бюджет.")
    elif budget or not body:
        body += (" Viapol staff will verify the applicable fare and budget." if en else
                 " Сотрудник Виаполя уточнит применимый тариф и соответствие бюджету.")
    return body
