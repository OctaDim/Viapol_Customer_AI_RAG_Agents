from datetime import date
from decimal import Decimal

import httpx

from services.api.viapol import pricing


def test_group_budget_partial_fare_explained():
    profile = {}
    pricing.extract(profile, "2 взрослых и ребёнок, бюджет 500 BYN за всех")
    assert profile["people"] == 3
    result = pricing.estimate({"price": "180 BYN", "price_basis": "person"}, profile, {}, {})
    assert result["amount"] == "360"
    assert result["status"] == "missing_child_fare"
    profile["budget"]["amount"] = "350"
    assert pricing.estimate({"price": "180 BYN", "price_basis": "person"}, profile, {}, {})["status"] == "above_budget"


def test_nbrb_uses_quotation_units_and_preserves_published_currency_on_error(monkeypatch):
    day = date(2032, 1, 5)
    cfg = {"timeouts": {"exchange_rates_seconds": 5}, "exchange_rates": {"endpoint": "https://api.nbrb.by/exrates/rates"}}

    def quote(url, *, params, timeout):
        assert params == {"parammode": 2, "ondate": day.isoformat()}
        return httpx.Response(200, json={"Cur_Scale": 100, "Cur_OfficialRate": 3.2,
                                        "Cur_Abbreviation": "RUB", "Date": day.isoformat()},
                              request=httpx.Request("GET", url))

    monkeypatch.setattr(pricing.httpx, "get", quote)
    assert pricing.rate("RUB", cfg, day, {}) == Decimal("0.032")

    def unavailable(*args, **kwargs):
        raise httpx.ReadTimeout("test")

    monkeypatch.setattr(pricing.httpx, "get", unavailable)
    profile = {"budget": {"amount": "6000", "currency": "RUB", "basis": "group"}, "people": 1}
    result = pricing.estimate({"price": "170 BYN", "price_basis": "person"}, profile, cfg, {}, day)
    assert result["status"] == "rate_unavailable"
    assert result["currency"] == "BYN"
    assert result["amount"] == "170"
