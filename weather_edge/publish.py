"""Render the FastAPI dashboard into a static site for GitHub Pages.

No server is required at runtime: HTML, CSS and read-only JSON snapshots are
written as files. GitHub Actions refreshes the journal and re-exports this
directory on a schedule.
"""

from __future__ import annotations

import re
import shutil
from pathlib import Path

from fastapi.testclient import TestClient

from .config import Settings, load_settings
from .storage import init_db
from .web import PACKAGE_DIR, create_app

STATIC_ROUTES: dict[str, str] = {
    "/": "index.html",
    "/track-record": "track-record.html",
    "/journal": "journal.html",
}

JSON_ROUTES: dict[str, str] = {
    "/api/snapshots": "api/snapshots.json",
    "/api/track-record": "api/track-record.json",
    "/api/score": "api/score.json",
    "/health": "health.json",
}

ROOT_LINK_REWRITES: tuple[tuple[str, str], ...] = (
    ('href="/static/', 'href="static/'),
    ('src="/static/', 'src="static/'),
    ('href="/api/snapshots"', 'href="api/snapshots.json"'),
    ('href="/api/track-record"', 'href="api/track-record.json"'),
    ('href="/api/score"', 'href="api/score.json"'),
    ('href="/health"', 'href="health.json"'),
    ('href="/track-record"', 'href="track-record.html"'),
    ('href="/journal"', 'href="journal.html"'),
    ('href="/"', 'href="index.html"'),
)


def rewrite_internal_links(html: str) -> str:
    """Turn root-absolute app links into relative GitHub Pages links."""
    rewritten = html
    for old, new in ROOT_LINK_REWRITES:
        rewritten = rewritten.replace(old, new)
    return rewritten


def export_static(
    settings: Settings | None = None,
    *,
    output_dir: str | Path = "site",
) -> dict:
    """Export dashboard, journal, track record and read-only JSON to files."""
    settings = settings or load_settings()
    init_db(settings.db_path)
    out_dir = Path(output_dir)
    if not out_dir.is_absolute():
        out_dir = Path.cwd() / out_dir
    out_dir.mkdir(parents=True, exist_ok=True)

    app = create_app(settings)
    warnings: list[str] = []
    html_files: list[str] = []
    json_files: list[str] = []
    with TestClient(app) as client:
        for route, filename in STATIC_ROUTES.items():
            response = client.get(route)
            if response.status_code != 200:
                raise RuntimeError(
                    f"Static export failed for {route}: HTTP {response.status_code}"
                )
            html = rewrite_internal_links(response.text)
            remaining = re.findall(r'(?:href|src)="/', html)
            if remaining:
                warnings.append(f"{filename}: {len(remaining)} root-absolute links remain")
            target = out_dir / filename
            target.write_text(html, encoding="utf-8")
            html_files.append(filename)

        for route, filename in JSON_ROUTES.items():
            response = client.get(route)
            if response.status_code != 200:
                raise RuntimeError(
                    f"Static export failed for {route}: HTTP {response.status_code}"
                )
            target = out_dir / filename
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(response.content)
            json_files.append(filename)

    shutil.copytree(PACKAGE_DIR / "static", out_dir / "static", dirs_exist_ok=True)
    # Prevent GitHub Pages from running Jekyll (the site is already plain HTML).
    (out_dir / ".nojekyll").write_text("", encoding="utf-8")
    return {
        "output_dir": str(out_dir),
        "html_pages": html_files,
        "json_files": json_files,
        "warnings": warnings,
        "entry_point": "index.html",
    }

