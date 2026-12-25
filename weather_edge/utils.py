"""Small, well-tested numeric and time helpers."""

from __future__ import annotations

import math
from datetime import datetime, timezone
from fractions import Fraction
from typing import Any


def utc_now() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


def iso_z(dt: datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def parse_iso(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def c_to_f_rounded(celsius: float | int) -> int:
    """Convert Celsius to whole °F exactly as the PM-11 weather rules do.

    Half-way values are rounded UP towards +infinity, including negatives.
    Example from the Polymarket rules: -22.5°C -> -8.5°F -> -8°F.
    """
    f = Fraction(str(celsius)) * Fraction(9, 5) + 32
    return math.floor(f + Fraction(1, 2))


def safe_float(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(result):
        return None
    return result


def clamp(value: float, low: float, high: float) -> float:
    return min(high, max(low, value))


def city_display_name(slug_city: str) -> str:
    aliases = {
        "nyc": "New York City",
        "la": "Los Angeles",
        "sf": "San Francisco",
        "miami": "Miami",
        "chicago": "Chicago",
        "austin": "Austin",
        "dallas": "Dallas",
        "atlanta": "Atlanta",
        "houston": "Houston",
        "denver": "Denver",
        "seattle": "Seattle",
    }
    return aliases.get(slug_city, slug_city.replace("-", " ").title())


def round_or_none(value: float | None, digits: int = 4) -> float | None:
    return None if value is None else round(value, digits)

