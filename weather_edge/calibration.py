"""Preliminary station bias estimates from archived forecasts vs METAR.

This is deliberately modest: it estimates an additive °C offset for each model
family from up to 30 recent complete local days. It is NOT a full leak-free
hindcast study and must be revalidated walk-forward before it is sold as edge.
"""

from __future__ import annotations

import json
import logging
import statistics
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from .http_client import HttpClient
from .metar import (
    fetch_iem_routine_metar,
    parse_iem_routine_maxima,
)
from .utils import iso_z, utc_now

log = logging.getLogger(__name__)

HISTORICAL_FORECAST_URL = "https://historical-forecast-api.open-meteo.com/v1/forecast"
FORECAST_URL = "https://api.open-meteo.com/v1/forecast"
CALIBRATION_MODELS = (
    "gfs_seamless",
    "ecmwf_ifs025",
    "icon_seamless",
    "gem_seamless",
)


def resolve_timezone(client: HttpClient, latitude: float, longitude: float) -> str:
    payload = client.get_json(
        FORECAST_URL,
        params={
            "latitude": latitude,
            "longitude": longitude,
            "timezone": "auto",
            "forecast_days": 1,
            "hourly": "temperature_2m",
        },
    )
    tz = payload.get("timezone") or "UTC"
    try:
        ZoneInfo(tz)
    except Exception:
        tz = "UTC"
    return tz


def _historical_daily_maxima(payload: dict) -> dict[str, dict[str, float]]:
    hourly = payload.get("hourly") or {}
    times = hourly.get("time") or []
    result: dict[str, dict[str, float]] = {model: {} for model in CALIBRATION_MODELS}
    for model in CALIBRATION_MODELS:
        key = f"temperature_2m_{model}"
        values = hourly.get(key)
        if not isinstance(values, list):
            continue
        by_date: dict[str, list[float]] = {}
        for timestamp, value in zip(times, values):
            if isinstance(value, (int, float)):
                by_date.setdefault(timestamp[:10], []).append(float(value))
        result[model] = {day: max(vals) for day, vals in by_date.items() if vals}
    return result


def fit_station_bias(
    client: HttpClient,
    *,
    station: str,
    latitude: float,
    longitude: float,
    timezone_name: str,
    end_date_local: str,
    days: int = 30,
) -> dict:
    """Fit additive station bias per model family using recent complete days."""
    end = date.fromisoformat(end_date_local)
    start = end - timedelta(days=days - 1)
    payload = client.get_json(
        HISTORICAL_FORECAST_URL,
        params={
            "latitude": latitude,
            "longitude": longitude,
            "start_date": start.isoformat(),
            "end_date": end.isoformat(),
            "hourly": "temperature_2m",
            "models": ",".join(CALIBRATION_MODELS),
            "timezone": timezone_name,
            "temperature_unit": "celsius",
        },
    )
    model_maxima = _historical_daily_maxima(payload)
    csv_text = fetch_iem_routine_metar(
        client,
        station,
        start.isoformat(),
        end.isoformat(),
        timezone_name,
    )
    observed = parse_iem_routine_maxima(csv_text)

    families: dict[str, dict] = {}
    all_bias_values: list[float] = []
    for model in CALIBRATION_MODELS:
        pairs: list[tuple[float, float]] = []
        for offset in range(days):
            day = (start + timedelta(days=offset)).isoformat()
            obs_c = observed.get(day)
            pred_c = model_maxima.get(model, {}).get(day)
            if obs_c is not None and pred_c is not None:
                pairs.append((obs_c, pred_c))
        if not pairs:
            families[model] = {
                "bias_c": 0.0,
                "mae_c": None,
                "n_days": 0,
            }
            continue
        biases = [obs - pred for obs, pred in pairs]
        bias_c = statistics.fmean(biases)
        mae_c = statistics.fmean(
            abs(obs - (pred + bias_c)) for obs, pred in pairs
        )
        all_bias_values.extend(biases)
        families[model] = {
            "bias_c": round(bias_c, 3),
            "mae_c": round(mae_c, 3),
            "n_days": len(pairs),
        }
    default_bias = round(statistics.fmean(all_bias_values), 3) if all_bias_values else 0.0
    return {
        "station": station,
        "timezone": timezone_name,
        "requested_days": days,
        "window_start": start.isoformat(),
        "window_end": end.isoformat(),
        "n_days_observed": len([d for d in observed if start.isoformat() <= d <= end.isoformat()]),
        "families": families,
        "default_bias_c": default_bias,
        "method": (
            "mean(observed routine-METAR local daily max °C − archived Open-Meteo "
            "model local daily max °C) over recent complete days; preliminary"
        ),
        "point_in_time_validated": False,
    }


def fit_all(
    client: HttpClient,
    station_info: dict[str, dict],
    *,
    timezone_names: dict[str, str] | None = None,
    days: int = 30,
    now_utc: datetime | None = None,
) -> dict:
    now = now_utc or utc_now()
    timezone_names = timezone_names or {}
    stations: dict[str, dict] = {}
    for station, info in station_info.items():
        lat, lon = info.get("lat"), info.get("lon")
        if lat is None or lon is None:
            log.warning("Skipping calibration for %s: missing coordinates", station)
            continue
        tz_name = timezone_names.get(station) or resolve_timezone(client, float(lat), float(lon))
        yesterday_local = (now.astimezone(ZoneInfo(tz_name)).date() - timedelta(days=1)).isoformat()
        try:
            record = fit_station_bias(
                client,
                station=station,
                latitude=float(lat),
                longitude=float(lon),
                timezone_name=tz_name,
                end_date_local=yesterday_local,
                days=days,
            )
            stations[station] = record
            log.info("Calibrated %s: %s", station, record["default_bias_c"])
        except Exception as exc:  # one station should not kill the others
            log.exception("Calibration failed for %s: %s", station, exc)
    return {
        "version": 1,
        "generated_at": iso_z(now),
        "method": (
            "Preliminary station offsets: archived Open-Meteo historical forecasts "
            "minus IEM routine ASOS/METAR daily maxima. Not walk-forward validated."
        ),
        "point_in_time_validated": False,
        "stations": stations,
    }


def save_calibration(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def load_calibration(path: Path) -> dict:
    if not path.exists():
        return {"version": 0, "generated_at": None, "stations": {}}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        log.warning("Cannot read calibration %s: %s", path, exc)
        return {"version": 0, "generated_at": None, "stations": {}}


def biases_for_station(calibration: dict, station: str) -> tuple[dict[str, float], dict | None]:
    record = (calibration.get("stations") or {}).get(station)
    if not record:
        return {}, None
    biases = {
        family: float(details.get("bias_c", 0.0))
        for family, details in (record.get("families") or {}).items()
    }
    return biases, record

