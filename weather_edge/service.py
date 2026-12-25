"""Application service: refresh paper snapshots, resolve them, score the record."""

from __future__ import annotations

import logging
import statistics
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from . import __version__
from .brackets import BracketRange, validate_partition
from .calibration import biases_for_station, load_calibration
from .config import Settings, load_settings
from .http_client import HttpClient
from .metar import ObservedSummary, fetch_metar_awc, fetch_station_info, summarize_awc_metar
from .model import evaluate_bracket, score_snapshot
from .polymarket import (
    GAMMA_EVENTS_URL,
    WeatherEvent,
    all_token_ids,
    attach_order_books,
    fetch_order_books,
    fetch_temperature_events,
)
from .storage import (
    compact_database_file,
    delete_snapshots,
    get_resolutions,
    get_snapshots_for_event,
    init_db,
    insert_snapshot,
    list_unresolved_slugs,
    prune_job_runs,
    record_job_run,
    snapshot_index,
    upsert_resolution,
)
from .utils import c_to_f_rounded, iso_z, parse_iso, utc_now
from .weather import (
    EnsembleForecast,
    fetch_ensemble,
    local_today,
    member_daily_maxima,
)

log = logging.getLogger(__name__)


def _sorted_markets(event: WeatherEvent):
    return sorted(
        event.markets,
        key=lambda market: (
            market.low_f is not None,
            market.low_f if market.low_f is not None else 0,
            market.high_f if market.high_f is not None else 0,
        ),
    )


def _calibration_payload(calibration: dict, station: str, received, now: datetime) -> dict:
    biases, record = biases_for_station(calibration, station)
    generated_at = calibration.get("generated_at")
    age_days = None
    if generated_at:
        try:
            age_days = round((now - parse_iso(generated_at)).total_seconds() / 86400, 2)
        except ValueError:
            age_days = None
    return {
        "source": "Open-Meteo historical forecasts vs IEM routine ASOS/METAR",
        "generated_at": generated_at,
        "age_days": age_days,
        "preliminary": True,
        "point_in_time_validated": bool(received.get("point_in_time_validated", False)),
        "biases_c": biases,
        "default_bias_c": received.get("default_bias_c") if record else 0.0,
        "n_days_observed": record.get("n_days_observed") if record else 0,
        "window_start": record.get("window_start") if record else None,
        "window_end": record.get("window_end") if record else None,
    }


def _build_payload(
    *,
    event: WeatherEvent,
    forecast: EnsembleForecast,
    observed: ObservedSummary,
    observed_error: str | None,
    calibration: dict,
    now: datetime,
    settings: Settings,
    book_source: str,
) -> dict:
    tz_name = forecast.timezone
    try:
        tz = ZoneInfo(tz_name)
    except ZoneInfoNotFoundError:
        tz = timezone.utc
        tz_name = "UTC"
    now_local = now.astimezone(tz)
    today_local = now_local.date().isoformat()
    is_today = event.market_date == today_local
    observed_max_c = observed.maxima_c_by_date.get(event.market_date) if is_today else None
    biases, _record = biases_for_station(calibration, event.station)
    members = member_daily_maxima(
        forecast,
        event.market_date,
        now,
        observed_max_c,
        biases,
    )
    if not members:
        raise ValueError("No ensemble member values for this date")

    markets = _sorted_markets(event)
    bracket_ranges = [BracketRange(m.low_f, m.high_f) for m in markets]
    validate_partition(bracket_ranges)
    values_c = [member.value_c for member in members]
    from .model import distribution_from_members

    distribution = distribution_from_members(values_c, bracket_ranges)
    if distribution.unmapped:
        raise ValueError(
            f"{distribution.unmapped} of {distribution.n_members} members fell outside brackets"
        )

    brackets_payload: list[dict] = []
    for market, bracket, probability, count in zip(
        markets, bracket_ranges, distribution.probabilities, distribution.counts
    ):
        signal = evaluate_bracket(
            probability,
            yes_ask=market.yes_quote.best_ask,
            no_ask=market.no_quote.best_ask,
            yes_ask_size=market.yes_quote.ask_size,
            no_ask_size=market.no_quote.ask_size,
            fee_rate=market.fee_rate,
            fee_exponent=market.fee_exponent,
            std_c=distribution.std_c,
            min_edge=settings.min_edge,
            min_std_no_c=settings.min_std_no_c,
            no_price_min=settings.no_price_min,
            no_price_max=settings.no_price_max,
            min_top_size=settings.min_top_size,
        )
        brackets_payload.append(
            {
                "market_id": market.market_id,
                "slug": market.slug,
                "title": market.title,
                "low_f": market.low_f,
                "high_f": market.high_f,
                "label": bracket.label,
                "model_probability": probability,
                "model_count": count,
                "market": {
                    "mid_yes": market.market_mid_yes,
                    "gamma_yes_price": market.gamma_yes_price,
                    "yes": market.yes_quote.as_dict(),
                    "no": market.no_quote.as_dict(),
                    "fee_rate": market.fee_rate,
                    "fee_exponent": market.fee_exponent,
                    "volume": market.volume,
                    "liquidity": market.liquidity,
                    "accepting_orders": market.accepting_orders,
                },
                "signal": signal,
            }
        )

    best_bracket = max(
        (
            b
            for b in brackets_payload
            if b["signal"]["best_net_edge"] is not None
        ),
        key=lambda b: b["signal"]["best_net_edge"],
        default=None,
    )
    candidates = [b for b in brackets_payload if b["signal"]["research_flag"]]
    ordered_values = sorted(values_c)

    def quantile(q: float) -> float:
        index = round((len(ordered_values) - 1) * q)
        return ordered_values[index]

    lead = "intraday" if is_today else "day_ahead"
    if is_today and observed_max_c is None:
        obs_note = (
            "No routine observation for today's local date was available; "
            "using a full-day ensemble forecast without an observed floor."
        )
    elif is_today:
        obs_note = (
            "Observed daily maximum so far is a hard floor; each member uses "
            "max(observed, remaining forecast + bias)."
        )
    else:
        obs_note = "Future local date: full-day ensemble forecast plus station bias."

    return {
        "schema_version": 1,
        "app_version": __version__,
        "fetched_at": iso_z(now),
        "event": {
            "event_id": event.event_id,
            "slug": event.slug,
            "title": event.title,
            "city_key": event.city_key,
            "city_name": event.city_name,
            "station": event.station,
            "market_date": event.market_date,
            "timezone": tz_name,
            "end_date": event.end_date,
            "volume": event.volume,
            "liquidity": event.liquidity,
            "neg_risk": event.neg_risk,
            "polymarket_url": event.polymarket_url,
            "resolution_source": event.resolution_source,
        },
        "forecast": {
            "source": "Open-Meteo Ensemble API",
            "models_requested": [
                "gfs_seamless",
                "ecmwf_ifs025",
                "icon_seamless",
                "gem_seamless",
            ],
            "fetched_at": forecast.fetched_at,
            "timezone": tz_name,
            "grid_latitude": forecast.grid_latitude,
            "grid_longitude": forecast.grid_longitude,
            "grid_elevation_m": forecast.grid_elevation_m,
            "member_count": len(members),
            "model_counts": forecast.model_counts,
            "n_members_total_in_api": forecast.member_count,
        },
        "observations": {
            "source": "Aviation Weather Center METAR JSON (routine only)",
            "observed_max_c": observed_max_c,
            "observed_max_f": c_to_f_rounded(observed_max_c) if observed_max_c is not None else None,
            "latest_obs_utc": observed.latest_obs_utc,
            "latest_temp_c": observed.latest_temp_c,
            "routine_reports": observed.routine_reports,
            "total_reports": observed.total_reports,
            "error": observed_error,
            "note": obs_note,
        },
        "calibration": _calibration_payload(calibration, event.station, _record_data(calibration, event.station), now),
        "distribution": {
            "lead": lead,
            "today_local": today_local,
            "as_of_local": now_local.replace(microsecond=0).isoformat(),
            "n_members": distribution.n_members,
            "mean_c": distribution.mean_c,
            "std_c": distribution.std_c,
            "mean_f": c_to_f_rounded(distribution.mean_c),
            "min_c": ordered_values[0],
            "max_c": ordered_values[-1],
            "q10_c": quantile(0.10),
            "q50_c": quantile(0.50),
            "q90_c": quantile(0.90),
            "unmapped": distribution.unmapped,
            "observed_floor_applied": bool(is_today and observed_max_c is not None),
            "member_values_c_sample": [round(v, 2) for v in values_c[:20]],
        },
        "orderbook_source": book_source,
        "brackets": brackets_payload,
        "summary": {
            "research_candidates": len(candidates),
            "best_side": best_bracket["signal"]["best_side"] if best_bracket else None,
            "best_net_edge": best_bracket["signal"]["best_net_edge"] if best_bracket else None,
            "best_gross_edge": best_bracket["signal"]["best_gross_edge"] if best_bracket else None,
            "best_entry_price": best_bracket["signal"]["best_entry_price"] if best_bracket else None,
            "best_top_size": best_bracket["signal"]["best_top_size"] if best_bracket else None,
            "best_bracket_label": best_bracket["label"] if best_bracket else None,
            "best_market_id": best_bracket["market_id"] if best_bracket else None,
        },
    }


def _record_data(calibration: dict, station: str) -> dict:
    return (calibration.get("stations") or {}).get(station) or {}


def refresh(
    settings: Settings | None = None,
    *,
    cities: tuple[str, ...] | None = None,
    now: datetime | None = None,
    client: HttpClient | None = None,
) -> dict:
    """Fetch live events/forecasts/books and persist one paper snapshot per event."""
    settings = settings or load_settings()
    client = client or HttpClient(timeout=settings.request_timeout)
    now = now or utc_now()
    init_db(settings.db_path)
    result = {
        "fetched_at": iso_z(now),
        "snapshots_saved": 0,
        "events_seen": 0,
        "stations": 0,
        "research_candidates": 0,
        "errors": [],
        "warnings": [],
    }

    city_filter = tuple(c.lower() for c in cities) if cities else settings.cities
    try:
        events = fetch_temperature_events(client, cities=city_filter)
    except Exception as exc:
        result["errors"].append(f"Polymarket discovery failed: {exc}")
        return result
    result["events_seen"] = len(events)
    if not events:
        result["errors"].append("No open highest-temperature events found for configured cities")
        return result

    stations = sorted({event.station for event in events})
    try:
        station_info = fetch_station_info(client, stations)
    except Exception as exc:
        result["errors"].append(f"AWC station info failed: {exc}")
        return result
    calibration = load_calibration(settings.calibration_path)

    candidates: list[dict] = []
    for station in stations:
        info = station_info.get(station)
        if not info or info.get("lat") is None or info.get("lon") is None:
            result["errors"].append(f"{station}: no station coordinates")
            continue
        station_events = [event for event in events if event.station == station]
        try:
            forecast = fetch_ensemble(
                client,
                station,
                float(info["lat"]),
                float(info["lon"]),
                forecast_days=settings.forecast_days,
                now=now,
            )
        except Exception as exc:
            result["errors"].append(f"{station}: ensemble failed: {exc}")
            continue
        try:
            tz = ZoneInfo(forecast.timezone)
        except ZoneInfoNotFoundError:
            tz = timezone.utc
        today_local = local_today(forecast, now)
        last_forecast_date = (
            now.astimezone(tz).date() + timedelta(days=settings.forecast_days - 1)
        ).isoformat()
        station_events = [
            event
            for event in station_events
            if today_local <= event.market_date <= last_forecast_date
            and any(market.accepting_orders for market in event.markets)
        ]
        if not station_events:
            continue
        observed_error: str | None = None
        try:
            raw_metar = fetch_metar_awc(client, station, settings.metar_hours)
            observed = summarize_awc_metar(raw_metar, forecast.timezone)
        except Exception as exc:
            observed = ObservedSummary()
            observed_error = str(exc)
            result["warnings"].append(f"{station}: METAR failed: {exc}")
        result["stations"] += 1
        for event in station_events:
            candidates.append(
                {
                    "event": event,
                    "forecast": forecast,
                    "observed": observed,
                    "observed_error": observed_error,
                }
            )

    if not candidates:
        result["errors"].append("No events left after local-date filtering")
        return result

    all_events = [candidate["event"] for candidate in candidates]
    books = {}
    book_source = "CLOB batch order books"
    try:
        books = fetch_order_books(client, all_token_ids(all_events))
    except Exception as exc:
        result["warnings"].append(f"CLOB batch books failed; using Gamma YES quotes only: {exc}")
        book_source = "Gamma fallback (YES top-of-book only)"
    attach_order_books(all_events, books)

    for candidate in candidates:
        event = candidate["event"]
        try:
            payload = _build_payload(
                event=event,
                forecast=candidate["forecast"],
                observed=candidate["observed"],
                observed_error=candidate["observed_error"],
                calibration=calibration,
                now=now,
                settings=settings,
                book_source=book_source,
            )
            insert_snapshot(settings.db_path, payload)
            result["snapshots_saved"] += 1
            result["research_candidates"] += payload["summary"]["research_candidates"]
        except Exception as exc:
            result["errors"].append(f"{event.slug}: {exc}")
    result["snapshots"] = result["snapshots_saved"]
    return result


def resolve(
    settings: Settings | None = None,
    *,
    now: datetime | None = None,
    client: HttpClient | None = None,
    limit: int = 80,
) -> dict:
    """Record official Polymarket resolutions for snapshots we already journaled."""
    settings = settings or load_settings()
    client = client or HttpClient(timeout=settings.request_timeout)
    now = now or utc_now()
    init_db(settings.db_path)
    result = {"checked": 0, "resolved": 0, "errors": []}
    for row in list_unresolved_slugs(settings.db_path)[:limit]:
        slug = row["event_slug"]
        try:
            tz = ZoneInfo(row.get("local_timezone") or "UTC")
        except ZoneInfoNotFoundError:
            tz = timezone.utc
        if now.astimezone(tz).date().isoformat() <= row["market_date"]:
            continue
        result["checked"] += 1
        try:
            batch = client.get_json(GAMMA_EVENTS_URL, params={"slug": slug})
            if not batch:
                continue
            raw = batch[0]
            is_closed = bool(raw.get("closed"))
            if not is_closed:
                # Some markets close individually before the event flag flips.
                markets = raw.get("markets") or []
                is_closed = bool(markets) and all(bool(m.get("closed")) for m in markets)
            if not is_closed:
                continue
            winner_id: str | None = None
            winner_bracket: str | None = None
            outcomes: dict[str, int] = {}
            from .polymarket import _json_field

            for raw_market in raw.get("markets") or []:
                market_id = str(raw_market.get("id"))
                prices = _json_field(raw_market.get("outcomePrices"), [])
                outcomes_list = _json_field(raw_market.get("outcomes"), ["Yes", "No"])
                yes_price = None
                if isinstance(prices, list) and isinstance(outcomes_list, list) and "Yes" in outcomes_list:
                    idx = outcomes_list.index("Yes")
                    if idx < len(prices):
                        try:
                            yes_price = float(prices[idx])
                        except (TypeError, ValueError):
                            yes_price = None
                if yes_price is not None and yes_price >= 0.99:
                    winner_id = market_id
                    winner_bracket = raw_market.get("groupItemTitle") or raw_market.get("question")
                outcomes[market_id] = 1 if (yes_price is not None and yes_price >= 0.99) else 0
            if winner_id is None:
                result["errors"].append(f"{slug}: closed but no winning market found")
                continue
            upsert_resolution(
                settings.db_path,
                event_slug=slug,
                resolved_at=iso_z(now),
                winning_market_id=winner_id,
                winning_bracket=winner_bracket,
                outcomes=outcomes,
            )
            result["resolved"] += 1
        except Exception as exc:
            result["errors"].append(f"{slug}: {exc}")
    return result


def score(settings: Settings | None = None) -> dict:
    """Brier-score the first available snapshot per resolved event.

    Cohort rule:
      * day_ahead: latest snapshot taken before local midnight of market date;
      * intraday: otherwise the earliest snapshot taken on/after that midnight.
    Only one snapshot per event is scored to avoid pseudo-replication.
    """
    settings = settings or load_settings()
    init_db(settings.db_path)
    resolutions = get_resolutions(settings.db_path)
    rows: list[dict] = []
    for slug, resolution in resolutions.items():
        snapshots = get_snapshots_for_event(settings.db_path, slug)
        if not snapshots:
            continue
        first_payload = snapshots[0]
        event = first_payload["event"]
        try:
            tz = ZoneInfo(event.get("timezone") or "UTC")
        except ZoneInfoNotFoundError:
            tz = timezone.utc
        market_date = date.fromisoformat(event["market_date"])
        midnight_local = datetime.combine(market_date, time(0, 0), tzinfo=tz)
        midnight_utc = midnight_local.astimezone(timezone.utc)
        day_ahead = [
            payload
            for payload in snapshots
            if parse_iso(payload["fetched_at"]) < midnight_utc
        ]
        if day_ahead:
            chosen = max(day_ahead, key=lambda payload: payload["fetched_at"])
            cohort = "day_ahead"
        else:
            intraday = [
                payload
                for payload in snapshots
                if parse_iso(payload["fetched_at"]) >= midnight_utc
            ]
            if not intraday:
                continue
            chosen = intraday[0]
            cohort = "intraday"
        winning_id = resolution.get("winning_market_id")
        if not winning_id:
            continue
        try:
            scored = score_snapshot(chosen, winning_id)
        except ValueError as exc:
            log.warning("Cannot score %s: %s", slug, exc)
            continue
        rows.append(
            {
                "event_slug": slug,
                "city_name": event["city_name"],
                "station": event["station"],
                "market_date": event["market_date"],
                "cohort": cohort,
                "fetched_at": chosen["fetched_at"],
                "winning_bracket": resolution.get("winning_bracket"),
                **scored,
            }
        )

    rows.sort(key=lambda r: (r["market_date"], r["event_slug"]))
    model_briers = [row["model_brier"] for row in rows]
    market_briers = [row["market_brier"] for row in rows if row["market_brier"] is not None]
    n = len(rows)
    summary: dict = {
        "n_resolved": len(resolutions),
        "n_scored": n,
        "n_day_ahead": sum(1 for row in rows if row["cohort"] == "day_ahead"),
        "n_intraday": sum(1 for row in rows if row["cohort"] == "intraday"),
        "model_brier_mean": statistics.fmean(model_briers) if model_briers else None,
        "market_brier_mean": statistics.fmean(market_briers) if market_briers else None,
        "status": (
            "collecting"
            if n < 30
            else "pilot_sample"
            if n < 100
            else "meaningful_pilot"
        ),
        "note": (
            "No statistical claim until at least ~30 resolved events; 100+ is a "
            "minimum pilot, not proof. Day-ahead and intraday cohorts are shown separately."
        ),
    }
    if summary["model_brier_mean"] is not None and summary["market_brier_mean"] is not None:
        summary["delta_vs_market"] = summary["model_brier_mean"] - summary["market_brier_mean"]
    else:
        summary["delta_vs_market"] = None
    return {"summary": summary, "rows": rows}


def housekeeping(
    settings: Settings | None = None,
    *,
    now: datetime | None = None,
    client: HttpClient | None = None,
    limit: int = 80,
) -> dict:
    """One automatic cycle: record official resolutions, then recompute the score.

    Called hourly by the serve scheduler and available as a standalone command
    for cron / Windows Task Scheduler. Every run, including no-op checks, is
    persisted in job_runs so the public page can show that the record is alive.
    """
    settings = settings or load_settings()
    now = now or utc_now()
    client = client or HttpClient(timeout=settings.request_timeout)
    started_at = iso_z(now)
    resolve_result = resolve(settings, now=now, client=client, limit=limit)
    scoring = score(settings)
    finished_at = iso_z(max(utc_now(), now))
    summary = {"resolve": resolve_result, "score": scoring["summary"]}
    record_job_run(
        settings.db_path,
        job="housekeeping",
        started_at=started_at,
        finished_at=finished_at,
        ok=not bool(resolve_result.get("errors")),
        summary=summary,
    )
    return {
        "started_at": started_at,
        "finished_at": finished_at,
        "resolve": resolve_result,
        "score": scoring["summary"],
    }


def compact_journal(
    settings: Settings | None = None,
    *,
    keep_job_runs: int = 200,
) -> dict:
    """Compact a journal for a git-backed static deployment.

    Keeps every unresolved event's earliest snapshot, latest snapshot and the
    latest pre-midnight snapshot (the day-ahead scoring candidate). Once an
    event is resolved, only its selected scoring snapshot is kept. This is the
    same cohort choice used by score(), so compacting does not change Brier
    scores — it only bounds repository growth.
    """
    settings = settings or load_settings()
    init_db(settings.db_path)
    rows = snapshot_index(settings.db_path)
    resolutions = get_resolutions(settings.db_path)
    grouped: dict[str, list[dict]] = {}
    for row in rows:
        grouped.setdefault(row["event_slug"], []).append(row)

    keep_ids: set[int] = set()
    for slug, event_rows in grouped.items():
        event_rows = sorted(
            event_rows,
            key=lambda row: (parse_iso(row["fetched_at"]), int(row["id"])),
        )
        if slug in resolutions:
            timezone_name = event_rows[0].get("local_timezone") or "UTC"
            try:
                tz = ZoneInfo(timezone_name)
            except ZoneInfoNotFoundError:
                tz = timezone.utc
            market_date = date.fromisoformat(event_rows[0]["market_date"])
            midnight_utc = datetime.combine(
                market_date, time(0, 0), tzinfo=tz
            ).astimezone(timezone.utc)
            day_ahead = [
                row
                for row in event_rows
                if parse_iso(row["fetched_at"]) < midnight_utc
            ]
            chosen = (
                max(day_ahead, key=lambda row: (parse_iso(row["fetched_at"]), int(row["id"])))
                if day_ahead
                else min(
                    event_rows,
                    key=lambda row: (parse_iso(row["fetched_at"]), int(row["id"])),
                )
            )
            keep_ids.add(int(chosen["id"]))
            continue

        keep_ids.add(int(event_rows[0]["id"]))
        keep_ids.add(int(event_rows[-1]["id"]))
        timezone_name = event_rows[0].get("local_timezone") or "UTC"
        try:
            tz = ZoneInfo(timezone_name)
        except ZoneInfoNotFoundError:
            tz = timezone.utc
        market_date = date.fromisoformat(event_rows[0]["market_date"])
        midnight_utc = datetime.combine(market_date, time(0, 0), tzinfo=tz).astimezone(timezone.utc)
        before_midnight = [
            row
            for row in event_rows
            if parse_iso(row["fetched_at"]) < midnight_utc
        ]
        if before_midnight:
            chosen = max(
                before_midnight,
                key=lambda row: (parse_iso(row["fetched_at"]), int(row["id"])),
            )
            keep_ids.add(int(chosen["id"]))

    to_delete = [int(row["id"]) for row in rows if int(row["id"]) not in keep_ids]
    deleted = delete_snapshots(settings.db_path, to_delete)
    removed_runs = prune_job_runs(settings.db_path, keep=keep_job_runs)
    compact_database_file(settings.db_path)
    return {
        "snapshots_before": len(rows),
        "snapshots_after": len(keep_ids),
        "snapshots_deleted": deleted,
        "job_runs_deleted": removed_runs,
        "db_bytes": settings.db_path.stat().st_size,
    }
