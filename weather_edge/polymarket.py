"""Polymarket discovery, market metadata and executable CLOB quotes.

MVP scope: Polymarket's daily highest-temperature events. Kalshi is not
included because its public API returned HTTP 403 from this environment.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from typing import Any
from urllib.parse import parse_qs, urlparse

from .brackets import BracketParseError, parse_bracket_range
from .http_client import HttpClient
from .utils import city_display_name, iso_z, safe_float

log = logging.getLogger(__name__)

GAMMA_EVENTS_URL = "https://gamma-api.polymarket.com/events"
CLOB_BOOKS_URL = "https://clob.polymarket.com/books"

_MONTHS = {
    "january": 1,
    "february": 2,
    "march": 3,
    "april": 4,
    "may": 5,
    "june": 6,
    "july": 7,
    "august": 8,
    "september": 9,
    "october": 10,
    "november": 11,
    "december": 12,
}

_SLUG_RE = re.compile(
    r"^highest-temperature-in-(?P<city>.+)-on-(?P<month>[a-z]+)-(?P<day>\d{1,2})-(?P<year>\d{4})$"
)
_STATION_RE = re.compile(r"\b([A-Z][A-Z0-9]{3})\b")


@dataclass
class Quote:
    best_bid: float | None = None
    best_ask: float | None = None
    bid_size: float | None = None
    ask_size: float | None = None
    as_of_utc: str | None = None

    def as_dict(self) -> dict[str, float | None]:
        return {
            "best_bid": self.best_bid,
            "best_ask": self.best_ask,
            "bid_size": self.bid_size,
            "ask_size": self.ask_size,
            "as_of_utc": self.as_of_utc,
        }


@dataclass
class WeatherMarket:
    market_id: str
    title: str
    slug: str
    low_f: int | None
    high_f: int | None
    yes_token_id: str
    no_token_id: str
    gamma_yes_price: float | None
    gamma_best_bid: float | None
    gamma_best_ask: float | None
    fee_rate: float
    fee_exponent: float
    volume: float
    liquidity: float
    accepting_orders: bool
    yes_quote: Quote = field(default_factory=Quote)
    no_quote: Quote = field(default_factory=Quote)

    @property
    def bracket_label(self) -> str:
        if self.low_f is None:
            return f"{self.high_f}°F or below"
        if self.high_f is None:
            return f"{self.low_f}°F or higher"
        return f"{self.low_f}°F to {self.high_f}°F"

    @property
    def market_mid_yes(self) -> float | None:
        bid, ask = self.yes_quote.best_bid, self.yes_quote.best_ask
        if bid is not None and ask is not None and ask >= bid:
            return (bid + ask) / 2
        return self.gamma_yes_price


@dataclass
class WeatherEvent:
    event_id: str
    slug: str
    title: str
    city_key: str
    city_name: str
    station: str
    market_date: str
    end_date: str | None
    volume: float
    liquidity: float
    neg_risk: bool
    description: str
    resolution_source: str
    markets: list[WeatherMarket]

    @property
    def polymarket_url(self) -> str:
        return f"https://polymarket.com/event/{self.slug}"


def _json_field(value: Any, default: Any) -> Any:
    if value is None:
        return default
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return default
    return value


def _parse_event_date(slug: str) -> tuple[str, date] | None:
    match = _SLUG_RE.match(slug or "")
    if not match:
        return None
    month = _MONTHS.get(match.group("month").lower())
    if month is None:
        return None
    try:
        parsed = date(int(match.group("year")), month, int(match.group("day")))
    except ValueError:
        return None
    return match.group("city").lower(), parsed


def extract_station(raw_event: dict[str, Any]) -> str | None:
    """Prefer the ids= query parameter from resolutionSource; fall back to description."""
    source = raw_event.get("resolutionSource") or ""
    try:
        query = parse_qs(urlparse(source).query)
        station = (query.get("ids") or [None])[0]
        if station and re.fullmatch(r"[A-Z0-9]{4}", station):
            return station
    except ValueError:
        pass
    description = raw_event.get("description") or ""
    # Most weather events mention the airport code as "(KLGA)".
    parenthesized = re.search(r"\(([A-Z0-9]{4})\)", description)
    if parenthesized:
        return parenthesized.group(1)
    match = _STATION_RE.search(description)
    if match and match.group(1) != "METAR":
        return match.group(1)
    return None


def _parse_fee(raw_market: dict[str, Any]) -> tuple[float, float]:
    schedule = raw_market.get("feeSchedule")
    if isinstance(schedule, str):
        schedule = _json_field(schedule, None)
    if isinstance(schedule, dict):
        return float(schedule.get("rate") or 0.0), float(schedule.get("exponent") or 1.0)
    if raw_market.get("feeType") == "weather_fees":
        return 0.01, 1.0
    return 0.0, 1.0


def parse_event(raw_event: dict[str, Any]) -> WeatherEvent | None:
    slug = raw_event.get("slug") or ""
    parsed = _parse_event_date(slug)
    if parsed is None:
        return None
    city_key, market_date = parsed
    station = extract_station(raw_event)
    if not station:
        log.warning("Skipping %s: no station code found", slug)
        return None

    markets: list[WeatherMarket] = []
    for raw in raw_event.get("markets") or []:
        title = raw.get("groupItemTitle") or raw.get("question") or ""
        try:
            bracket = parse_bracket_range(title)
        except BracketParseError:
            try:
                bracket = parse_bracket_range(raw.get("question") or "")
            except BracketParseError as exc:
                log.warning("Skipping event %s: %s", slug, exc)
                return None

        outcomes = _json_field(raw.get("outcomes"), ["Yes", "No"])
        tokens = _json_field(raw.get("clobTokenIds"), [])
        prices = _json_field(raw.get("outcomePrices"), [])
        if not isinstance(outcomes, list) or not isinstance(tokens, list) or len(tokens) < 2:
            log.warning("Skipping event %s: missing outcome tokens", slug)
            return None
        try:
            yes_idx = outcomes.index("Yes")
            no_idx = outcomes.index("No")
        except ValueError:
            log.warning("Skipping event %s: outcomes are not Yes/No", slug)
            return None
        gamma_yes_price = (
            safe_float(prices[yes_idx])
            if isinstance(prices, list) and len(prices) > yes_idx
            else None
        )
        fee_rate, fee_exponent = _parse_fee(raw)
        markets.append(
            WeatherMarket(
                market_id=str(raw.get("id")),
                title=raw.get("question") or title,
                slug=raw.get("slug") or "",
                low_f=bracket.low_f,
                high_f=bracket.high_f,
                yes_token_id=str(tokens[yes_idx]),
                no_token_id=str(tokens[no_idx]),
                gamma_yes_price=gamma_yes_price,
                gamma_best_bid=safe_float(raw.get("bestBid")),
                gamma_best_ask=safe_float(raw.get("bestAsk")),
                fee_rate=fee_rate,
                fee_exponent=fee_exponent,
                volume=safe_float(raw.get("volume")) or 0.0,
                liquidity=safe_float(raw.get("liquidity")) or 0.0,
                accepting_orders=bool(raw.get("acceptingOrders", True)),
            )
        )

    if not markets:
        return None
    return WeatherEvent(
        event_id=str(raw_event.get("id")),
        slug=slug,
        title=raw_event.get("title") or slug,
        city_key=city_key,
        city_name=city_display_name(city_key),
        station=station,
        market_date=market_date.isoformat(),
        end_date=raw_event.get("endDate"),
        volume=safe_float(raw_event.get("volume")) or 0.0,
        liquidity=safe_float(raw_event.get("liquidity")) or 0.0,
        neg_risk=bool(raw_event.get("negRisk")),
        description=raw_event.get("description") or "",
        resolution_source=raw_event.get("resolutionSource") or "",
        markets=markets,
    )


def fetch_temperature_events(
    client: HttpClient, cities: tuple[str, ...] | None = None, max_pages: int = 5
) -> list[WeatherEvent]:
    """Fetch open weather events and keep the highest-temperature series."""
    by_slug: dict[str, WeatherEvent] = {}
    for page in range(max_pages):
        batch = client.get_json(
            GAMMA_EVENTS_URL,
            params={
                "tag_slug": "weather",
                "closed": "false",
                "limit": 100,
                "offset": page * 100,
            },
        )
        if not isinstance(batch, list) or not batch:
            break
        for raw in batch:
            slug = raw.get("slug") or ""
            if not slug.startswith("highest-temperature-in-"):
                continue
            parsed = _parse_event_date(slug)
            if parsed is None:
                continue
            if cities and parsed[0] not in cities:
                continue
            event = parse_event(raw)
            if event is not None:
                by_slug[event.slug] = event
        if len(batch) < 100:
            break
    return list(by_slug.values())


def _best_levels(levels: Any, *, bids: bool) -> tuple[float | None, float | None]:
    prices: list[tuple[float, float]] = []
    for level in levels or []:
        price = safe_float(level.get("price"))
        size = safe_float(level.get("size")) or 0.0
        if price is not None and size > 0:
            prices.append((price, size))
    if not prices:
        return None, None
    price, size = max(prices, key=lambda x: x[0]) if bids else min(prices, key=lambda x: x[0])
    return price, size


def fetch_order_books(
    client: HttpClient, token_ids: list[str], chunk_size: int = 100
) -> dict[str, Quote]:
    """Batch-fetch CLOB books. Returns asset_id -> best bid/ask and top size."""
    result: dict[str, Quote] = {}
    unique = list(dict.fromkeys(token_ids))
    for start in range(0, len(unique), chunk_size):
        chunk = unique[start : start + chunk_size]
        books = client.post_json(CLOB_BOOKS_URL, [{"token_id": token} for token in chunk])
        if not isinstance(books, list):
            raise ValueError("Unexpected /books response")
        for book in books:
            asset_id = str(book.get("asset_id") or book.get("assetId") or "")
            if not asset_id:
                continue
            bid, bid_size = _best_levels(book.get("bids"), bids=True)
            ask, ask_size = _best_levels(book.get("asks"), bids=False)
            as_of_utc = None
            raw_timestamp = safe_float(book.get("timestamp"))
            if raw_timestamp is not None:
                seconds = raw_timestamp / 1000 if raw_timestamp > 1e12 else raw_timestamp
                try:
                    as_of_utc = iso_z(datetime.fromtimestamp(seconds, tz=timezone.utc))
                except (OverflowError, OSError, ValueError):
                    as_of_utc = None
            result[asset_id] = Quote(bid, ask, bid_size, ask_size, as_of_utc)
    return result


def attach_order_books(events: list[WeatherEvent], books: dict[str, Quote]) -> None:
    """Attach executable CLOB quotes, falling back to Gamma top-of-book for YES."""
    for event in events:
        for market in event.markets:
            yes_quote = books.get(market.yes_token_id)
            no_quote = books.get(market.no_token_id)
            if yes_quote is not None:
                market.yes_quote = yes_quote
            else:
                market.yes_quote = Quote(
                    best_bid=market.gamma_best_bid,
                    best_ask=market.gamma_best_ask,
                )
            if no_quote is not None:
                market.no_quote = no_quote


def all_token_ids(events: list[WeatherEvent]) -> list[str]:
    return [
        token
        for event in events
        for market in event.markets
        for token in (market.yes_token_id, market.no_token_id)
    ]
