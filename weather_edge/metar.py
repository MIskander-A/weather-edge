"""Routine METAR parsing exactly around the PM-11 temperature rules.

Resolution rules (from the actual Polymarket event description, inspected
2026-12-25):
  * only routine observations count; SPECI reports are excluded;
  * prefer the hourly temperature remark TssTTT where sign=0/1 and three
    digits are tenths °C; otherwise fall back to the whole-°C TT/DD body;
  * convert °C to °F and round to the nearest whole °F, with exact .5 up;
  * assign the observation to a local calendar date using station local time.
"""

from __future__ import annotations

import csv
import io
import logging
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .http_client import HttpClient
from .utils import iso_z, safe_float

log = logging.getLogger(__name__)

AWC_METAR_URL = "https://aviationweather.gov/api/data/metar"
AWC_STATION_URL = "https://aviationweather.gov/api/data/stationinfo"
IEM_ASOS_URL = "https://mesonet.agron.iastate.edu/cgi-bin/request/asos.py"

_T_REMARK = re.compile(r"(?:^|\s)T([01])(\d{3})([01]\d{3})(?=\s|$)")
_BODY_TEMP = re.compile(r"(?:^|\s)(M?\d{2})/(M?\d{2})(?=\s|$)")


@dataclass
class ObservedSummary:
    maxima_c_by_date: dict[str, float] = field(default_factory=dict)
    latest_obs_utc: str | None = None
    latest_temp_c: float | None = None
    routine_reports: int = 0
    total_reports: int = 0


def parse_metar_temperature_c(raw: str) -> float | None:
    """Return the qualifying routine-METAR temperature in °C, or None."""
    if not raw:
        return None
    text = raw.strip().replace("\n", " ")
    match = _T_REMARK.search(text)
    if match:
        sign = -1.0 if match.group(1) == "1" else 1.0
        return sign * int(match.group(2)) / 10.0
    match = _BODY_TEMP.search(text)
    if match:
        temp = match.group(1)
        sign = -1.0 if temp.startswith("M") else 1.0
        return sign * int(temp.lstrip("M")) * 1.0
    return None


def _to_utc(value: object) -> datetime | None:
    if isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(float(value), tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    if isinstance(value, str) and value:
        text = value.strip()
        try:
            numeric = float(text)
            return datetime.fromtimestamp(numeric, tz=timezone.utc)
        except ValueError:
            pass
        try:
            return datetime.fromisoformat(text.replace("Z", "+00:00")).astimezone(timezone.utc)
        except ValueError:
            return None
    return None


def fetch_station_info(
    client: HttpClient, stations: list[str]
) -> dict[str, dict[str, float | str | None]]:
    """AWC station metadata (coordinates/elevation/name)."""
    if not stations:
        return {}
    raw = client.get_json(
        AWC_STATION_URL, params={"ids": ",".join(stations), "format": "json"}
    )
    if not isinstance(raw, list):
        raise ValueError("Unexpected stationinfo response")
    result: dict[str, dict[str, float | str | None]] = {}
    for item in raw:
        code = item.get("icaoId") or item.get("id")
        if not code:
            continue
        result[str(code)] = {
            "icao": str(code),
            "name": item.get("site") or "",
            "lat": safe_float(item.get("lat")),
            "lon": safe_float(item.get("lon")),
            "elevation_m": safe_float(item.get("elev")),
            "country": item.get("country"),
        }
    return result


def fetch_metar_awc(client: HttpClient, station: str, hours: int = 30) -> list[dict]:
    raw = client.get_json(
        AWC_METAR_URL,
        params={"ids": station, "format": "json", "hours": hours},
    )
    if raw in (None, ""):
        return []
    if not isinstance(raw, list):
        raise ValueError("Unexpected AWC METAR response")
    return raw


def summarize_awc_metar(raw_reports: list[dict], tz_name: str) -> ObservedSummary:
    """Apply the routine-only rules and return local-date max temperature in °C."""
    try:
        tz = ZoneInfo(tz_name)
    except ZoneInfoNotFoundError:
        tz = timezone.utc
    summary = ObservedSummary()
    latest_obs: datetime | None = None
    for item in raw_reports or []:
        summary.total_reports += 1
        raw = item.get("rawOb") or item.get("metar") or ""
        is_speci = str(item.get("metarType") or "").upper() == "SPECI" or raw.lstrip().startswith("SPECI")
        if is_speci:
            continue
        temp_c = parse_metar_temperature_c(raw)
        if temp_c is None:
            # If raw text is unavailable, use AWC's numeric temp only as a last
            # resort; record it like any other routine observation.
            temp_c = safe_float(item.get("temp"))
        if temp_c is None:
            continue
        obs_dt = _to_utc(item.get("obsTime"))
        if obs_dt is None:
            obs_dt = _to_utc(item.get("reportTime"))
        if obs_dt is None:
            continue
        local_date = obs_dt.astimezone(tz).date().isoformat()
        previous = summary.maxima_c_by_date.get(local_date)
        if previous is None or temp_c > previous:
            summary.maxima_c_by_date[local_date] = temp_c
        summary.routine_reports += 1
        if latest_obs is None or obs_dt > latest_obs:
            latest_obs = obs_dt
            summary.latest_temp_c = temp_c
    if latest_obs is not None:
        summary.latest_obs_utc = iso_z(latest_obs)
    return summary


def iem_station_code(station: str) -> str:
    # IEM's ASOS archive uses FAA/IATA 3-letter identifiers (e.g. LGA for KLGA).
    if len(station) == 4 and station.startswith("K") and station[1:].isalpha():
        return station[1:]
    return station


def fetch_iem_routine_metar(
    client: HttpClient,
    station: str,
    start_date: str,
    end_date_inclusive: str,
    tz_name: str,
) -> str:
    """Fetch routine ASOS/METAR history from Iowa Environmental Mesonet.

    IEM's date range behaves as [start, end), so the caller supplies the local
    station timezone explicitly and we add one day to the inclusive end date.
    """
    start = date.fromisoformat(start_date)
    end = date.fromisoformat(end_date_inclusive) + timedelta(days=1)
    return client.get_text(
        IEM_ASOS_URL,
        params={
            "station": iem_station_code(station),
            "data": "metar",
            "year1": start.year,
            "month1": start.month,
            "day1": start.day,
            "year2": end.year,
            "month2": end.month,
            "day2": end.day,
            "tz": tz_name,
            "format": "onlycomma",
            "latlon": "no",
            "missing": "empty",
            "trace": "empty",
            "direct": "no",
            "report_type": "3",  # routine METAR only; SPECI is excluded
        },
    )


def parse_iem_routine_maxima(csv_text: str) -> dict[str, float]:
    """Parse IEM METAR CSV and return local-date -> maximum qualifying °C."""
    maxima: dict[str, float] = {}
    reader = csv.DictReader(io.StringIO(csv_text))
    for row in reader:
        raw = (row.get("metar") or "").strip()
        if not raw or raw.startswith("SPECI"):
            continue
        local_date = (row.get("valid") or "")[:10]
        if len(local_date) != 10:
            continue
        temp_c = parse_metar_temperature_c(raw)
        if temp_c is None:
            continue
        previous = maxima.get(local_date)
        if previous is None or temp_c > previous:
            maxima[local_date] = temp_c
    return maxima

