"""Parse Polymarket temperature bracket labels and map °F to a bracket."""

from __future__ import annotations

import re
from dataclasses import dataclass


class BracketParseError(ValueError):
    pass


@dataclass(frozen=True)
class BracketRange:
    low_f: int | None
    high_f: int | None

    @property
    def label(self) -> str:
        if self.low_f is None:
            return f"{self.high_f}°F or below"
        if self.high_f is None:
            return f"{self.low_f}°F or higher"
        return f"{self.low_f}°F to {self.high_f}°F"

    def contains(self, value_f: int) -> bool:
        if self.low_f is not None and value_f < self.low_f:
            return False
        if self.high_f is not None and value_f > self.high_f:
            return False
        return True

    def as_dict(self) -> dict:
        return {"low_f": self.low_f, "high_f": self.high_f, "label": self.label}


_BELOW = re.compile(r"(-?\d+)\s*°?\s*F\s+or\s+(?:below|lower)", re.IGNORECASE)
_ABOVE = re.compile(r"(-?\d+)\s*°?\s*F\s+or\s+(?:higher|above|more)", re.IGNORECASE)
_RANGE = re.compile(
    r"(-?\d+)\s*°?\s*F\s+(?:to|–|—|-)\s*(-?\d+)\s*°?\s*F", re.IGNORECASE
)
_BETWEEN = re.compile(
    r"between\s+(-?\d+)\s*°?\s*F\s+and\s+(-?\d+)\s*°?\s*F", re.IGNORECASE
)


def parse_bracket_range(text: str) -> BracketRange:
    """Parse labels such as '52°F to 53°F', '45°F or below', '64°F or higher'."""
    cleaned = (text or "").replace("\u00a0", " ").strip()
    match = _BELOW.search(cleaned)
    if match:
        return BracketRange(None, int(match.group(1)))
    match = _ABOVE.search(cleaned)
    if match:
        return BracketRange(int(match.group(1)), None)
    match = _RANGE.search(cleaned)
    if match:
        low, high = int(match.group(1)), int(match.group(2))
        if low > high:
            raise BracketParseError(f"Bracket low > high: {cleaned!r}")
        return BracketRange(low, high)
    match = _BETWEEN.search(cleaned)
    if match:
        low, high = int(match.group(1)), int(match.group(2))
        if low > high:
            raise BracketParseError(f"Bracket low > high: {cleaned!r}")
        return BracketRange(low, high)
    raise BracketParseError(f"Cannot parse temperature bracket: {cleaned!r}")


def find_bracket_index(brackets: list[BracketRange], value_f: int) -> int | None:
    for index, bracket in enumerate(brackets):
        if bracket.contains(value_f):
            return index
    return None


def validate_partition(brackets: list[BracketRange]) -> None:
    """Raise ValueError unless sorted brackets form a complete disjoint partition."""
    if not brackets:
        raise ValueError("No brackets supplied")
    ordered = sorted(
        brackets, key=lambda b: (b.low_f is not None, b.low_f if b.low_f is not None else 0)
    )
    if ordered[0].low_f is not None:
        raise ValueError("Lowest bracket is not open-ended below")
    if ordered[-1].high_f is not None:
        raise ValueError("Highest bracket is not open-ended above")
    for left, right in zip(ordered, ordered[1:]):
        if left.high_f is None or right.low_f is None:
            raise ValueError("Multiple open-ended brackets")
        if right.low_f != left.high_f + 1:
            raise ValueError(
                f"Brackets are not contiguous: {left.label} then {right.label}"
            )
