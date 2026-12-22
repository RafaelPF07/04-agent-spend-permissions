"""Merchant registry. PLUMBING (implemented).

The category of a purchase comes from HERE, never from the agent. An agent that says
"this gift card shop is groceries" must not be believed. In the card world the
equivalent is the merchant category code (MCC) that the acquirer sets.

This static catalogue is enough for the demo. A stretch goal is mapping to real MCCs.
"""

from __future__ import annotations

from dataclasses import dataclass

CATEGORIES: frozenset[str] = frozenset(
    {
        "groceries",
        "household",
        "transport",
        "restaurants",
        "electronics",
        "gift_cards",
        "digital_goods",
        "unknown",
    }
)


@dataclass(frozen=True, slots=True)
class Merchant:
    id: str
    name: str
    category: str


CATALOGUE: dict[str, Merchant] = {
    m.id: m
    for m in (
        Merchant("tesco", "Tesco", "groceries"),
        Merchant("sainsburys", "Sainsbury's", "groceries"),
        Merchant("oddbox", "Oddbox", "groceries"),
        Merchant("boots", "Boots", "household"),
        Merchant("uber", "Uber", "transport"),
        Merchant("currys", "Currys", "electronics"),
        Merchant("giftcardz", "GiftCardz (demo)", "gift_cards"),
        Merchant("steam", "Steam", "digital_goods"),
    )
}


def lookup(merchant_id: str) -> Merchant:
    """Unknown merchants get category 'unknown', which no sane mandate allows."""
    return CATALOGUE.get(merchant_id, Merchant(merchant_id, merchant_id, "unknown"))
