"""Command line entry points for Weather Edge."""

from __future__ import annotations

import argparse
import dataclasses
import json
import logging
import sys
import threading
from datetime import datetime, timezone

from .calibration import fit_all, load_calibration, save_calibration
from .config import Settings, load_settings
from .http_client import HttpClient
from .metar import fetch_station_info
from .polymarket import fetch_temperature_events
from .publish import export_static
from .service import compact_journal, housekeeping, refresh, resolve, score
from .storage import init_db, latest_snapshots, snapshot_stats
from .utils import iso_z, utc_now


def _print_json(value) -> None:
    print(json.dumps(value, ensure_ascii=False, indent=2))


def _selected_cities(raw: str | None, settings: Settings) -> tuple[str, ...]:
    if not raw:
        return settings.cities
    return tuple(part.strip().lower() for part in raw.split(",") if part.strip())


def cmd_refresh(args, settings: Settings) -> int:
    cities = _selected_cities(args.cities, settings)
    result = refresh(settings, cities=cities)
    _print_json(result)
    return 0 if result.get("snapshots_saved", 0) > 0 else 1


def cmd_fit_calibration(args, settings: Settings) -> int:
    cities = _selected_cities(args.cities, settings)
    client = HttpClient(timeout=settings.request_timeout)
    print(f"Discovering stations for: {', '.join(cities)}")
    events = fetch_temperature_events(client, cities=cities)
    stations = sorted({event.station for event in events})
    if args.stations:
        wanted = {s.strip().upper() for s in args.stations.split(",") if s.strip()}
        stations = [s for s in stations if s in wanted] or sorted(wanted)
    if not stations:
        print("No stations found. Is the Polymarket weather series active?")
        return 1
    info = fetch_station_info(client, stations)
    print(f"Fitting preliminary station bias for {', '.join(stations)} over {args.days} days...")
    calibration = fit_all(
        client,
        info,
        days=args.days,
        now_utc=utc_now(),
    )
    if args.output:
        target = args.output
    else:
        target = settings.calibration_path
    from pathlib import Path

    save_calibration(Path(target), calibration)
    rows = []
    for station, record in calibration["stations"].items():
        families = ", ".join(
            f"{name}: {details['bias_c']:+.2f}°C (n={details['n_days']})"
            for name, details in record.get("families", {}).items()
            if details.get("n_days")
        )
        rows.append(
            {
                "station": station,
                "timezone": record.get("timezone"),
                "observed_days": record.get("n_days_observed"),
                "default_bias_c": record.get("default_bias_c"),
                "families": families,
            }
        )
    _print_json({"saved_to": str(target), "generated_at": calibration["generated_at"], "stations": rows})
    print("Note: preliminary bias fit; not walk-forward / point-in-time validated yet.")
    return 0 if calibration["stations"] else 1


def cmd_snapshot(args, settings: Settings) -> int:
    init_db(settings.db_path)
    snaps = latest_snapshots(settings.db_path)
    if not snaps:
        print("No snapshots yet. Run: python -m weather_edge refresh")
        return 1
    print(f"{'City':<15} {'Date':<11} {'Lead':<10} {'Mean°F':>7} {'σ°C':>6} {'Best':<5} {'Net':>8} {'Flag':>5}")
    print("-" * 76)
    for p in snaps:
        summary = p["summary"]
        net = summary.get("best_net_edge")
        print(
            f"{p['event']['city_key']:<15} {p['event']['market_date']:<11} "
            f"{p['distribution']['lead']:<10} {p['distribution']['mean_f']:>7} "
            f"{p['distribution']['std_c']:>6.2f} {str(summary.get('best_side') or '—'):<5} "
            f"{('—' if net is None else f'{net*100:+.1f}¢'):>8} "
            f"{summary.get('research_candidates', 0):>5}"
        )
    print(f"\n{len(snaps)} events on the board · last snapshot {snapshot_stats(settings.db_path)['last_fetch']}")
    return 0


def cmd_resolve(args, settings: Settings) -> int:
    _print_json(resolve(settings))
    return 0


def cmd_score(args, settings: Settings) -> int:
    _print_json(score(settings))
    return 0


def cmd_housekeeping(args, settings: Settings) -> int:
    result = housekeeping(settings)
    _print_json(result)
    return 0 if not (result.get("resolve") or {}).get("errors") else 1


def cmd_compact(args, settings: Settings) -> int:
    _print_json(compact_journal(settings, keep_job_runs=args.keep_job_runs))
    return 0


def cmd_export_static(args, settings: Settings) -> int:
    _print_json(export_static(settings=settings, output_dir=args.output))
    return 0


def _refresh_loop(settings: Settings, stop_event: threading.Event, city_override: str | None) -> None:
    log = logging.getLogger("weather_edge.scheduler.refresh")
    interval = max(60, settings.refresh_minutes * 60)
    while not stop_event.wait(interval):
        try:
            cities = _selected_cities(city_override, settings)
            result = refresh(settings, cities=cities)
            log.info(
                "Scheduled refresh: saved=%s errors=%s warnings=%s",
                result.get("snapshots_saved"),
                len(result.get("errors") or []),
                len(result.get("warnings") or []),
            )
        except Exception:
            log.exception("Scheduled refresh failed")


def _housekeeping_loop(settings: Settings, stop_event: threading.Event) -> None:
    log = logging.getLogger("weather_edge.scheduler.housekeeping")
    interval = max(60, settings.resolve_minutes * 60)
    while not stop_event.wait(interval):
        try:
            result = housekeeping(settings)
            resolve_result = result.get("resolve") or {}
            log.info(
                "Scheduled resolve/score: checked=%s resolved=%s scored=%s errors=%s",
                resolve_result.get("checked", 0),
                resolve_result.get("resolved", 0),
                (result.get("score") or {}).get("n_scored", 0),
                len(resolve_result.get("errors") or []),
            )
        except Exception:
            log.exception("Scheduled resolve/score failed")


def cmd_serve(args, settings: Settings) -> int:
    import uvicorn

    from .web import create_app

    if args.refresh_minutes is not None:
        settings = dataclasses.replace(settings, refresh_minutes=args.refresh_minutes)
    if args.resolve_minutes is not None:
        settings = dataclasses.replace(settings, resolve_minutes=args.resolve_minutes)
    init_db(settings.db_path)
    if not args.skip_initial_refresh:
        print("Initial refresh (paper snapshot only; no orders are placed)...")
        result = refresh(settings, cities=_selected_cities(args.cities, settings))
        print(
            f"Refresh finished: saved={result.get('snapshots_saved')} "
            f"errors={len(result.get('errors') or [])} warnings={len(result.get('warnings') or [])}"
        )
    try:
        housekeeping_result = housekeeping(settings)
        resolve_result = housekeeping_result.get("resolve") or {}
        print(
            "Initial outcome check: "
            f"checked={resolve_result.get('checked', 0)} "
            f"resolved={resolve_result.get('resolved', 0)} "
            f"scored={(housekeeping_result.get('score') or {}).get('n_scored', 0)}"
        )
    except Exception as exc:
        print(f"Initial outcome check failed (will retry automatically): {exc}")
    app = create_app(settings)
    stop_event = threading.Event()
    refresh_thread = threading.Thread(
        target=_refresh_loop,
        args=(settings, stop_event, args.cities),
        daemon=True,
        name="weather-edge-refresh",
    )
    housekeeping_thread = threading.Thread(
        target=_housekeeping_loop,
        args=(settings, stop_event),
        daemon=True,
        name="weather-edge-housekeeping",
    )
    refresh_thread.start()
    housekeeping_thread.start()
    print(f"Weather Edge dashboard: http://{args.host}:{args.port}")
    print(f"Track record: http://{args.host}:{args.port}/track-record")
    print(
        f"Auto refresh: every {settings.refresh_minutes} min; "
        f"auto resolve/score: every {settings.resolve_minutes} min"
    )
    print("Press Ctrl+C to stop. Paper research only; no execution.")
    try:
        uvicorn.run(app, host=args.host, port=args.port, log_level="info", access_log=False)
    except KeyboardInterrupt:
        pass
    finally:
        stop_event.set()
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="weather-edge",
        description="Weather Edge — PM-11 weather-market probability research MVP (paper only).",
    )
    parser.add_argument("--verbose", action="store_true", help="verbose logging")
    sub = parser.add_subparsers(dest="command", required=True)

    p_refresh = sub.add_parser("refresh", help="pull live markets/forecasts/books into the paper journal")
    p_refresh.add_argument("--cities", help="comma-separated Polymarket city slugs, e.g. nyc,chicago")
    p_refresh.set_defaults(func=cmd_refresh)

    p_fit = sub.add_parser("fit-calibration", help="fit preliminary station bias per model family")
    p_fit.add_argument("--cities", help="comma-separated Polymarket city slugs")
    p_fit.add_argument("--stations", help="override station ICAO codes, e.g. KLGA,KORD")
    p_fit.add_argument("--days", type=int, default=30, help="recent complete local days (default 30)")
    p_fit.add_argument("--output", help="output JSON path (default: data/calibration.json)")
    p_fit.set_defaults(func=cmd_fit_calibration)

    p_serve = sub.add_parser("serve", help="run the dashboard and periodic refresh scheduler")
    p_serve.add_argument("--host", default="127.0.0.1")
    p_serve.add_argument("--port", type=int, default=8000)
    p_serve.add_argument("--cities", help="comma-separated city slugs")
    p_serve.add_argument("--refresh-minutes", type=int, default=None)
    p_serve.add_argument("--resolve-minutes", type=int, default=None)
    p_serve.add_argument("--skip-initial-refresh", action="store_true")
    p_serve.set_defaults(func=cmd_serve)

    p_snapshot = sub.add_parser("snapshot", help="print a compact view of the latest paper board")
    p_snapshot.set_defaults(func=cmd_snapshot)

    p_resolve = sub.add_parser("resolve", help="record official Polymarket resolutions for journaled events")
    p_resolve.set_defaults(func=cmd_resolve)

    p_score = sub.add_parser("score", help="Brier-score resolved events against the market baseline")
    p_score.set_defaults(func=cmd_score)

    p_housekeeping = sub.add_parser(
        "housekeeping",
        help="run one automatic cycle: check closed events for resolutions and refresh the Brier score",
    )
    p_housekeeping.set_defaults(func=cmd_housekeeping)

    p_compact = sub.add_parser(
        "compact",
        help="compact the journal for git-backed Pages state (keeps scoring snapshots; bounds DB growth)",
    )
    p_compact.add_argument("--keep-job-runs", type=int, default=200)
    p_compact.set_defaults(func=cmd_compact)

    p_export = sub.add_parser(
        "export-static",
        help="render the dashboard, journal and track record into a static site directory",
    )
    p_export.add_argument("--output", default="site", help="output directory (default: site)")
    p_export.set_defaults(func=cmd_export_static)
    return parser


def main(argv: list[str] | None = None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass
    parser = build_parser()
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    settings = load_settings()
    return int(args.func(args, settings) or 0)


if __name__ == "__main__":
    raise SystemExit(main())
