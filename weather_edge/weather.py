"""Open-Meteo ensemble fetching and member-level daily maxima."""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .http_client import HttpClient
from .utils import iso_z, safe_float, utc_now

log = logging.getLogger(__name__)

ENSEMBLE_URL = "https://ensemble-api.open-meteo.com/v1/ensemble"

# This MVP uses four of the families referenced by PM-11. Open-Meteo currently
# returns 31 GFS + 51 ECMWF + 40 ICON members + one deterministic GEM member.
ENSEMBLE_MODELS = "gfs_seamless,ecmwf_ifs025,icon_seamless,gem_seamless"

# ensemble suffix -> (calibration family key, display name)
_FAMILIES = (
    ("ncep_gefs_seamless", "gfs_seamless", "GFS"),
    ("ecmwf_ifs025_ensemble", "ecmwf_ifs025", "ECMWF"),
    ("icon_seamless_eps", "icon_seamless", "ICON"),
    ("gem_seamless", "gem_seamless", "GEM"),
)

_MEMBER_PREFIX_RE = re.compile(r"^member\d+_")


@dataclass
class EnsembleForecast:
    station: str
    fetched_at: str
    timezone: str
    timezone_abbreviation: str
    grid_latitude: float | None
    grid_longitude: float | None
    grid_elevation_m: float | None
    times: list[str]
    members: dict[str, list[float | None]]
    family_of: dict[str, str]
    display_family: dict[str, str]
    model_counts: dict[str, int]

    @property
    def member_count(self) -> int:
        return len(self.members)


@dataclass
class MemberDaily:
    key: str
    family: str
    display_family: str
    bias_c: float
    value_c: float
    forecast_max_c: float | None
    used_observation_floor: bool


def family_for_key(hourly_key: str) -> tuple[str, str] | None:
    """Return (calibration family key, display name) for an hourly column."""
    if not hourly_key.startswith("temperature_2m_"):
        return None
    tail = _MEMBER_PREFIX_RE.sub("", hourly_key[len("temperature_2m_") :])
    for suffix, family, display in _FAMILIES:
        if tail == suffix:
            return family, display
    return None


def fetch_ensemble(
    client: HttpClient,
    station: str,
    latitude: float,
    longitude: float,
    forecast_days: int = 4,
    now: datetime | None = None,
) -> EnsembleForecast:
    payload = client.get_json(
        ENSEMBLE_URL,
        params={
            "latitude": latitude,
            "longitude": longitude,
            "hourly": "temperature_2m",
            "models": ENSEMBLE_MODELS,
            "timezone": "auto",
            "forecast_days": forecast_days,
            "temperature_unit": "celsius",
        },
    )
    hourly = payload.get("hourly") or {}
    times = hourly.get("time") or []
    if not times:
        raise ValueError(f"Open-Meteo returned no hourly time axis for {station}")

    members: dict[str, list[float | None]] = {}
    family_of: dict[str, str] = {}
    display_family: dict[str, str] = {}
    model_counts: dict[str, int] = {}
    for key, values in hourly.items():
        if key == "time":
            continue
        resolved = family_for_key(key)
        if resolved is None or not isinstance(values, list):
            continue
        family, display = resolved
        members[key] = [safe_float(v) for v in values]
        family_of[key] = family
        display_family[key] = display
        model_counts[display] = model_counts.get(display, 0) + 1
    if not members:
        raise ValueError(f"Open-Meteo returned no recognised ensemble members for {station}")

    or_tz = payload.get("timezone") or "UTC"
    try:
        ZoneInfo(or_tz)
    except ZoneInfoNotFoundError:
        or_tz = "UTC"

    return EnsembleForecast(
        station=station,
        fetched_at=iso_z(now or utc_now()),
        timezone=or_tz,
        timezone_abbreviation=payload.get("timezone_abbreviation") or "",
        grid_latitude=safe_float(payload.get("latitude")),
        grid_longitude=safe_float(payload.get("longitude")),
        grid_elevation_m=safe_float(payload.get("elevation")),
        times=times,
        members=members,
        family_of=family_of,
        display_family=display_family,
        model_counts=dict(sorted(model_counts.items(), key=lambda kv: -kv[1])),
    )


def local_today(forecast: EnsembleForecast, now_utc: datetime) -> str:
    return now_utc.astimezone(ZoneInfo(forecast.timezone)).date().isoformat()


def member_daily_maxima(
    forecast: EnsembleForecast,
    market_date: str,
    now_utc: datetime,
    observed_max_c: float | None = None,
    bias_c_by_family: dict[str, float] | None = None,
) -> list[MemberDaily]:
    """Compute one daily maximum per ensemble member, with intraday floor.

    - For a future local date: max of all hourly forecasts on that date + bias.
    - For today (intraday): max(observed routine-METAR max so far,
      max of remaining hourly forecasts + bias). The observation is already a
      hard floor no matter what the models predict for the rest of the day.
    - Past dates return an empty list.
    """
    tz = ZoneInfo(forecast.timezone)
    now_local = now_utc.astimezone(tz)
    today = now_local.date().isoformat()
    if market_date < today:
        return []
    bias_c_by_family = bias_c_by_family or {}
    is_intraday = market_date == today and observed_max_c is not None
    cutoff = now_local.strftime("%Y-%m-%dT%H:%M")
    results: list[MemberDaily] = []

    for key, raw_values in forecast.members.items():
        family = forecast.family_of[key]
        display = forecast.display_family[key]
        bias = float(bias_c_by_family.get(family, 0.0))
        values_on_date = [
            value
            for timestamp, value in zip(forecast.times, raw_values)
            if value is not None and timestamp[:10] == market_date
        ]

        if is_intraday:
            future_values = [
                value
                for timestamp, value in zip(forecast.times, raw_values)
                if value is not None
                and timestamp[:10] == market_date
                and timestamp > cutoff
            ]
            remaining = max(future_values) if future_values else None
            adjusted_remaining = remaining + bias if remaining is not None else None
            if adjusted_remaining is None:
                value_c = float(observed_max_c)
            else:
                value_c = max(float(observed_max_c), adjusted_remaining)
            results.append(
                MemberDaily(
                    key=key,
                    family=family,
                    display_family=display,
                    bias_c=bias,
                    value_c=value_c,
                    forecast_max_c=remaining,
                    used_observation_floor=True,
                )
            )
            continue

        if not values_on_date:
            continue
        adjusted = [value + bias for value in values_on_date]
        results.append(
            MemberDaily(
                key=key,
                family=family,
                display_family=display,
                bias_c=bias,
                value_c=max(adjusted),
                forecast_max_c=max(values_on_date),
                used_observation_floor=False,
            )
        )
    return results

