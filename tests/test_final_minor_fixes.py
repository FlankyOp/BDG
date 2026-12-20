"""Final minor-fix regressions: CI docker assert, Host port parsing,
notify payload validation, stats insufficient-data shape/legacy counts,
strict pageSize/PORT parsing, and stale-name/doc removal.

Offline only: in-process servers on ephemeral loopback ports, fakes
for Firebase/Discord, and the CI image-assert heredoc simulated
against a fake file tree (no Docker required).
"""
import http.client
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

import model_api_server as api
import start_frontend
from core import discord_notifier

ROOT = Path(__file__).resolve().parent.parent
CI_YML = (ROOT / ".github" / "workflows" / "ci.yml").read_text(
    encoding="utf-8")
README = (ROOT / "README.md").read_text(encoding="utf-8")


class CiDockerAssertTests(unittest.TestCase):
    def test_docker_run_attaches_stdin_for_heredoc(self):
        # Without -i the heredoc never reaches python and the
        # secret-pattern assert is a silent no-op.
        self.assertIn("docker run --rm -i --entrypoint python", CI_YML)

    def test_logs_dir_not_flagged_but_log_files_are(self):
        dir_patterns = CI_YML.split("dir_patterns = [", 1)[1].split("]", 1)[0]
        code = "\n".join(line for line in dir_patterns.splitlines()
                          if not line.strip().startswith("#"))
        self.assertNotIn('"logs"', code)
        self.assertIn('"*.log"', CI_YML)

    def test_assert_logic_against_fake_tree(self):
        # Extract the shipped heredoc and run it against a fake /app.
        script = CI_YML.split("bdg:test - <<'PY'", 1)[1].split("\n          PY", 1)[0]
        # Dedent the YAML block scalar indentation.
        lines = [line[10:] if line.startswith("          ") else line
                 for line in script.splitlines()]
        script = "\n".join(lines)
        with tempfile.TemporaryDirectory() as tmp:
            app = Path(tmp)
            (app / "logs").mkdir()
            (app / "bdg_predictor" / "logs").mkdir(parents=True)
            (app / ".env.example").write_text("NAME=\n")
            (app / "bdg_predictor" / "dashboard.html").write_text("ok")
            run = lambda: subprocess.run(  # noqa: E731
                [sys.executable, "-c",
                 script.replace('"/app"', repr(str(app)))
                       .replace('"/app/.env.example"',
                                repr(str(app / ".env.example")))],
                capture_output=True, text=True, timeout=30)
            clean = run()
            self.assertEqual(clean.returncode, 0, clean.stdout + clean.stderr)
            self.assertIn("image clean", clean.stdout)
            (app / "bdg_predictor" / "logs" / "app.log").write_text("x")
            (app / ".env").write_text("x")
            dirty = run()
            self.assertEqual(dirty.returncode, 1)
            self.assertIn("app.log", dirty.stdout)
            self.assertIn(".env", dirty.stdout)
            bad_lines = dirty.stdout.splitlines()[1:]
            self.assertEqual(len(bad_lines), 2, dirty.stdout)
            self.assertFalse(any(line.endswith("logs/")
                                 for line in bad_lines), dirty.stdout)


class HostPortTests(unittest.TestCase):
    def test_unicode_and_huge_ports_rejected_without_crash(self):
        allowed = start_frontend.host_header_allowed
        for host in ("localhost:²", "localhost:١٢٣", "localhost:８０",
                     "localhost:" + "9" * 5000, "localhost:0",
                     "localhost:65536", "localhost:", "[::1]:²",
                     "[::1]:" + "9" * 100):
            self.assertFalse(allowed(host, "127.0.0.1"), host[:40])
        self.assertTrue(allowed("localhost:8000", "127.0.0.1"))
        self.assertTrue(allowed("[::1]:8000", "127.0.0.1"))


class StrictParsingTests(unittest.TestCase):
    def test_page_size_strict(self):
        for raw in ("1_0", "+10", " 10", "10 ", "١٠", "9" * 100, "10\n"):
            with self.assertRaises(ValueError, msg=repr(raw)):
                api.parse_page_size(raw)
        self.assertEqual(api.parse_page_size("10"), 10)
        self.assertEqual(api.parse_page_size(10), 10)

    def test_invalid_port_env_raises_clean_value_error(self):
        for raw in ("abc", "1_0", "+10", "0", "65536", "9" * 100, "-1"):
            with mock.patch.dict(os.environ, {"PORT": raw}, clear=False):
                os.environ.pop("HOST", None)
                with self.assertRaises(ValueError, msg=raw):
                    api.resolve_bind()
        with mock.patch.dict(os.environ, {"PORT": "8787"}, clear=False):
            os.environ.pop("HOST", None)
            self.assertEqual(api.resolve_bind(), ("0.0.0.0", 8787))
        with self.assertRaises(ValueError):
            api.resolve_bind(port=70000)

    def test_invalid_port_cli_exits_without_traceback(self):
        for script, env in (
                ("bdg_predictor/model_api_server.py", {"PORT": "abc"}),
                ("bdg_predictor/start_frontend.py",
                 {"FRONTEND_PORT": "abc"})):
            proc = subprocess.run(
                [sys.executable, script, "--no-open"]
                if "frontend" in script else [sys.executable, script],
                cwd=ROOT, env={**os.environ, **env},
                capture_output=True, text=True, timeout=30)
            self.assertNotEqual(proc.returncode, 0, script)
            self.assertNotIn("Traceback", proc.stderr, script)
            self.assertIn("must be an integer", proc.stderr, script)


class _ApiCase(unittest.TestCase):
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

    def request(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        conn.request(method, path,
                     body=json.dumps(body) if body is not None else None,
                     headers=headers or {})
        resp = conn.getresponse()
        raw = resp.read()
        conn.close()
        return resp.status, json.loads(raw) if raw else {}


class NotifyValidationTests(_ApiCase):
    def setUp(self):
        env = mock.patch.dict(os.environ, {
            "DISCORD_NOTIFY_ENABLED": "true",
            "DISCORD_NOTIFY_TOKEN": "fixture-token"}, clear=False)
        env.start()
        self.addCleanup(env.stop)
        self.headers = {"Authorization": "Bearer fixture-token"}

    def test_pred_data_must_be_object_with_bounded_scalars(self):
        bad_bodies = [
            {"period": "1", "pred_data": [1, 2]},
            {"period": "1", "pred_data": "x"},
            {"period": "1", "pred_data": 7},
            {"period": "1", "pred_data": {"pattern": "x" * 201}},
            {"period": "1", "pred_data": {"color": "x" * 65}},
            {"period": "1", "pred_data": {"number": {"nested": 1}}},
            {"period": "1", "pred_data": {"number": [7]}},
            {"period": {"x": 1}, "pred_data": {}},
            {"period": "x" * 65, "pred_data": {}},
            {"game": 7, "period": "1", "pred_data": {}},
        ]
        with mock.patch.object(discord_notifier, "send_prediction_alert",
                               return_value=True) as send:
            for body in bad_bodies:
                status, payload = self.request(
                    "POST", "/api/notify/discord", body, self.headers)
                self.assertEqual(status, 400, body)
                self.assertEqual(payload["status"], "error")
            send.assert_not_called()

    def test_valid_notify_drops_unknown_keys(self):
        with mock.patch.object(discord_notifier, "send_prediction_alert",
                               return_value=True) as send:
            status, payload = self.request(
                "POST", "/api/notify/discord",
                {"game": "WinGo_1M", "period": "123",
                 "pred_data": {"number": 7, "size": "Big",
                               "evil": "x" * 5000}},
                self.headers)
        self.assertEqual(status, 200)
        self.assertTrue(payload["sent"])
        send.assert_called_once_with(
            "WinGo_1M", "123", {"number": 7, "size": "Big"})

    def test_validate_notify_payload_unit(self):
        game, period, pred = api.validate_notify_payload(
            {"period": 42, "pred_data": None})
        self.assertEqual((game, period, pred), ("WinGo_1M", "42", {}))
        with self.assertRaises(ValueError):
            api.validate_notify_payload({"pred_data": {"confidence": True}})


class StatsTests(_ApiCase):
    def stats(self, summary):
        import firebase_client
        with mock.patch.object(firebase_client, "get_hit_miss_summary",
                               return_value=summary):
            return self.request("GET", "/api/stats?game=WinGo_1M")

    def test_insufficient_data_matches_predict_convention(self):
        status, body = self.stats({})
        self.assertEqual(status, 503)
        self.assertEqual(body["status"], "insufficient_data")
        self.assertIsNone(body["data"])
        self.assertEqual(body["sample_size"], 0)
        self.assertFalse(body["calibrated"])
        self.assertIn("error", body)

    def test_legacy_counts_without_total(self):
        status, body = self.stats({
            "number_hit": 4, "number_miss": 6,
            "color_hit": 5, "color_miss": 5,
            "size_hit": 3, "size_miss": 7})
        self.assertEqual(status, 200)
        self.assertEqual(body["sample_size"], 10)
        self.assertEqual(body["data"]["total_predictions"], 10)

    def test_stale_total_and_scored_fields(self):
        status, body = self.stats({
            "total_predictions": 2, "number_scored": 12,
            "color_hit": 1, "color_miss": 1})
        self.assertEqual(status, 200)
        self.assertEqual(body["sample_size"], 12)
        self.assertEqual(body["data"]["total_predictions"], 12)

    def test_sample_size_helper_junk(self):
        self.assertEqual(api.stats_sample_size(
            {"total_predictions": "15"}), 15)
        self.assertEqual(api.stats_sample_size(
            {"total_predictions": True, "number_hit": "x"}), 0)
        self.assertEqual(api.stats_sample_size({}), 0)


class StaleNameAndDocTests(unittest.TestCase):
    def test_sure_shot_alias_removed(self):
        self.assertFalse(hasattr(discord_notifier, "send_sure_shot_alert"))
        self.assertTrue(hasattr(discord_notifier, "send_prediction_alert"))

    def test_readme_no_stale_firebase_web_config_claim(self):
        self.assertNotIn("web config in the dashboard is a", README)
        self.assertIn("dashboard contains no Firebase", README)


if __name__ == "__main__":
    unittest.main()
