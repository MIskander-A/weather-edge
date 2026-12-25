import unittest
from pathlib import Path

from weather_edge.config import Settings
from weather_edge.publish import rewrite_internal_links
from weather_edge.service import compact_journal, score
from weather_edge.storage import (
    get_snapshots_for_event,
    init_db,
    insert_snapshot,
    snapshot_stats,
    upsert_resolution,
)

_TEST_DIR = Path(__file__).resolve().parent
_SLUG = "highest-temperature-in-nyc-on-december-26-2026"


def _payload(fetched_at: str, probability_yes: float) -> dict:
    return {
        "fetched_at": fetched_at,
        "event": {
            "slug": _SLUG,
            "title": "Highest temperature in NYC on December 26?",
            "city_name": "New York City",
            "station": "KLGA",
            "market_date": "2026-12-26",
            "timezone": "America/New_York",
        },
        "distribution": {"lead": "day_ahead"},
        "brackets": [
            {
                "market_id": "a",
                "model_probability": probability_yes,
                "market": {"mid_yes": 0.5},
            },
            {
                "market_id": "b",
                "model_probability": 1.0 - probability_yes,
                "market": {"mid_yes": 0.5},
            },
        ],
    }


class CompactJournalTests(unittest.TestCase):
    def setUp(self):
        self.db = _TEST_DIR / ".test_compact.sqlite3"
        for suffix in ("", "-wal", "-shm"):
            Path(str(self.db) + suffix).unlink(missing_ok=True)
        self.settings = Settings(
            db_path=self.db,
            calibration_path=_TEST_DIR / ".test_missing_calibration.json",
            cities=("nyc",),
        )
        init_db(self.db)
        # Three pre-midnight snapshots, then two intraday snapshots.
        insert_snapshot(self.db, _payload("2026-12-25T12:00:00Z", 0.9))
        insert_snapshot(self.db, _payload("2026-12-25T18:00:00Z", 0.7))
        insert_snapshot(self.db, _payload("2026-12-26T06:00:00Z", 0.8))
        insert_snapshot(self.db, _payload("2026-12-26T10:00:00Z", 0.6))

    def tearDown(self):
        for suffix in ("", "-wal", "-shm"):
            Path(str(self.db) + suffix).unlink(missing_ok=True)

    def test_unresolved_keeps_earliest_latest_and_pre_midnight(self):
        result = compact_journal(self.settings)
        self.assertEqual(result["snapshots_before"], 4)
        self.assertEqual(result["snapshots_after"], 3)
        kept = {p["fetched_at"] for p in get_snapshots_for_event(self.db, _SLUG)}
        self.assertEqual(
            kept,
            {"2026-12-25T12:00:00Z", "2026-12-25T18:00:00Z", "2026-12-26T10:00:00Z"},
        )

    def test_resolved_keeps_only_cohort_snapshot_and_score_is_unchanged(self):
        compact_journal(self.settings)  # unresolved: 3 kept
        upsert_resolution(
            self.db,
            event_slug=_SLUG,
            resolved_at="2026-12-27T14:00:00Z",
            winning_market_id="a",
            winning_bracket="44°F to 45°F",
            outcomes={"a": 1, "b": 0},
        )
        before = score(self.settings)
        self.assertEqual(before["summary"]["n_day_ahead"], 1)
        # Last snapshot before local midnight (05:00Z Dec 26) has p=0.7.
        self.assertAlmostEqual(before["rows"][0]["model_brier"], 0.18)

        result = compact_journal(self.settings)
        self.assertEqual(result["snapshots_after"], 1)
        only = get_snapshots_for_event(self.db, _SLUG)
        self.assertEqual(only[0]["fetched_at"], "2026-12-25T18:00:00Z")
        after = score(self.settings)
        self.assertEqual(after["summary"]["n_scored"], 1)
        self.assertAlmostEqual(after["rows"][0]["model_brier"], 0.18)
        self.assertEqual(snapshot_stats(self.db)["events"], 1)


class StaticRewriteTests(unittest.TestCase):
    def test_internal_links_become_relative(self):
        html = (
            '<link rel="stylesheet" href="/static/style.css">'
            '<a href="/">Home</a>'
            '<a href="/track-record">Record</a>'
            '<a href="/journal">Journal</a>'
            '<a href="/api/snapshots">API</a>'
            '<a href="https://polymarket.com/event/x">External</a>'
        )
        out = rewrite_internal_links(html)
        self.assertIn('href="static/style.css"', out)
        self.assertIn('href="index.html"', out)
        self.assertIn('href="track-record.html"', out)
        self.assertIn('href="journal.html"', out)
        self.assertIn('href="api/snapshots.json"', out)
        self.assertIn('href="https://polymarket.com/event/x"', out)
        self.assertNotIn('href="/', out)


if __name__ == "__main__":
    unittest.main()

