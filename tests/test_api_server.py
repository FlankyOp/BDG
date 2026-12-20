import http.client
import json
import os
import threading
import unittest
from unittest import mock

import model_api_server as api


class FakeFetcher:
    rows = []

    def fetch_past_draws(self, game_code=None, page_size=None):
        return {"data": {"list": list(self.rows)}}

    def extract_draws(self, payload):
        return [{"period": str(1000 - i), "number": n,
                 "color": "ignored"} for i, n in enumerate(self.rows)]


class ApiTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = api.BDGServer(("127.0.0.1", 0), api.BDGHandler)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever,
                                      daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        FakeFetcher.rows = []
        patcher = mock.patch.object(api, "DataFetcher", FakeFetcher)
        patcher.start()
        self.addCleanup(patcher.stop)
        env = mock.patch.dict(os.environ, {}, clear=False)
        env.start()
        self.addCleanup(env.stop)
        for var in ("DISCORD_NOTIFY_TOKEN",
                    "DISCORD_NOTIFY_ENABLED", "ALLOWED_ORIGINS"):
            os.environ.pop(var, None)

    def request(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        payload = json.dumps(body) if body is not None else None
        conn.request(method, path, body=payload, headers=headers or {})
        response = conn.getresponse()
        raw = response.read()
        conn.close()
        return response.status, dict(response.getheaders()), \
            json.loads(raw) if raw else {}

    def test_health_and_validation(self):
        status, _, body = self.request("GET", "/health")
        self.assertEqual(status, 200)
        self.assertTrue(body["read_only"])
        status, _, _ = self.request("GET", "/api/history?pageSize=abc")
        self.assertEqual(status, 400)
        status, _, _ = self.request("GET", "/api/history?pageSize=99999")
        self.assertEqual(status, 400)
        status, _, _ = self.request("GET", "/api/history?game=Nope")
        self.assertEqual(status, 400)

    def test_page_size_alias_and_consistent_400(self):
        status, _, _ = self.request("GET", "/api/history?page_size=10")
        self.assertEqual(status, 200)
        for path in ("/api/history?page_size=abc",
                     "/api/history?pageSize=1.5",
                     "/health?pageSize=abc"):
            status, _, _ = self.request("GET", path)
            self.assertEqual(status, 400, path)

    def test_cors_only_allowlisted_origin(self):
        _, headers, _ = self.request(
            "GET", "/health", headers={"Origin": "https://evil.example"})
        self.assertNotIn("Access-Control-Allow-Origin", headers)
        _, headers, _ = self.request(
            "GET", "/health", headers={"Origin": "http://127.0.0.1:8000"})
        self.assertEqual(headers.get("Access-Control-Allow-Origin"),
                         "http://127.0.0.1:8000")

    def test_prediction_insufficient_data_is_not_mock(self):
        FakeFetcher.rows = [1, 2, 3]
        status, _, body = self.request("GET", "/api/advanced/predict")
        self.assertEqual(status, 503)
        self.assertEqual(body["status"], "insufficient_data")
        self.assertNotIn("top3", body)

    def test_prediction_success_is_labelled_uncalibrated(self):
        FakeFetcher.rows = [3, 7, 1, 9, 0, 5, 2, 8, 4, 6] * 10
        status, _, body = self.request(
            "GET", "/api/advanced/predict?game=WinGo_1M")
        self.assertEqual(status, 200)
        self.assertFalse(body["calibrated"])
        self.assertEqual(len(body["top3"]), 3)
        self.assertIn("score", body["top3"][0])

    def test_stats_never_fabricated(self):
        with mock.patch.dict("sys.modules", {}):
            pass
        import firebase_client
        with mock.patch.object(firebase_client, "get_hit_miss_summary",
                               return_value={}):
            status, _, body = self.request("GET", "/api/stats?game=WinGo_1M")
        # Same insufficient-data convention as predict: HTTP 503.
        self.assertEqual(status, 503)
        self.assertEqual(body["status"], "insufficient_data")
        self.assertIsNone(body["data"])
        self.assertEqual(body["sample_size"], 0)


    def test_discord_notify_disabled_by_default(self):
        status, _, _ = self.request(
            "POST", "/api/notify/discord",
            {"period": "1", "pred_data": {}})
        self.assertEqual(status, 403)

    def test_discord_notify_requires_notify_token(self):
        os.environ["DISCORD_NOTIFY_ENABLED"] = "true"
        # Enabled but no DISCORD_NOTIFY_TOKEN configured -> 503.
        status, _, _ = self.request(
            "POST", "/api/notify/discord",
            {"period": "1", "pred_data": {}})
        self.assertEqual(status, 503)
        os.environ["DISCORD_NOTIFY_TOKEN"] = "fixture-token"
        status, _, _ = self.request(
            "POST", "/api/notify/discord",
            {"period": "1", "pred_data": {}})
        self.assertEqual(status, 401)

    def test_post_internal_error_is_generic_500_json(self):
        os.environ["DISCORD_NOTIFY_ENABLED"] = "true"
        os.environ["DISCORD_NOTIFY_TOKEN"] = "fixture-token"
        with mock.patch.object(
                api.BDGHandler, "_serve_discord_notify",
                side_effect=RuntimeError("boom-secret-detail")):
            status, _, body = self.request(
                "POST", "/api/notify/discord",
                {"period": "1", "pred_data": {}},
                headers={"Authorization": "Bearer fixture-token"})
        self.assertEqual(status, 500)
        self.assertEqual(body, {"status": "error", "error": "internal error"})

    def test_parse_page_size_and_bind(self):
        self.assertEqual(api.parse_page_size(None), 100)
        with self.assertRaises(ValueError):
            api.parse_page_size("0")
        with mock.patch.dict(os.environ, {"PORT": "9999"}, clear=False):
            os.environ.pop("HOST", None)
            self.assertEqual(api.resolve_bind(), ("0.0.0.0", 9999))
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("PORT", None)
            os.environ.pop("HOST", None)
            self.assertEqual(api.resolve_bind(), ("127.0.0.1", 8787))


if __name__ == "__main__":
    unittest.main()
