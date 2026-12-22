from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError

from agentspend import auth, merchants
from agentspend.schemas import AuthoriseRequest, MandateSpec

NOW = datetime(2026, 10, 21, 12, tzinfo=UTC)


def spec(**kw):
    base = dict(
        agent_id="ag_1",
        valid_from=NOW,
        valid_until=NOW + timedelta(days=30),
        allowed_categories=["groceries"],
        per_transaction_max_minor=2000,
        rolling_limits=[{"cap_minor": 5000, "window": "P7D"}],
        approval_threshold_minor=1500,
    )
    base.update(kw)
    return MandateSpec(**base)


def test_valid_spec_parses_iso_duration():
    s = spec()
    assert s.rolling_limits[0].window == timedelta(days=7)
    assert s.currency == "GBP"


@pytest.mark.parametrize(
    "bad",
    [
        {"valid_until": NOW - timedelta(days=1)},
        {"allowed_categories": []},
        {"allowed_categories": ["weapons"]},
        {"per_transaction_max_minor": None, "rolling_limits": []},
        {"approval_threshold_minor": 5000},
        {"per_transaction_max_minor": 12.5},
        {"valid_until": datetime(2026, 12, 1)},  # naive
        {"currency": "XYZ"},
        {"unexpected_field": 1},
    ],
)
def test_bad_specs_rejected(bad):
    with pytest.raises(ValidationError):
        spec(**bad)


def test_authorise_request_rejects_float_and_zero():
    AuthoriseRequest(merchant_id="tesco", amount_minor=850)
    for bad in (8.5, 0, -1, "850"):
        with pytest.raises(ValidationError):
            AuthoriseRequest(merchant_id="tesco", amount_minor=bad)  # type: ignore[arg-type]


def test_api_keys():
    k = auth.generate_api_key(auth.KeyKind.AGENT)
    assert auth.kind_of(k) is auth.KeyKind.AGENT
    assert auth.kind_of("sk_live_nope") is None
    assert len(auth.hash_api_key(k)) == 64
    assert auth.hash_api_key(k) != auth.hash_api_key(k + "x")
    assert auth.parse_bearer(f"Bearer {k}") == k
    assert auth.parse_bearer("Basic abc") is None
    assert auth.parse_bearer(None) is None


def test_merchant_category_comes_from_registry():
    assert merchants.lookup("tesco").category == "groceries"
    assert merchants.lookup("never-heard-of-it").category == "unknown"
