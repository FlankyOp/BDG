"""
Multi-Game Mode Collector
Automatically collects data from all 4 game modes (30S, 1M, 3M, 5M)
and stores to Firebase without manual switching.

Deploy to Railway.app for 24/7 collection without PC running.
"""

import logging
import threading
import time
import os
from collections import OrderedDict
from typing import Dict, List, Optional, Any
from datetime import datetime

try:  # Load .env before config-reading imports below (no override).
    from env_loader import load_dotenv
    load_dotenv()
except ImportError:
    pass

import firebase_client
from data_fetcher import DataFetcher
from pattern_detector import ColorMapper, SizeMapper
from wingo import validate_number
from config import Config

logger = logging.getLogger(__name__)

# All 4 game modes to poll
GAME_MODES = [
    "WinGo_30S",
    "WinGo_1M",
    "WinGo_3M",
    "WinGo_5M",
]

# Polling intervals (seconds) - match game duration
POLLING_INTERVALS = {
    "WinGo_30S": 30,
    "WinGo_1M": 60,
    "WinGo_3M": 180,
    "WinGo_5M": 300,
}


class GameModeCollector:
    """Collects data from a single game mode and stores to Firebase."""
    
    def __init__(self, game_code: str):
        self.game_code = game_code
        self.interval = POLLING_INTERVALS.get(game_code, 60)
        self.data_fetcher = DataFetcher()
        self.last_period = None
        # OrderedDict as an LRU set: insertion order = recency, so
        # pruning drops the oldest periods and never a recent one
        # still inside the fetched backfill window (a plain set's
        # arbitrary slice could drop recent periods and re-store them).
        self.seen_periods: "OrderedDict[str, None]" = OrderedDict()
        try:
            _window = int(os.getenv("COLLECTOR_BACKFILL_WINDOW", "20"))
        except ValueError:
            _window = 20
        # DataFetcher.page_size contract is 1..500.
        self.backfill_window = max(1, min(500, _window))
        self._last_window_size = 0
        self.running = False
        self._stop_event = threading.Event()
        logger.info(f"[{game_code}] Collector initialized (interval={self.interval}s)")
    
    def _fetch_recent_draws(self) -> List[Dict[str, Any]]:
        """Fetch a window (not just the latest) so downtime can backfill."""
        try:
            data = self.data_fetcher.fetch_past_draws(
                game_code=self.game_code, page_size=self.backfill_window)
            if not data:
                return []
            return self.data_fetcher.extract_draws(data)
        except Exception as e:
            logger.warning(f"[{self.game_code}] Fetch failed: {e}")
            return []

    def _fetch_latest_draw(self) -> Optional[Dict[str, Any]]:
        rows = self._fetch_recent_draws()
        return rows[0] if rows else None

    def _store_to_firebase(self, draw_row: Dict[str, Any]) -> bool:
        """Store one draw; returns True only if Firestore accepted it."""
        try:
            number = validate_number(draw_row.get("number"))
            period = str(draw_row.get("period", ""))
            if not period:
                logger.warning(f"[{self.game_code}] Invalid draw row: {draw_row!r}")
                return False
            ok = firebase_client.push_draw_to_firestore(
                period=period,
                number=number,
                color=ColorMapper.get_color(number),
                size=SizeMapper.get_size(number),
                game_code=self.game_code,
            )
            if ok:
                logger.info(f"[{self.game_code}] Stored: period={period}, number={number}")
            return bool(ok)
        except ValueError:
            logger.warning(f"[{self.game_code}] Invalid draw row: {draw_row!r}")
            return False
        except Exception as e:
            logger.error(f"[{self.game_code}] Firebase store failed: {e}")
            return False

    def collect(self) -> int:
        """Backfill every unseen period in the fetched window, oldest first.

        Periods are only marked seen after a successful store, so a
        transient Firebase failure is retried on the next poll instead of
        being silently dropped. Returns the number stored.
        """
        rows = self._fetch_recent_draws()  # newest-first from the API
        self._last_window_size = len(rows)
        stored = 0
        for draw in reversed(rows):
            period = str(draw.get("period", ""))
            if not period:
                continue
            if period in self.seen_periods:
                # Still in the fetched window: refresh recency so
                # pruning can never evict it and cause a re-store.
                self.seen_periods.move_to_end(period)
                continue
            if self._store_to_firebase(draw):
                self.seen_periods[period] = None
                self.last_period = period
                stored += 1
        self._prune_seen_periods()
        return stored

    def _prune_seen_periods(self) -> None:
        """Bound dedupe memory, evicting oldest periods first.

        Capacity is 4x the backfill window, and periods still in the
        current window were just move_to_end()-refreshed, so pruning
        never evicts a period the next poll could re-fetch -- seen
        draws are never re-stored because of pruning.
        """
        # If the API returns more rows than the requested window, the
        # capacity must still cover every row just refreshed.
        capacity = max(self.backfill_window * 4,
                       self._last_window_size * 2,
                       self.backfill_window)
        while len(self.seen_periods) > capacity:
            self.seen_periods.popitem(last=False)

    def run(self) -> None:
        self.running = True
        self._stop_event.clear()
        logger.info(f"[{self.game_code}] Polling started (every {self.interval}s)")
        while self.running and not self._stop_event.is_set():
            started = time.monotonic()
            try:
                self.collect()
            except Exception as e:
                logger.error(f"[{self.game_code}] Collection error: {e}")
            elapsed = time.monotonic() - started
            # Sleep only the remainder of the interval to avoid drift.
            self._stop_event.wait(max(1.0, self.interval - elapsed))

    def stop(self) -> None:
        self.running = False
        self._stop_event.set()
        logger.info(f"[{self.game_code}] Polling stopped")

class MultiGameCollector:
    """Manages collection from all game modes in parallel threads."""
    
    def __init__(self):
        self.collectors: Dict[str, GameModeCollector] = {
            game_code: GameModeCollector(game_code)
            for game_code in GAME_MODES
        }
        self.threads: Dict[str, threading.Thread] = {}
        logger.info("MultiGameCollector initialized")
    
    def start_all(self) -> None:
        """Start polling all game modes in parallel."""
        logger.info("=" * 60)
        logger.info("MULTI-GAME COLLECTOR STARTED")
        logger.info("=" * 60)
        logger.info(f"Polling {len(GAME_MODES)} game modes:")
        for game_code in GAME_MODES:
            logger.info(f"  • {game_code} (every {POLLING_INTERVALS[game_code]}s)")
        logger.info("=" * 60)
        
        for game_code, collector in self.collectors.items():
            thread = threading.Thread(target=collector.run, daemon=True)
            thread.start()
            self.threads[game_code] = thread
            logger.info(f"[{game_code}] Thread started")
        
        logger.info("All collectors running! Data accumulating in Firebase...")
    
    def stop_all(self) -> None:
        """Stop all collectors."""
        logger.info("Stopping all collectors...")
        for collector in self.collectors.values():
            collector.stop()
        
        for thread in self.threads.values():
            thread.join(timeout=5)
        
        logger.info("All collectors stopped")
    
    def get_status(self) -> Dict[str, Any]:
        """Get status of all collectors."""
        return {
            game_code: {
                "running": collector.running,
                "last_period": collector.last_period,
                "interval": collector.interval,
            }
            for game_code, collector in self.collectors.items()
        }


def main():
    """Start multi-game collection."""
    try:  # .env for entry-point runs (already loaded at import; idempotent).
        from env_loader import load_dotenv
        load_dotenv()
    except ImportError:
        pass
    # Configure logging
    logging.basicConfig(
        level=logging.INFO,
        format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
        handlers=[
            logging.StreamHandler(),
        ]
    )
    
    # Initialize Firebase
    if not firebase_client.init_firebase():
        logger.error("Firebase initialization failed!")
        return
    
    logger.info("Firebase initialized successfully")
    
    # Start all collectors
    collector = MultiGameCollector()
    collector.start_all()
    
    try:
        # Keep running
        while True:
            time.sleep(60)
            status = collector.get_status()
            logger.info(f"Status: {status}")
    except KeyboardInterrupt:
        logger.info("Interrupted by user")
        collector.stop_all()


if __name__ == "__main__":
    main()
