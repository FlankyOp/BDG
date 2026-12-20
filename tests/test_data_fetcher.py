import unittest

import requests

from data_fetcher import DataFetcher


class FakeResponse:
    def __init__(self, status=200, payload=None, headers=None):
        self.status_code = status
        self.ok = 200 <= status < 300
        self._payload = payload or {}
        self.headers = headers or {}

    def json(self):
        return self._payload


class FakeSession:
    def __init__(self, outcomes):
        self.outcomes = list(outcomes)
        self.calls = 0

    def get(self, url, timeout=None):
        self.calls += 1
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


def make_fetcher(outcomes):
    sleeps = []
    fetcher = DataFetcher(session=FakeSession(outcomes),
                          sleep=sleeps.append, jitter=lambda: 0.0)
    return fetcher, sleeps


class TestDataFetcher(unittest.TestCase):
    def test_extract_draws_normalises_and_dedupes(self):
        fetcher, _ = make_fetcher([])
        payload = {"data": {"list": [
            {"issueNumber": "100", "number": "1", "color": "Red"},
            {"issueNumber": "100", "number": 1},
            {"period": "99", "number": 5},
            {"issueNumber": "98", "number": 42},
            {"issueNumber": "", "number": 3},
            "junk",
        ]}}
        rows = fetcher.extract_draws(payload)
        # Primary colour derived from number (1=Green, 5=Green+Violet)
        # even if upstream said Red.
        self.assertEqual(rows, [
            {"period": "100", "number": 1, "color": "Green"},
            {"period": "99", "number": 5, "color": "Green"},
        ])
        self.assertEqual(fetcher.extract_draws(None), [])
        self.assertEqual(fetcher.extract_draws({"data": []}), [])

    def test_page_size_invalid_raises_value_error(self):
        fetcher, _ = make_fetcher([])
        for bad in (0, -1, 501, 3.9, 10.0, True, "10", None):
            with self.assertRaises(ValueError):
                fetcher.fetch_past_draws(game_code="WinGo_1M", page_size=bad)
        self.assertEqual(fetcher.session.calls, 0)  # never hit network

    def test_backoff_on_429_then_success(self):
        payload = {"data": {"list": []}}
        fetcher, sleeps = make_fetcher([
            FakeResponse(429, headers={"Retry-After": "2"}),
            FakeResponse(200, payload),
        ])
        self.assertEqual(
            fetcher.fetch_past_draws(game_code="WinGo_1M", page_size=10),
            payload)
        self.assertEqual(len(sleeps), 1)
        self.assertGreaterEqual(sleeps[0], 2.0)

    def test_no_retry_on_404_and_unknown_game(self):
        fetcher, sleeps = make_fetcher([FakeResponse(404)])
        self.assertIsNone(fetcher.fetch_past_draws(game_code="WinGo_1M"))
        self.assertEqual(fetcher.session.calls, 1)
        self.assertEqual(sleeps, [])
        self.assertIsNone(fetcher.fetch_past_draws(game_code="Nope"))

    def test_network_errors_exhaust_to_none(self):
        fetcher, sleeps = make_fetcher(
            [requests.ConnectionError("x")] * 3)
        self.assertIsNone(fetcher.fetch_past_draws(game_code="WinGo_1M"))
        self.assertEqual(fetcher.session.calls, 3)
        self.assertEqual(len(sleeps), 2)
        self.assertLess(sleeps[0], sleeps[1])  # exponential


if __name__ == "__main__":
    unittest.main()
