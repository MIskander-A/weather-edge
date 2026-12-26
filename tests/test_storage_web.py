import json
import unittest
from copy import deepcopy
from pathlib import Path

from fastapi.testclient import TestClient

from weather_edge.config import Settings
from weather_edge.storage import (
    get_latest_job_run,
    get_recent_job_runs,
    get_resolutions,
    get_snapshots_for_event,
    init_db,
    insert_snapshot,
    latest_snapshots,
    list_unresolved_slugs,
    recent_snapshots,
    snapshot_stats,
    record_job_run,
    upsert_resolution,
)
from weather_edge.web import create_app

_TEST_DIR = Path(__file__).resolve().parent


def _unlink_db(path: Path) -> None:
    for suffix in ("", "-wal", "-shm"):
        Path(str(path) + suffix).unlink(missing_ok=True)


def sample_payload():
    return {
        "schema_version": 1,
        "app_version": "0.1.0",
        "fetched_at": "2026-12-25T12:00:00Z",
        "event": {
            "event_id": "1", "slug": "highest-temperature-in-nyc-on-december-26-2026",
            "title": "Highest temperature in NYC on December 26?",
            "city_key": "nyc", "city_name": "New York City", "station": "KLGA",
            "market_date": "2026-12-26", "timezone": "America/New_York",
            "end_date": None, "volume": 1000.0, "liquidity": 1000.0, "neg_risk": True,
            "polymarket_url": "https://polymarket.com/event/test",
            "resolution_source": "https://example.test",
        },
        "forecast": {
            "member_count": 123, "model_counts": {"ECMWF": 51, "ICON": 40, "GFS": 31, "GEM": 1},
        },
        "observations": {"observed_max_c": None, "observed_max_f": None, "error": None},
        "calibration": {"biases_c": {"gfs_seamless": 0.1}, "n_days_observed": 30, "generated_at": "2026-12-25T11:00:00Z"},
        "distribution": {"lead": "day_ahead", "n_members": 123, "mean_f": 45, "std_c": 1.1, "q50_c": 7.0, "min_c": 4.0, "max_c": 10.0},
        "orderbook_source": "test",
        "brackets": [
            {
                "market_id": "a", "label": "44°F to 45°F", "low_f": 44, "high_f": 45,
                "model_probability": 0.7, "model_count": 86,
                "market": {"mid_yes": 0.5, "yes": {"best_bid": 0.49, "best_ask": 0.51}, "no": {"best_bid": None, "best_ask": None}},
                "signal": {"yes": {"net_edge": 0.18}, "no": None, "best_net_edge": 0.18, "best_side": "YES", "best_entry_price": 0.51, "best_top_size": 50.0, "research_flag": False, "research_reasons": []},
            },
            {
                "market_id": "b", "label": "46°F or higher", "low_f": 46, "high_f": None,
                "model_probability": 0.3, "model_count": 37,
                "market": {"mid_yes": 0.5, "yes": {"best_bid": 0.49, "best_ask": 0.51}, "no": {"best_bid": None, "best_ask": None}},
                "signal": {"yes": {"net_edge": -0.21}, "no": None, "best_net_edge": -0.21, "best_side": "YES", "best_entry_price": 0.51, "best_top_size": 50.0, "research_flag": False, "research_reasons": []},
            },
        ],
        "summary": {
            "research_candidates": 0, "best_side": "YES", "best_net_edge": 0.18,
            "best_gross_edge": 0.19, "best_entry_price": 0.51, "best_top_size": 50.0,
            "best_bracket_label": "44°F to 45°F", "best_market_id": "a",
        },
    }


class StorageTests(unittest.TestCase):
    def setUp(self):
        self.db = _TEST_DIR / ".test_storage.sqlite3"
        _unlink_db(self.db)
        init_db(self.db)

    def tearDown(self):
        _unlink_db(self.db)

    def test_snapshot_roundtrip_and_stats(self):
        payload = sample_payload()
        self.assertGreater(insert_snapshot(self.db, payload), 0)
        latest = latest_snapshots(self.db)
        self.assertEqual(len(latest), 1)
        self.assertEqual(latest[0]["event"]["station"], "KLGA")
        self.assertEqual(snapshot_stats(self.db)["snapshots"], 1)
        self.assertEqual(len(recent_snapshots(self.db)), 1)
        self.assertEqual(len(get_snapshots_for_event(self.db, payload["event"]["slug"])), 1)

    def test_resolution_roundtrip(self):
        payload = sample_payload()
        insert_snapshot(self.db, payload)
        self.assertEqual(len(list_unresolved_slugs(self.db)), 1)
        upsert_resolution(
            self.db, event_slug=payload["event"]["slug"], resolved_at="2026-12-26T13:00:00Z",
            winning_market_id="a", winning_bracket="44°F to 45°F", outcomes={"a": 1, "b": 0},
        )
        resolutions = get_resolutions(self.db)
        self.assertEqual(resolutions[payload["event"]["slug"]]["winning_market_id"], "a")
        self.assertEqual(list_unresolved_slugs(self.db), [])

    def test_job_run_roundtrip(self):
        summary = {
            "resolve": {"checked": 2, "resolved": 1, "errors": []},
            "score": {"n_scored": 1},
        }
        record_job_run(
            self.db,
            job="housekeeping",
            started_at="2026-12-27T14:00:00Z",
            finished_at="2026-12-27T14:00:01Z",
            ok=True,
            summary=summary,
        )
        latest = get_latest_job_run(self.db, "housekeeping")
        self.assertTrue(latest["ok"])
        self.assertEqual(latest["summary"], summary)
        self.assertEqual(len(get_recent_job_runs(self.db)), 1)
        self.assertIsNone(get_latest_job_run(self.db, "other-job"))


class WebTests(unittest.TestCase):
    def setUp(self):
        self.db = _TEST_DIR / ".test_web.sqlite3"
        _unlink_db(self.db)
        self.settings = Settings(
            db_path=self.db,
            calibration_path=_TEST_DIR / ".test_web_calibration.json",
            cities=("nyc",),
        )
        init_db(self.settings.db_path)
        self.app = create_app(self.settings)
        self.client = TestClient(self.app)

    def tearDown(self):
        _unlink_db(self.db)

    def test_empty_dashboard_and_apis(self):
        response = self.client.get("/")
        self.assertEqual(response.status_code, 200)
        self.assertIn("Weather Edge", response.text)
        self.assertIn("No paper snapshots yet", response.text)
        self.assertEqual(self.client.get("/health").json()["status"], "ok")
        self.assertEqual(self.client.get("/api/snapshots").json()["count"], 0)
        journal = self.client.get("/journal")
        self.assertEqual(journal.status_code, 200)
        self.assertIn("Journal is empty", journal.text)
        record = self.client.get("/track-record")
        self.assertEqual(record.status_code, 200)
        self.assertIn("The record,", record.text)
        self.assertIn("The first dot arrives with the first resolution", record.text)
        self.assertEqual(self.client.get("/api/track-record").json()["summary"]["n_scored"], 0)

    def test_dashboard_renders_snapshot(self):
        insert_snapshot(self.settings.db_path, sample_payload())
        response = self.client.get("/")
        self.assertEqual(response.status_code, 200)
        self.assertIn("New York City", response.text)
        self.assertIn("44°F to 45°F", response.text)
        self.assertIn("Buy YES net", response.text)
        self.assertNotIn("Internal Server Error", response.text)
        api = self.client.get("/api/snapshots").json()
        self.assertEqual(api["count"], 1)
        detail = self.client.get("/api/events/" + sample_payload()["event"]["slug"])
        self.assertEqual(detail.status_code, 200)
        self.assertEqual(self.client.get("/api/events/nope").status_code, 404)
        self.assertEqual(self.client.get("/journal").status_code, 200)

    def test_track_record_renders_chart_after_resolution(self):
        payload = sample_payload()
        insert_snapshot(self.settings.db_path, payload)
        upsert_resolution(
            self.settings.db_path,
            event_slug=payload["event"]["slug"],
            resolved_at="2026-12-27T14:00:00Z",
            winning_market_id="a",
            winning_bracket="44°F to 45°F",
            outcomes={"a": 1, "b": 0},
        )
        record_job_run(
            self.settings.db_path,
            job="housekeeping",
            started_at="2026-12-27T14:00:00Z",
            finished_at="2026-12-27T14:00:01Z",
            ok=True,
            summary={
                "resolve": {"checked": 1, "resolved": 1, "errors": []},
                "score": {"n_scored": 1},
            },
        )
        response = self.client.get("/track-record")
        self.assertEqual(response.status_code, 200)
        self.assertIn("Cumulative Brier", response.text)
        self.assertIn("chart-line-model", response.text)
        self.assertIn("chart-line-market", response.text)
        self.assertIn("<svg", response.text)
        self.assertIn("44°F to 45°F", response.text)
        self.assertIn("Last check", response.text)
        self.assertNotIn("No scored forecasts yet", response.text)
        api = self.client.get("/api/track-record").json()
        self.assertEqual(api["summary"]["n_scored"], 1)
        self.assertEqual(api["last_run"]["summary"]["resolve"]["resolved"], 1)
        health = self.client.get("/health").json()
        self.assertEqual(health["last_housekeeping"]["n_scored"], 1)

    def test_dashboard_moves_resolved_event_out_of_active_board(self):
        resolved = sample_payload()
        insert_snapshot(self.settings.db_path, resolved)
        active = deepcopy(sample_payload())
        active["event"]["slug"] = "highest-temperature-in-chicago-on-december-27-2026"
        active["event"]["title"] = "Highest temperature in Chicago on December 27?"
        active["event"]["city_key"] = "chicago"
        active["event"]["city_name"] = "Chicago"
        active["event"]["station"] = "KORD"
        active["event"]["market_date"] = "2026-12-27"
        insert_snapshot(self.settings.db_path, active)
        upsert_resolution(
            self.settings.db_path,
            event_slug=resolved["event"]["slug"],
            resolved_at="2026-12-27T14:00:00Z",
            winning_market_id="a",
            winning_bracket="44°F to 45°F",
            outcomes={"a": 1, "b": 0},
        )
        response = self.client.get("/")
        self.assertEqual(response.status_code, 200)
        html = response.text
        self.assertEqual(html.count('class="market-card"'), 1)
        self.assertIn("Chicago", html)
        self.assertIn("Buy YES net", html)
        self.assertIn("Completed outcomes", html)
        self.assertIn("Resolved forecasts", html)
        self.assertIn("44°F to 45°F", html)
        self.assertNotIn("No active markets right now.", html)
        api = self.client.get("/api/snapshots").json()
        self.assertEqual(api["count"], 2)
        self.assertEqual(api["active_count"], 1)
        self.assertEqual(api["resolved_count"], 1)

    def test_dashboard_only_resolved_shows_completed_not_stale_quotes(self):
        payload = sample_payload()
        insert_snapshot(self.settings.db_path, payload)
        upsert_resolution(
            self.settings.db_path,
            event_slug=payload["event"]["slug"],
            resolved_at="2026-12-27T14:00:00Z",
            winning_market_id="a",
            winning_bracket="44°F to 45°F",
            outcomes={"a": 1, "b": 0},
        )
        response = self.client.get("/")
        self.assertEqual(response.status_code, 200)
        html = response.text
        self.assertEqual(html.count('class="market-card"'), 0)
        self.assertIn("No active markets right now.", html)
        self.assertIn("Resolved forecasts", html)
        self.assertIn("44°F to 45°F", html)
        self.assertNotIn("Buy YES net", html)
        api = self.client.get("/api/snapshots").json()
        self.assertEqual(api["active_count"], 0)
        self.assertEqual(api["resolved_count"], 1)


if __name__ == "__main__":
    unittest.main()
