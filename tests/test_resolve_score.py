import unittest
from datetime import datetime, timezone
from pathlib import Path

from weather_edge.config import Settings
from weather_edge.service import housekeeping, resolve, score
from weather_edge.storage import (
    get_latest_job_run,
    get_recent_job_runs,
    init_db,
    insert_snapshot,
    snapshot_stats,
)

_TEST_DIR = Path(__file__).resolve().parent


def minimal_payload():
    return {
        "fetched_at": "2026-12-25T12:00:00Z",
        "event": {
            "slug": "highest-temperature-in-nyc-on-december-26-2026",
            "title": "Highest temperature in NYC on December 26?",
            "city_name": "New York City",
            "station": "KLGA",
            "market_date": "2026-12-26",
            "timezone": "America/New_York",
        },
        "distribution": {"lead": "day_ahead"},
        "brackets": [
            {
                "market_id": "a", "model_probability": 0.7,
                "market": {"mid_yes": 0.5},
            },
            {
                "market_id": "b", "model_probability": 0.3,
                "market": {"mid_yes": 0.5},
            },
        ],
    }


class FakeClient:
    def __init__(self, raw_event):
        self.raw_event = raw_event
        self.calls = []

    def get_json(self, url, params=None, **kwargs):
        self.calls.append((url, params))
        return [self.raw_event]


def resolved_event():
    return {
        "closed": True,
        "markets": [
            {
                "id": "a", "closed": True, "outcomes": '["Yes", "No"]',
                "outcomePrices": '["1", "0"]', "groupItemTitle": "44°F to 45°F",
            },
            {
                "id": "b", "closed": True, "outcomes": '["Yes", "No"]',
                "outcomePrices": '["0", "1"]', "groupItemTitle": "46°F or higher",
            },
        ],
    }


class ResolveAndScoreTests(unittest.TestCase):
    def setUp(self):
        self.db = _TEST_DIR / ".test_resolve.sqlite3"
        for suffix in ("", "-wal", "-shm"):
            Path(str(self.db) + suffix).unlink(missing_ok=True)
        self.settings = Settings(
            db_path=self.db,
            calibration_path=_TEST_DIR / ".test_missing_calibration.json",
            cities=("nyc",),
        )
        init_db(self.db)
        insert_snapshot(self.db, minimal_payload())

    def tearDown(self):
        for suffix in ("", "-wal", "-shm"):
            Path(str(self.db) + suffix).unlink(missing_ok=True)

    def test_does_not_resolve_before_local_next_day(self):
        client = FakeClient(resolved_event())
        now = datetime(2026, 12, 26, 2, 0, tzinfo=timezone.utc)  # Dec 25 21:00 EST
        result = resolve(self.settings, now=now, client=client)
        self.assertEqual(result["checked"], 0)
        self.assertEqual(snapshot_stats(self.db)["resolved"], 0)
        self.assertEqual(client.calls, [])

    def test_resolve_then_score_day_ahead_cohort(self):
        client = FakeClient(resolved_event())
        now = datetime(2026, 12, 27, 14, 0, tzinfo=timezone.utc)
        result = resolve(self.settings, now=now, client=client)
        self.assertEqual(result["resolved"], 1)
        self.assertEqual(result["errors"], [])
        self.assertEqual(snapshot_stats(self.db)["resolved"], 1)
        scoring = score(self.settings)
        self.assertEqual(scoring["summary"]["n_scored"], 1)
        self.assertEqual(scoring["summary"]["n_day_ahead"], 1)
        self.assertEqual(scoring["summary"]["status"], "collecting")
        row = scoring["rows"][0]
        self.assertEqual(row["winning_bracket"], "44°F to 45°F")
        self.assertAlmostEqual(row["model_brier"], 0.18)
        self.assertAlmostEqual(row["market_brier"], 0.5)
        self.assertAlmostEqual(scoring["summary"]["delta_vs_market"], -0.32)

    def test_not_closed_is_ignored(self):
        raw = resolved_event()
        raw["closed"] = False
        raw["markets"][0]["closed"] = False
        raw["markets"][1]["closed"] = False
        client = FakeClient(raw)
        now = datetime(2026, 12, 27, 14, 0, tzinfo=timezone.utc)
        result = resolve(self.settings, now=now, client=client)
        self.assertEqual(result["checked"], 1)
        self.assertEqual(result["resolved"], 0)
        self.assertEqual(snapshot_stats(self.db)["resolved"], 0)

    def test_housekeeping_records_run_and_scores(self):
        client = FakeClient(resolved_event())
        now = datetime(2026, 12, 27, 14, 0, tzinfo=timezone.utc)
        result = housekeeping(self.settings, now=now, client=client)
        self.assertEqual(result["resolve"]["checked"], 1)
        self.assertEqual(result["resolve"]["resolved"], 1)
        self.assertEqual(result["score"]["n_scored"], 1)
        latest = get_latest_job_run(self.db, "housekeeping")
        self.assertIsNotNone(latest)
        self.assertTrue(latest["ok"])
        self.assertEqual(latest["summary"]["resolve"]["resolved"], 1)
        self.assertEqual(latest["summary"]["score"]["n_scored"], 1)
        self.assertEqual(len(get_recent_job_runs(self.db)), 1)


if __name__ == "__main__":
    unittest.main()
