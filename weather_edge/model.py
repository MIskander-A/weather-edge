"""Pure scoring functions: ensemble → bracket probabilities → edge and Brier."""

from __future__ import annotations

import statistics
from dataclasses import dataclass
from typing import Iterable

from .brackets import BracketRange, find_bracket_index
from .utils import c_to_f_rounded, clamp


@dataclass
class ProbabilityResult:
    n_members: int
    counts: list[int]
    probabilities: list[float]
    unmapped: int
    mean_c: float
    std_c: float
    member_values_c: list[float]


def distribution_from_members(
    values_c: list[float], brackets: list[BracketRange]
) -> ProbabilityResult:
    """Map each member's daily max to one bracket and count the frequencies."""
    if not values_c:
        raise ValueError("No ensemble member values")
    counts = [0] * len(brackets)
    unmapped = 0
    for value_c in values_c:
        value_f = c_to_f_rounded(value_c)
        idx = find_bracket_index(brackets, value_f)
        if idx is None:
            unmapped += 1
        else:
            counts[idx] += 1
    n = len(values_c)
    return ProbabilityResult(
        n_members=n,
        counts=counts,
        probabilities=[count / n for count in counts],
        unmapped=unmapped,
        mean_c=statistics.fmean(values_c),
        std_c=statistics.pstdev(values_c),
        member_values_c=values_c,
    )


def taker_fee_per_share(price: float, rate: float, exponent: float = 1.0) -> float:
    """Polymarket taker fee in USDC per share.

    Fee docs (fetched 2026-12-25): fee = rate × (p × (1-p))^exponent per share.
    Weather rate is 0.01 and peaks at $0.0025/share at p=0.50 (i.e. $0.25 on
    100 shares). Maker fee is zero, but this MVP evaluates taker entries only.
    """
    p = clamp(price, 0.0, 1.0)
    return rate * ((p * (1.0 - p)) ** exponent)


def _side_edge(
    win_probability: float,
    ask: float | None,
    rate: float,
    exponent: float,
) -> dict | None:
    if ask is None or not (0.0 < ask < 1.0):
        return None
    fee = taker_fee_per_share(ask, rate, exponent)
    gross = win_probability - ask
    return {
        "entry_price": ask,
        "gross_edge": gross,
        "fee_est": fee,
        "net_edge": gross - fee,
    }


def evaluate_bracket(
    probability_yes: float,
    *,
    yes_ask: float | None,
    no_ask: float | None,
    yes_ask_size: float | None = None,
    no_ask_size: float | None = None,
    fee_rate: float = 0.0,
    fee_exponent: float = 1.0,
    std_c: float | None = None,
    min_edge: float = 0.25,
    min_std_no_c: float = 0.8,
    no_price_min: float = 0.20,
    no_price_max: float = 0.75,
    min_top_size: float = 0.0,
) -> dict:
    """Compare model probability with executable YES/NO taker asks.

    Only the top of book is considered. There is no slippage beyond the top
    level, no gas/bridging cost, no queue modelling and no order placement.
    """
    yes = _side_edge(probability_yes, yes_ask, fee_rate, fee_exponent)
    no = _side_edge(1.0 - probability_yes, no_ask, fee_rate, fee_exponent)
    sides: dict[str, dict | None] = {"YES": yes, "NO": no}
    available = [(name, edge) for name, edge in sides.items() if edge is not None]
    best_side: str | None = None
    best: dict | None = None
    if available:
        best_side, best = max(available, key=lambda pair: pair[1]["net_edge"])

    best_top_size = (
        yes_ask_size if best_side == "YES" else no_ask_size if best_side == "NO" else None
    )
    research_flag = False
    reasons: list[str] = []
    if best_side is not None and best is not None:
        size_ok = min_top_size <= 0 or (
            best_top_size is not None and best_top_size >= min_top_size
        )
        if best["net_edge"] >= min_edge and size_ok:
            if min_top_size > 0:
                reasons.append(f"top size >= {min_top_size:g} shares")
            if best_side == "YES":
                research_flag = True
                reasons.append(f"net edge >= {min_edge:.2f}")
            elif (
                std_c is not None
                and std_c >= min_std_no_c
                and no_price_min <= best["entry_price"] <= no_price_max
            ):
                research_flag = True
                reasons.append(f"net edge >= {min_edge:.2f}")
                reasons.append(f"ensemble std >= {min_std_no_c:.2f}°C")
                reasons.append(
                    f"NO price in [{no_price_min:.2f}, {no_price_max:.2f}]"
                )

    return {
        "yes": yes,
        "no": no,
        "best_side": best_side,
        "best_entry_price": best["entry_price"] if best else None,
        "best_gross_edge": best["gross_edge"] if best else None,
        "best_fee_est": best["fee_est"] if best else None,
        "best_net_edge": best["net_edge"] if best else None,
        "best_top_size": best_top_size,
        "research_flag": research_flag,
        "research_reasons": reasons,
    }


def brier_score(probabilities: Iterable[float], winner_index: int) -> float:
    """Multi-bracket Brier score: sum_i (p_i - outcome_i)^2."""
    total = 0.0
    for index, probability in enumerate(probabilities):
        outcome = 1.0 if index == winner_index else 0.0
        total += (probability - outcome) ** 2
    return total


def normalized_prices(prices: list[float | None]) -> list[float] | None:
    """Normalise YES mids across brackets for a fair market Brier baseline."""
    if not prices or any(p is None for p in prices):
        return None
    total = sum(float(p) for p in prices if p is not None)
    if total <= 0:
        return None
    return [float(p) / total for p in prices if p is not None]


def score_snapshot(payload: dict, winning_market_id: str) -> dict:
    """Score one stored snapshot against the resolved winning bracket."""
    brackets = payload.get("brackets") or []
    if not brackets:
        raise ValueError("Snapshot has no brackets")
    model_probs: list[float] = []
    market_prices: list[float | None] = []
    winner_index: int | None = None
    for index, bracket in enumerate(brackets):
        model_probs.append(float(bracket["model_probability"]))
        market_prices.append((bracket.get("market") or {}).get("mid_yes"))
        if str(bracket.get("market_id")) == str(winning_market_id):
            winner_index = index
    if winner_index is None:
        raise ValueError("Winning market id is not present in snapshot")
    market_probs = normalized_prices(market_prices)
    result = {
        "model_brier": brier_score(model_probs, winner_index),
        "market_brier": (
            brier_score(market_probs, winner_index) if market_probs is not None else None
        ),
        "model_winner_probability": model_probs[winner_index],
        "market_winner_probability": (
            market_probs[winner_index] if market_probs is not None else None
        ),
        "winner_index": winner_index,
    }
    return result
