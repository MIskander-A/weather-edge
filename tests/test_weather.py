import unittest
from datetime import datetime, timezone

from weather_edge.weather import (
    ENSEMBLE_MODELS,
    EnsembleForecast,
    family_for_key,
    local_today,
    member_daily_maxima,
)


def make_forecast():
    times = [
        "2026-12-25T06:00", "2026-12-25T07:00", "2026-12-25T08:00",
        "2026-12-25T09:00", "2026-12-26T06:00", "2026-12-26T07:00",
        "2026-12-26T08:00", "2026-12-26T09:00",
    ]
    members = {
        "temperature_2m_member01_ncep_gefs_seamless": [15.0, 14.0, 9.0, 12.0, 5.0, 6.0, 8.0, 7.0],
        "temperature_2m_member02_ncep_gefs_seamless": [15.0, 14.0, 8.0, 8.5, 4.0, 5.0, 5.5, 5.0],
    }
    return EnsembleForecast(
        station="KLGA",
        fetched_at="2026-12-25T12:00:00Z",
        timezone="America/New_York",
        timezone_abbreviation="EST",
        grid_latitude=40.75,
        grid_longitude=-73.75,
        grid_elevation_m=1.0,
        times=times,
        members=members,
        family_of={key: "gfs_seamless" for key in members},
        display_family={key: "GFS" for key in members},
        model_counts={"GFS": 2},
    )


class EnsembleTests(unittest.TestCase):
    def test_family_mapping(self):
        self.assertEqual(family_for_key("temperature_2m_ncep_gefs_seamless"), ("gfs_seamless", "GFS"))
        self.assertEqual(
            family_for_key("temperature_2m_member01_ecmwf_ifs025_ensemble"),
            ("ecmwf_ifs025", "ECMWF"),
        )
        self.assertEqual(
            family_for_key("temperature_2m_member12_icon_seamless_eps"),
            ("icon_seamless", "ICON"),
        )
        self.assertEqual(family_for_key("temperature_2m_gem_seamless"), ("gem_seamless", "GEM"))
        self.assertIsNone(family_for_key("temperature_2m_other_model"))
        self.assertIn("gfs_seamless", ENSEMBLE_MODELS)

    def test_intraday_uses_observation_floor_and_remaining_hours_only(self):
        forecast = make_forecast()
        now = datetime(2026, 12, 25, 12, 0, tzinfo=timezone.utc)  # 07:00 EST
        self.assertEqual(local_today(forecast, now), "2026-12-25")
        members = member_daily_maxima(
            forecast, "2026-12-25", now, observed_max_c=10.0,
            bias_c_by_family={"gfs_seamless": 1.0},
        )
        # member01: max(observed 10.0, remaining max 12.0 + bias 1.0) = 13.0
        # member02: max(10.0, 8.5 + 1.0) = 10.0; past 15.0 is NOT used.
        self.assertEqual([m.value_c for m in members], [13.0, 10.0])
        self.assertTrue(all(m.used_observation_floor for m in members))
        self.assertEqual(members[0].forecast_max_c, 12.0)

    def test_future_day_uses_all_hours_plus_bias(self):
        forecast = make_forecast()
        now = datetime(2026, 12, 25, 12, 0, tzinfo=timezone.utc)
        members = member_daily_maxima(
            forecast, "2026-12-26", now, observed_max_c=10.0,
            bias_c_by_family={"gfs_seamless": 1.0},
        )
        self.assertEqual([m.value_c for m in members], [9.0, 6.5])
        self.assertFalse(any(m.used_observation_floor for m in members))

    def test_past_day_is_empty(self):
        forecast = make_forecast()
        now = datetime(2026, 12, 25, 12, 0, tzinfo=timezone.utc)
        self.assertEqual(member_daily_maxima(forecast, "2026-12-24", now), [])


if __name__ == "__main__":
    unittest.main()

