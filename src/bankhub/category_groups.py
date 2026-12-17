"""Colour groups for categories: a few groups the owner can tell apart at a glance, each category in one.

Colour follows the group, never the rank, so a category keeps its colour every month. The order is the
order the groups are stacked in, and the colours (in the PWA's style.css, `--g-<group>`) were checked for
colour-blind separation in that order. Categories that say nothing about what the money bought (cash,
transfers to people, uncategorised) are "other": grey, not a group.
"""
from __future__ import annotations

import re

GROUPS: list[tuple[str, str]] = [
    ("home", "Home & bills"),
    ("food", "Food"),
    ("getting_around", "Getting around"),
    ("shopping", "Shopping"),
    ("kids", "Kids & school"),
    ("fun", "Fun & subscriptions"),
    ("debt", "Loans, taxes & fees"),
    ("health", "Health"),
]
OTHER = "other"
NAMES = {**dict(GROUPS), OTHER: "Other"}

DEFAULTS: dict[str, str] = {
    # home & bills
    "housing": "home", "home": "home", "property": "home", "utilities": "home", "insurance": "home",
    "pets": "home", "electricity": "home", "internet_mobile": "home",
    # food
    "groceries": "food", "restaurants": "food", "cafes": "food", "food_delivery": "food", "fast_food": "food",
    # getting around
    "transport": "getting_around", "car": "getting_around", "fuel": "getting_around", "travel": "getting_around",
    "flights": "getting_around", "accommodation": "getting_around", "parking": "getting_around",
    "public_transport": "getting_around", "ride_hailing": "getting_around",
    # shopping
    "shopping": "shopping", "clothing": "shopping", "electronics": "shopping", "personal_care": "shopping",
    "online": "shopping", "gifts": "shopping", "books": "shopping",
    # kids & school
    "kids": "kids", "education": "kids", "family": "kids", "sports": "kids",
    # fun & subscriptions
    "entertainment": "fun", "subscriptions": "fun", "streaming": "fun", "games": "fun", "apps": "fun",
    "software": "fun", "cloud": "fun", "ai": "fun", "dev": "fun", "tickets": "fun", "charity": "fun",
    # loans, taxes & fees
    "loans": "debt", "taxes": "debt", "fees": "debt", "interest": "debt",
    # health
    "health": "health", "pharmacy": "health", "clinic": "health",
    # other: grey
    "cash": OTHER, "transfers_out": OTHER, "uncategorized": OTHER, "transfers": OTHER, "money_in": OTHER,
    "refunds": OTHER, "income": OTHER,
}
_SLUG = re.compile(r"^[a-z_]{2,30}$")


def valid_group(group: str) -> bool:
    return group in NAMES


def group_map(categories, chosen: dict | None = None) -> dict[str, str]:
    """Each category's group: the owner's choice first, then the default, else "other"."""
    chosen = {k: v for k, v in (chosen or {}).items() if isinstance(k, str) and _SLUG.match(k) and valid_group(v)}
    return {c: chosen.get(c) or DEFAULTS.get(c) or OTHER for c in sorted(set(categories) | set(chosen))}
