"""FastAPI dashboard for the Weather Edge MVP."""

from __future__ import annotations

from datetime import date
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from .calibration import load_calibration
from .config import Settings, load_settings
from .service import score as score_service
from .storage import (
    get_latest_job_run,
    get_recent_job_runs,
    get_resolutions,
    get_snapshots_for_event,
    init_db,
    latest_snapshots,
    recent_snapshots,
    snapshot_stats,
)
from .utils import utc_now

PACKAGE_DIR = Path(__file__).resolve().parent


def _pct(value, digits: int = 1) -> str:
    if value is None:
        return "—"
    return f"{float(value) * 100:.{digits}f}%"


def _cents(value, signed: bool = True) -> str:
    if value is None:
        return "—"
    number = float(value) * 100
    return f"{number:+.1f}¢" if signed else f"{number:.1f}¢"


def _num(value, digits: int = 1, suffix: str = "") -> str:
    if value is None:
        return "—"
    return f"{float(value):.{digits}f}{suffix}"


def _nice_date(value: str | None) -> str:
    if not value:
        return "—"
    try:
        return date.fromisoformat(value).strftime("%a, %b %d")
    except ValueError:
        return value


def _short_dt(value: str | None) -> str:
    if not value:
        return "—"
    return value.replace("T", " ").replace("Z", " UTC")[:20]


def _edge_class(value) -> str:
    if value is None:
        return "flat"
    if float(value) > 0.00001:
        return "pos"
    if float(value) < -0.00001:
        return "neg"
    return "flat"


def _sign_class(value) -> str:
    if value is None:
        return "flat"
    return "pos" if float(value) >= 0 else "neg"


def _view_snapshot(payload: dict) -> dict:
    """Add template-only derived fields without mutating the journal payload."""
    brackets = payload.get("brackets") or []
    mode = max(brackets, key=lambda b: b.get("model_probability", 0), default=None)
    view = dict(payload)
    view["view"] = {
        "mode_market_id": mode["market_id"] if mode else None,
        "mode_label": mode["label"] if mode else "—",
        "mode_probability": mode["model_probability"] if mode else None,
        "best_market_id": (payload.get("summary") or {}).get("best_market_id"),
        "calibration_bias_values": list((payload.get("calibration") or {}).get("biases_c", {}).values()),
    }
    return view


def _calibration_mean_cal_value(payload: dict):
    values = list((payload.get("calibration") or {}).get("biases_c", {}).values())
    return sum(values) / len(values) if values else None


def _build_brier_chart(rows: list[dict]) -> dict:
    """Build a dependency-free inline SVG chart of cumulative Brier scores."""
    usable = [
        row
        for row in rows
        if row.get("model_brier") is not None and row.get("market_brier") is not None
    ]
    if not usable:
        return {"has_data": False}

    width, height = 920, 340
    left, right, top, bottom = 64, 28, 28, 54
    plot_w = width - left - right
    plot_h = height - top - bottom
    running_model = 0.0
    running_market = 0.0
    series = []
    for index, row in enumerate(usable):
        running_model += float(row["model_brier"])
        running_market += float(row["market_brier"])
        series.append(
            {
                "row": row,
                "index": index,
                "model": running_model / (index + 1),
                "market": running_market / (index + 1),
            }
        )

    all_values = [item[metric] for item in series for metric in ("model", "market")]
    y_max = max(all_values) * 1.08 if max(all_values) > 0 else 0.1

    def x_at(index: int) -> float:
        if len(series) == 1:
            return left + plot_w / 2
        return left + plot_w * index / (len(series) - 1)

    def y_at(value: float) -> float:
        return top + (y_max - value) / y_max * plot_h

    model_points: list[dict] = []
    market_points: list[dict] = []
    for item in series:
        row = item["row"]
        x = round(x_at(item["index"]), 2)
        common_title = (
            f"{row['market_date']} · {row['city_name']} · "
            f"n={item['index'] + 1} · model cumulative Brier {item['model']:.4f} · "
            f"market cumulative Brier {item['market']:.4f}"
        )
        model_points.append(
            {
                "x": x,
                "y": round(y_at(item["model"]), 2),
                "title": common_title,
                "value": item["model"],
            }
        )
        market_points.append(
            {
                "x": x,
                "y": round(y_at(item["market"]), 2),
                "title": common_title,
                "value": item["market"],
            }
        )

    def path_for(points_to_draw: list[dict]) -> str:
        return " ".join(
            f"{'M' if index == 0 else 'L'}{point['x']} {point['y']}"
            for index, point in enumerate(points_to_draw)
        )

    y_ticks = []
    for index in range(5):
        value = y_max * index / 4
        y_ticks.append(
            {"value": value, "label": f"{value:.2f}", "y": round(y_at(value), 2)}
        )

    x_indices = sorted({0, len(series) // 2, len(series) - 1})
    x_ticks = []
    for index in x_indices:
        row = series[index]["row"]
        try:
            label = date.fromisoformat(row["market_date"]).strftime("%b %d")
        except ValueError:
            label = row["market_date"]
        if len(series) == 1:
            anchor = "middle"
        elif index == 0:
            anchor = "start"
        elif index == len(series) - 1:
            anchor = "end"
        else:
            anchor = "middle"
        x_ticks.append(
            {"x": round(x_at(index), 2), "label": label, "anchor": anchor}
        )

    return {
        "has_data": True,
        "width": width,
        "height": height,
        "left": left,
        "right": right,
        "top": top,
        "bottom": bottom,
        "plot_w": plot_w,
        "plot_h": plot_h,
        "baseline_y": round(top + plot_h, 2),
        "model_path": path_for(model_points),
        "market_path": path_for(market_points),
        "model_points": model_points,
        "market_points": market_points,
        "y_ticks": y_ticks,
        "x_ticks": x_ticks,
        "n_points": len(series),
        "model_last": series[-1]["model"],
        "market_last": series[-1]["market"],
        "delta_last": series[-1]["model"] - series[-1]["market"],
    }


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or load_settings()
    init_db(settings.db_path)
    app = FastAPI(
        title="Weather Edge — PM-11 research MVP",
        version="0.1.0",
        description="Ensemble weather probabilities vs Polymarket executable prices (research only).",
    )
    app.mount("/static", StaticFiles(directory=str(PACKAGE_DIR / "static")), name="static")
    templates = Jinja2Templates(directory=str(PACKAGE_DIR / "templates"))
    templates.env.filters.update(
        pct=_pct,
        cents=_cents,
        num=_num,
        nice_date=_nice_date,
        short_dt=_short_dt,
        edge_class=_edge_class,
        sign_class=_sign_class,
    )

    def dashboard_context(request: Request) -> dict:
        stats = snapshot_stats(settings.db_path)
        resolutions = get_resolutions(settings.db_path)
        all_latest = latest_snapshots(settings.db_path)
        # A resolved market is no longer "live"; keep it in the Completed
        # outcomes section instead of showing stale board quotes as active.
        active_snaps = [
            _view_snapshot(payload)
            for payload in all_latest
            if payload["event"]["slug"] not in resolutions
        ]
        active_snaps.sort(
            key=lambda p: (
                0 if p["distribution"]["lead"] == "intraday" else 1,
                p["event"]["market_date"],
                p["event"]["city_name"],
            )
        )
        scoring = score_service(settings)
        completed: list[dict] = []
        for row in reversed(scoring["rows"]):
            item = dict(row)
            if row.get("model_brier") is not None and row.get("market_brier") is not None:
                delta = float(row["model_brier"]) - float(row["market_brier"])
                item["brier_delta"] = delta
                item["brier_class"] = "pos" if delta < 0 else "neg" if delta > 0 else "flat"
            else:
                item["brier_delta"] = None
                item["brier_class"] = "flat"
            completed.append(item)
        calibration = load_calibration(settings.calibration_path)
        first = active_snaps[0] if active_snaps else None
        return {
            "request": request,
            "now_utc": utc_now().isoformat().replace("+00:00", "Z"),
            "snapshots": active_snaps,
            "completed": completed,
            "completed_count": len(resolutions),
            "stats": stats,
            "scoring": scoring,
            "thresholds": {
                "min_edge": settings.min_edge,
                "min_std_no_c": settings.min_std_no_c,
                "no_price_min": settings.no_price_min,
                "no_price_max": settings.no_price_max,
                "min_top_size": settings.min_top_size,
            },
            "calibration_generated_at": calibration.get("generated_at"),
            "first_model_members": first["forecast"]["member_count"] if first else None,
            "first_model_counts": first["forecast"]["model_counts"] if first else {},
            "city_count": len({p["event"]["station"] for p in active_snaps}),
            "active_nav": "dashboard",
        }

    @app.get("/")
    def dashboard(request: Request):
        context = dashboard_context(request)
        context["calibration_mean_c"] = _calibration_mean_cal_value(context["snapshots"][0]) if context["snapshots"] else None
        return templates.TemplateResponse(request=request, name="dashboard.html", context=context)

    @app.get("/journal")
    def journal(request: Request):
        stats = snapshot_stats(settings.db_path)
        scoring = score_service(settings)
        history = []
        for item in recent_snapshots(settings.db_path, limit=35):
            payload = item["payload"]
            history.append(
                {
                    "id": item["id"],
                    "fetched_at": payload["fetched_at"],
                    "city_name": payload["event"]["city_name"],
                    "station": payload["event"]["station"],
                    "market_date": payload["event"]["market_date"],
                    "lead": payload["distribution"]["lead"],
                    "member_count": payload["distribution"]["n_members"],
                    "mean_f": payload["distribution"]["mean_f"],
                    "std_c": payload["distribution"]["std_c"],
                    "best_side": payload["summary"]["best_side"],
                    "best_net_edge": payload["summary"]["best_net_edge"],
                    "research_candidates": payload["summary"]["research_candidates"],
                    "observed_max_f": payload["observations"].get("observed_max_f"),
                }
            )
        return templates.TemplateResponse(
            request=request,
            name="journal.html",
            context={
                "request": request,
                "now_utc": utc_now().isoformat().replace("+00:00", "Z"),
                "stats": stats,
                "scoring": scoring,
                "history": history,
                "active_nav": "journal",
            },
        )

    @app.get("/track-record")
    def track_record(request: Request):
        stats = snapshot_stats(settings.db_path)
        scoring = score_service(settings)
        chart = _build_brier_chart(scoring["rows"])
        latest_run = get_latest_job_run(settings.db_path, "housekeeping")
        return templates.TemplateResponse(
            request=request,
            name="track_record.html",
            context={
                "request": request,
                "now_utc": utc_now().isoformat().replace("+00:00", "Z"),
                "stats": stats,
                "scoring": scoring,
                "chart": chart,
                "latest_run": latest_run,
                "recent_runs": [
                    run
                    for run in get_recent_job_runs(settings.db_path, limit=30)
                    if run["job"] == "housekeeping"
                ][:3],
                "evidence_progress": min(100.0, scoring["summary"]["n_scored"] / 30 * 100),
                "active_nav": "track_record",
            },
        )

    @app.get("/api/snapshots")
    def api_snapshots():
        snaps = latest_snapshots(settings.db_path)
        resolutions = get_resolutions(settings.db_path)
        active_count = sum(
            1 for payload in snaps if payload["event"]["slug"] not in resolutions
        )
        return JSONResponse(
            {
                "generated_at": utc_now().isoformat().replace("+00:00", "Z"),
                "count": len(snaps),
                "active_count": active_count,
                "resolved_count": len(resolutions),
                "snapshots": snaps,
            }
        )

    @app.get("/api/events/{event_slug}")
    def api_event(event_slug: str):
        snaps = get_snapshots_for_event(settings.db_path, event_slug)
        if not snaps:
            return JSONResponse({"error": "unknown event"}, status_code=404)
        return JSONResponse(
            {
                "event_slug": event_slug,
                "snapshots": snaps,
                "latest": snaps[-1],
            }
        )

    @app.get("/api/score")
    def api_score():
        return JSONResponse(score_service(settings))

    @app.get("/api/track-record")
    def api_track_record():
        scoring = score_service(settings)
        return JSONResponse(
            {
                "generated_at": utc_now().isoformat().replace("+00:00", "Z"),
                "summary": scoring["summary"],
                "rows": scoring["rows"],
                "last_run": get_latest_job_run(settings.db_path, "housekeeping"),
            }
        )

    @app.get("/health")
    def health():
        latest_run = get_latest_job_run(settings.db_path, "housekeeping")
        last_housekeeping = None
        if latest_run:
            last_summary = latest_run.get("summary") or {}
            resolve_summary = last_summary.get("resolve") or {}
            score_summary = last_summary.get("score") or {}
            last_housekeeping = {
                "finished_at": latest_run.get("finished_at"),
                "ok": latest_run.get("ok"),
                "checked": resolve_summary.get("checked", 0),
                "resolved": resolve_summary.get("resolved", 0),
                "n_scored": score_summary.get("n_scored", 0),
            }
        return JSONResponse(
            {
                "status": "ok",
                "stats": snapshot_stats(settings.db_path),
                "last_housekeeping": last_housekeeping,
                "now_utc": utc_now().isoformat().replace("+00:00", "Z"),
            }
        )

    return app
