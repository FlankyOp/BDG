"""Data Fetcher Module.

Fetches WinGo history data. Sample data is available only when a caller
explicitly asks for it (offline/demo); fetch failures return None so
callers can report insufficient data instead of silently using fakes.
"""
from __future__ import annotations

import logging
import random
import time
from typing import Any, Callable, Dict, List, Mapping, Optional, cast

import requests
from config import Config
from wingo import get_color, is_valid_game_code, validate_number

DRAW_BASE = Config.API_BASE_URL
REQUEST_ATTEMPTS = 3
BACKOFF_BASE_SECONDS = 0.5
BACKOFF_MAX_SECONDS = 8.0
MAX_PAGE_SIZE = 500

logger = logging.getLogger(__name__)


class DataFetcher:
    """HTTP client for WinGo history endpoints with bounded backoff."""

    def __init__(self, timeout: int = Config.API_TIMEOUT,
                 session: Optional[Any] = None,
                 sleep: Callable[[float], None] = time.sleep,
                 jitter: Callable[[], float] = random.random):
        self.timeout = timeout
        self.session = session if session is not None else requests.Session()
        self._sleep = sleep
        self._jitter = jitter

    def _backoff(self, attempt: int, response: Any = None) -> None:
        delay = min(BACKOFF_MAX_SECONDS, BACKOFF_BASE_SECONDS * (2 ** (attempt - 1)))
        headers = getattr(response, "headers", None) or {}
        retry_after = headers.get("Retry-After") if hasattr(headers, "get") else None
        if retry_after is not None:
            try:
                delay = min(BACKOFF_MAX_SECONDS, max(delay, float(retry_after)))
            except (TypeError, ValueError):
                pass
        self._sleep(delay + self._jitter() * 0.25)

    def fetch_past_draws(
        self,
        period: Optional[str] = None,
        game_code: str = Config.GAME_CODE,
        page_size: int = 500,
    ) -> Optional[Dict[str, Any]]:
        """Fetch recent history payload, or None on failure.

        ``period`` is accepted for interface compatibility; the upstream
        endpoint only returns a recent window.
        """
        _ = period
        if not is_valid_game_code(game_code):
            logger.warning("Refusing fetch for unknown game_code %r", game_code)
            return None
        # Validation contract: page_size must be a real int in range.
        # Bools/floats/strings/out-of-range raise ValueError instead of
        # being silently truncated or clamped, so caller bugs surface.
        if isinstance(page_size, bool) or not isinstance(page_size, int):
            raise ValueError(
                f"page_size must be an integer 1-{MAX_PAGE_SIZE}")
        if not 1 <= page_size <= MAX_PAGE_SIZE:
            raise ValueError(
                f"page_size must be an integer 1-{MAX_PAGE_SIZE}")
        url = (f"{DRAW_BASE}/WinGo/{game_code}/GetHistoryIssuePage.json"
               f"?pageSize={page_size}&pageNo=1")
        for attempt in range(1, REQUEST_ATTEMPTS + 1):
            try:
                response = self.session.get(url, timeout=self.timeout)
            except requests.RequestException as exc:
                logger.debug("WinGo history request error attempt=%s error=%s",
                             attempt, type(exc).__name__)
                if attempt < REQUEST_ATTEMPTS:
                    self._backoff(attempt)
                continue
            if response.ok:
                try:
                    data = response.json()
                except ValueError:
                    logger.debug("WinGo history returned invalid JSON")
                    return None
                return cast(Dict[str, Any], data) if isinstance(data, dict) else None
            logger.debug("WinGo history request failed status=%s attempt=%s",
                         response.status_code, attempt)
            # Only retry transient failures; 4xx (except 429) will not heal.
            if response.status_code != 429 and response.status_code < 500:
                return None
            if attempt < REQUEST_ATTEMPTS:
                self._backoff(attempt, response)
        return None

    def extract_draws(self, payload: Optional[Mapping[str, Any]]) -> List[Dict[str, Any]]:
        """Extract normalized draw rows; primary colour is derived from
        the number via wingo.NUMBER_COLOR_MAP (5=Green, 0=Red; Violet is
        the secondary colour of both -- see wingo.get_colors) so every
        layer agrees."""
        result: List[Dict[str, Any]] = []
        if not isinstance(payload, Mapping):
            return result
        data_block_raw = payload.get("data", {})
        if not isinstance(data_block_raw, Mapping):
            return result
        rows_raw = data_block_raw.get("list", [])
        if not isinstance(rows_raw, list):
            return result
        seen_periods = set()
        for row in rows_raw:
            if not isinstance(row, Mapping):
                continue
            issue = row.get("issueNumber") or row.get("period")
            if issue in (None, "") or str(issue) in seen_periods:
                continue
            try:
                number_int = validate_number(row.get("number"))
            except ValueError:
                continue
            seen_periods.add(str(issue))
            result.append({
                "period": str(issue),
                "number": number_int,
                "color": get_color(number_int),
            })
        return result


def create_sample_data(length: int = 120, seed: int = 42) -> List[int]:
    """Deterministic pseudo-random draws for explicit offline/demo mode only."""
    rng = random.Random(seed)
    return [rng.randint(0, 9) for _ in range(max(10, length))]
