"""Tiny HTTP wrapper with retries and a polite User-Agent."""

from __future__ import annotations

import logging
import time
from typing import Any

import requests

log = logging.getLogger(__name__)


class HttpError(RuntimeError):
    pass


class HttpClient:
    def __init__(self, timeout: float = 35.0) -> None:
        self.timeout = timeout
        self.session = requests.Session()
        self.session.headers.update(
            {
                "User-Agent": "WeatherEdgeMVP/0.1 (research; contact: local-user)",
                "Accept": "application/json, text/csv, text/plain, */*",
            }
        )

    def _request(self, method: str, url: str, *, retries: int = 3, **kwargs: Any):
        last_error: Exception | None = None
        for attempt in range(retries):
            try:
                response = self.session.request(
                    method, url, timeout=self.timeout, **kwargs
                )
                if response.status_code in (429, 500, 502, 503, 504):
                    raise HttpError(
                        f"{method} {url} -> HTTP {response.status_code}: "
                        f"{response.text[:160]!r}"
                    )
                response.raise_for_status()
                return response
            except (requests.RequestException, HttpError) as exc:
                last_error = exc
                if attempt + 1 < retries:
                    delay = 1.2 * (2**attempt)
                    log.warning("HTTP attempt %s failed (%s); retrying in %.1fs", attempt + 1, exc, delay)
                    time.sleep(delay)
        raise HttpError(f"{method} {url} failed after {retries} attempts: {last_error}")

    def get_json(self, url: str, params: dict[str, Any] | None = None, **kwargs: Any):
        response = self._request("GET", url, params=params, **kwargs)
        try:
            return response.json()
        except ValueError as exc:
            raise HttpError(f"Invalid JSON from {url}: {exc}") from exc

    def get_text(self, url: str, params: dict[str, Any] | None = None, **kwargs: Any) -> str:
        response = self._request("GET", url, params=params, **kwargs)
        response.encoding = response.encoding or "utf-8"
        return response.text

    def post_json(self, url: str, payload: Any, **kwargs: Any):
        response = self._request("POST", url, json=payload, **kwargs)
        try:
            return response.json()
        except ValueError as exc:
            raise HttpError(f"Invalid JSON from {url}: {exc}") from exc

