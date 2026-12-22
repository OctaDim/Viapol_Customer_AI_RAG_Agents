import pytest

from services.api.viapol import pricing


@pytest.mark.parametrize(("price", "basis", "currency", "people", "status", "total"), [
    ("180 BYN", "person", "BYN", 3, "above_budget", "540"),
    ("480 BYN", "group", "BYN", 3, "within_budget", "480"),
    ("180 BYN", "person", "RUB", 3, "unknown", "540"),
    ("180 BYN / 160 BYN", "person", "BYN", 3, "unknown", None),
    ("180 BYN", "unknown", "BYN", 3, "unknown", None),
])
def test_one_published_fare_compared_with_group_budget(price, basis, currency, people, status, total):
    profile = {"people": people, "adults": 2, "children": 1,
               "budget": {"amount": "500", "currency": currency, "basis": "group"}}
    result = pricing.estimate({"price": price, "price_basis": basis}, profile)
    assert result["status"] == status
    assert result.get("amount") == total
    assert result["budget"] == profile["budget"]
    assert not {"converted_budget", "rate_date"} & result.keys()


def test_group_fare_does_not_get_divided_to_match_per_person_budget():
    result = pricing.estimate({"price": "500 BYN", "price_basis": "group"}, {
        "people": 4, "budget": {"amount": "180", "currency": "BYN", "basis": "person"},
    })
    assert result["status"] == "unknown"
    assert result["amount"] == "500"
