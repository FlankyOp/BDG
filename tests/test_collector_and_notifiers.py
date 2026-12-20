import os
import unittest
from collections import OrderedDict
from unittest import mock

import multi_game_collector as collector_module
from core.discord_notifier import build_alert_payload, send_prediction_alert
import telegram_sender


class FakeFetcher:
    def __init__(self, rows):
        self.rows = rows

    def fetch_past_draws(self, game_code=None, page_size=None):
        assert page_size and page_size > 1, "collector must fetch a window"
        return {"rows": self.rows}

    def extract_draws(self, payload):
        return list(payload["rows"])


class TestCollector(unittest.TestCase):
    def test_backfill_dedupes_and_retries_failures(self):
        rows = [{"period": str(p), "number": p % 10}
                for p in (105, 104, 103)]  # newest-first
        stored = []
        attempts = {"103": 0}

        def fake_push(period, number, color, size, game_code=None):
            attempts[period] = attempts.get(period, 0) + 1
            if period == "103" and attempts[period] == 1:
                return False  # transient failure: must be retried
            stored.append((period, game_code))
            return True

        with mock.patch.object(collector_module, "DataFetcher",
                               lambda: FakeFetcher(rows)), \
             mock.patch.object(collector_module.firebase_client,
                               "push_draw_to_firestore", fake_push):
            collector = collector_module.GameModeCollector("WinGo_1M")
            self.assertEqual(collector.collect(), 2)   # 103 failed
            self.assertEqual(collector.collect(), 1)   # retry succeeds
            self.assertEqual(collector.collect(), 0)   # all seen now
        self.assertEqual([p for p, _ in stored], ["104", "105", "103"])
        self.assertIsInstance(collector.seen_periods, OrderedDict)
        # LRU order: oldest-seen first, refreshed on re-encounter.
        self.assertEqual(list(collector.seen_periods), ["103", "104", "105"])
        self.assertTrue(all(g == "WinGo_1M" for _, g in stored))


class TestNotifiers(unittest.TestCase):
    def test_discord_noop_without_env_and_no_everyone(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("DISCORD_WEBHOOK_URL", None)
            os.environ.pop("DISCORD_ALERT_MENTION", None)
            self.assertFalse(send_prediction_alert(
                "WinGo_1M", "12345678", {"number": 7, "color": "Green"}))
            payload = build_alert_payload(
                "WinGo_1M", "12345678",
                {"number": 7, "color": "Green", "confidence": "0.90"})
        text = str(payload)
        self.assertNotIn("@everyone", text)
        self.assertNotIn("SURE SHOT", text.upper().replace("NOT A", ""))
        self.assertIn("uncalibrated", text)
        self.assertEqual(payload["allowed_mentions"], {"parse": []})

    def test_telegram_noop_without_env(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("TELEGRAM_BOT_TOKEN", None)
            os.environ.pop("TELEGRAM_CHAT_ID", None)
            self.assertFalse(telegram_sender.send_prediction({}))


if __name__ == "__main__":
    unittest.main()
