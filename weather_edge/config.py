"""Runtime configuration. Everything can be overridden with environment variables."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _env_path(name: str, default: Path) -> Path:
    raw = os.environ.get(name)
    return Path(raw).expanduser() if raw else default


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    return float(raw) if raw else default


@dataclass(frozen=True)
class Settings:
    db_path: Path
    calibration_path: Path
    cities: tuple[str, ...]
    forecast_days: int = 4
    refresh_minutes: int = 30
    resolve_minutes: int = 60
    request_timeout: float = 35.0
    metar_hours: int = 30

    # First-pass filter thresholds from the PM-11 case study. These are
    # unvalidated heuristics, NOT a recommendation to trade.
    min_edge: float = 0.25
    min_std_no_c: float = 0.8
    no_price_min: float = 0.20
    no_price_max: float = 0.75
    # Extra execution-realism guard added by this MVP (not from PM-11):
    # dust-sized top-of-book quotes are not useful research candidates.
    min_top_size: float = 20.0

    @property
    def data_dir(self) -> Path:
        return self.db_path.parent


def load_settings() -> Settings:
    cities_raw = os.environ.get(
        "WEATHER_EDGE_CITIES", "nyc,chicago,miami,austin,dallas,los-angeles"
    )
    cities = tuple(c.strip().lower() for c in cities_raw.split(",") if c.strip())
    return Settings(
        db_path=_env_path(
            "WEATHER_EDGE_DB", PROJECT_ROOT / "data" / "weather_edge.sqlite3"
        ),
        calibration_path=_env_path(
            "WEATHER_EDGE_CALIBRATION", PROJECT_ROOT / "data" / "calibration.json"
        ),
        cities=cities,
        forecast_days=int(os.environ.get("WEATHER_EDGE_FORECAST_DAYS", "4")),
        refresh_minutes=int(os.environ.get("WEATHER_EDGE_REFRESH_MINUTES", "30")),
        resolve_minutes=int(os.environ.get("WEATHER_EDGE_RESOLVE_MINUTES", "60")),
        request_timeout=float(os.environ.get("WEATHER_EDGE_REQUEST_TIMEOUT", "35")),
        metar_hours=int(os.environ.get("WEATHER_EDGE_METAR_HOURS", "30")),
        min_edge=_env_float("WEATHER_EDGE_MIN_EDGE", 0.25),
        min_std_no_c=_env_float("WEATHER_EDGE_MIN_STD_NO_C", 0.8),
        no_price_min=_env_float("WEATHER_EDGE_NO_PRICE_MIN", 0.20),
        no_price_max=_env_float("WEATHER_EDGE_NO_PRICE_MAX", 0.75),
        min_top_size=_env_float("WEATHER_EDGE_MIN_TOP_SIZE", 20.0),
    )
