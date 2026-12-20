"""Regression tests for the second re-review blockers/majors (offline)."""
import http.client
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "bdg_predictor"))

DASHBOARD = (ROOT / "bdg_predictor/dashboard.html").read_text(encoding="utf-8")


def extract_js(text, marker):
    start = text.index(marker)
    brace = text.index("{", start)
    depth = 0
    for i in range(brace, len(text)):
        depth += {"{": 1, "}": -1}.get(text[i], 0)
        if depth == 0:
            return text[start:i + 1]
    raise AssertionError(marker)


def run_node(script):
    proc = subprocess.run(["node", "-e", script], capture_output=True,
                          text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout.strip().splitlines()[-1])


@unittest.skipUnless(shutil.which("node"), "node not available")
class DashboardXssTests(unittest.TestCase):
    def test_server_size_colour_never_rendered(self):
        self.assertNotIn("bestEntry.size", DASHBOARD)
        self.assertNotIn("bestEntry.color", DASHBOARD)
        self.assertIn("size:          SIZE_MAP[bestNumber]", DASHBOARD)
        self.assertIn("color:         COLOR_FULL_MAP[bestNumber]", DASHBOARD)
        self.assertNotIn("api_confirm", DASHBOARD)
        self.assertNotIn("location.search", DASHBOARD)
        self.assertIn("escapeHtml(String(d.issueNumber)", DASHBOARD)

    def test_query_api_never_consulted(self):
        # API origin comes only from operator config / stored setting /
        # loopback default; query strings are not an input at all.
        script = (extract_js(DASHBOARD, "function validatedApiBase") + "\n"
                  + extract_js(DASHBOARD, "function resolveModelApi") + "\n"
                  "console.log(JSON.stringify(["
                  "resolveModelApi('', ''),"
                  "resolveModelApi('https://operator.example', ''),"
                  "resolveModelApi('', 'http://127.0.0.1:9999'),"
                  "resolveModelApi('javascript:alert(1)', 'ftp://x')]));")
        self.assertEqual(run_node(script), [
            "http://127.0.0.1:8787", "https://operator.example",
            "http://127.0.0.1:9999", "http://127.0.0.1:8787"])

    def test_clamp_and_next_period(self):
        script = (extract_js(DASHBOARD, "function clampPct") + "\n"
                  + extract_js(DASHBOARD, "function nextPeriod") + "\n"
                  + extract_js(DASHBOARD, "function normalisePeriod") + "\n"
                  "console.log(JSON.stringify([clampPct(250), clampPct(-5),"
                  "clampPct('x'), nextPeriod('20260317100011227'),"
                  "nextPeriod('20260317100019999'),"
                  "nextPeriod('20261231100019999'),"
                  "normalisePeriod('00123')]));")
        self.assertEqual(run_node(script), [
            100, 0, None, "20260317100011228", "20260318100010001",
            "20270101100010001", "123"])

    def test_generation_token_and_exact_period_evaluation(self):
        self.assertIn("fetchSeq", DASHBOARD)
        self.assertIn("targetPeriod", DASHBOARD)
        self.assertIn("normalisePeriod(d.issueNumber) === "
                      "normalisePeriod(activePred.targetPeriod)", DASHBOARD)
        self.assertIn("predRetryTimer", DASHBOARD)
        self.assertIn("counts.Violet", DASHBOARD)


class FirestoreTests(unittest.TestCase):
    def test_period_num_written_and_dedupe(self):
        import firebase_client
        from tests.test_firebase_client import FakeClient, FakeDoc
        client = FakeClient()
        self.assertTrue(firebase_client.push_draw_to_firestore(
            "00123", 7, "Green", "Big", game_code="WinGo_1M", client=client))
        self.assertEqual(client.writes[0][1]["period_num"], 123)
        docs = [FakeDoc({"number": 1, "period": "100"}),
                FakeDoc({"number": 2, "period": "0100",
                         "game_code": "WinGo_1M", "period_num": 100}),
                FakeDoc({"number": 3, "period": "99",
                         "game_code": "WinGo_1M", "period_num": 99})]
        self.assertEqual(
            firebase_client._numbers_from_docs(docs, game_code=None), [2, 3])

    def test_index_and_firebase_json(self):
        idx = json.loads((ROOT / "firestore.indexes.json").read_text())
        fields = idx["indexes"][0]["fields"]
        self.assertEqual([f["fieldPath"] for f in fields],
                         ["game_code", "period_num"])
        fb = json.loads((ROOT / "firebase.json").read_text())
        self.assertEqual(fb["firestore"]["indexes"], "firestore.indexes.json")


class CoreLogicTests(unittest.TestCase):
    def test_nanb_partial_and_confidence(self):
        from pattern_detector import PatternDetector
        def detect(chrono):
            return PatternDetector(list(reversed(chrono)))._detect_nAnB_pattern()
        # RR GG RR G -> partial B run continues Green.
        result = detect([2, 2, 1, 1, 2, 2, 1])
        self.assertEqual(result["type"], "2A2B")
        self.assertEqual(result["next_color"], "Green")
        self.assertTrue(result["in_progress"])
        # Single completed segment is not high confidence.
        single = detect([2, 2, 1, 1])
        self.assertNotEqual(single["confidence"], "high")
        self.assertLessEqual(single["strength"], 0.64)
        # Two full cycles earn high confidence.
        two = detect([2, 2, 1, 1, 2, 2, 1, 1])
        self.assertEqual(two["confidence"], "high")
        self.assertEqual(two["next_color"], "Red")

    def test_period_normalisation_and_missing_colour(self):
        from main import PredictionEngine
        rows = [{"period": "001"}, {"period": "2"}]
        self.assertEqual(PredictionEngine._find_period_row(rows, "1"),
                         {"period": "001"})
        self.assertEqual(PredictionEngine._color_tokens(""), [])
        self.assertEqual(PredictionEngine._color_tokens(None), [])

    def test_predictor_next_period_rollover(self):
        from predictor import Predictor
        p = Predictor([1, 2, 3], period="20261231100019999")
        self.assertEqual(p._calculate_next_period(), "20270101100010001")
        p2 = Predictor([1, 2, 3], period="20260317100011227")
        self.assertEqual(p2._calculate_next_period(), "20260317100011228")

    def test_backtest_isolation_stash_restore(self):
        import sequence_model
        fake = mock.Mock()
        fake.checkpoint_loaded = False
        fake.is_ready = True
        fake.trained_draws = 100
        fake.model_path = "models/test.pt"
        with mock.patch.object(sequence_model, "_GLOBAL_MODEL", fake), \
                mock.patch.object(sequence_model, "_STASHED_MODEL", None), \
                mock.patch.dict(os.environ, {"BDG_DISABLE_CHECKPOINT": "1"}):
            isolated = sequence_model.get_global_model()
            self.assertIsNot(isolated, fake)
            self.assertIs(sequence_model._STASHED_MODEL, fake)
            with mock.patch.dict(os.environ, {}, clear=True):
                restored = sequence_model.get_global_model()
            self.assertIs(restored, fake)
            self.assertIsNone(sequence_model._STASHED_MODEL)

    def _fake_live_model(self, trained=100):
        fake = mock.Mock()
        fake.checkpoint_loaded = trained > 0
        fake.checkpoint_disabled = False
        fake.is_ready = trained > 20
        fake.trained_draws = trained
        fake.model_path = "/tmp/bdg-nonexistent-lstm.pt"
        return fake

    def test_lstm_recall_during_isolation_keeps_stash(self):
        import sequence_model
        fake = self._fake_live_model()
        with mock.patch.object(sequence_model, "_GLOBAL_MODEL", fake), \
                mock.patch.object(sequence_model, "_STASHED_MODEL", None), \
                mock.patch.dict(os.environ,
                                {"BDG_DISABLE_CHECKPOINT": "1"}):
            isolated = sequence_model.get_global_model()
            self.assertIsNot(isolated, fake)
            self.assertIs(sequence_model._STASHED_MODEL, fake)
            # Training during isolation must not make the next call
            # stash the isolated model over the live one.
            isolated.trained_draws = 100
            again = sequence_model.get_global_model()
            self.assertIs(again, isolated)
            self.assertIs(sequence_model._STASHED_MODEL, fake)
            with mock.patch.dict(os.environ, {}, clear=True):
                restored = sequence_model.get_global_model()
            self.assertIs(restored, fake)
            self.assertIsNone(sequence_model._STASHED_MODEL)

    def test_lstm_explicit_isolated_and_untrained_live_stash(self):
        import sequence_model
        fake = self._fake_live_model(trained=0)
        with mock.patch.object(sequence_model, "_GLOBAL_MODEL", fake), \
                mock.patch.object(sequence_model, "_STASHED_MODEL", None), \
                mock.patch.dict(os.environ, {}, clear=True):
            isolated = sequence_model.get_global_model(isolated=True)
            self.assertIsNot(isolated, fake)
            self.assertTrue(isolated.checkpoint_disabled)
            self.assertIs(sequence_model._STASHED_MODEL, fake)
            self.assertIs(
                sequence_model.get_global_model(isolated=True), isolated)
            self.assertIs(sequence_model.get_global_model(), fake)
            self.assertIsNone(sequence_model._STASHED_MODEL)

    def test_lstm_isolated_first_then_live_replaces_placeholder(self):
        import sequence_model
        with mock.patch.object(sequence_model, "_GLOBAL_MODEL", None), \
                mock.patch.object(sequence_model, "_STASHED_MODEL", None), \
                mock.patch.dict(os.environ,
                                {"BDG_DISABLE_CHECKPOINT": "1"}):
            isolated = sequence_model.get_global_model(
                "/tmp/bdg-nonexistent-lstm.pt")
            self.assertTrue(isolated.checkpoint_disabled)
            with mock.patch.dict(os.environ, {}, clear=True):
                live = sequence_model.get_global_model()
            self.assertIsNot(live, isolated)
            self.assertFalse(live.checkpoint_disabled)

    def test_lstm_concurrent_isolation_single_stash_and_instance(self):
        import sequence_model
        import types
        fake = self._fake_live_model()
        created = []

        def factory(path, **_kwargs):
            import time as _time
            _time.sleep(0.02)  # widen any race window
            model = types.SimpleNamespace(
                checkpoint_loaded=False, checkpoint_disabled=False,
                is_ready=False, trained_draws=0, model_path=path)
            created.append(model)
            return model

        with mock.patch.object(sequence_model, "_GLOBAL_MODEL", fake), \
                mock.patch.object(sequence_model, "_STASHED_MODEL", None), \
                mock.patch.object(sequence_model, "DeepSequenceModel",
                                  side_effect=factory), \
                mock.patch.dict(os.environ, {}, clear=True):
            barrier = threading.Barrier(8)
            results, errors = [], []

            def call_isolated():
                try:
                    barrier.wait(timeout=5)
                    results.append(
                        sequence_model.get_global_model(isolated=True))
                except Exception as exc:  # pragma: no cover
                    errors.append(exc)

            threads = [threading.Thread(target=call_isolated)
                       for _ in range(8)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=10)
            self.assertEqual(errors, [])
            self.assertEqual(len(created), 1)
            self.assertTrue(all(r is results[0] for r in results))
            self.assertIs(sequence_model._STASHED_MODEL, fake)
            # Concurrent restore: everyone gets the live model back.
            results.clear()
            barrier = threading.Barrier(8)

            def call_live():
                try:
                    barrier.wait(timeout=5)
                    results.append(sequence_model.get_global_model())
                except Exception as exc:  # pragma: no cover
                    errors.append(exc)

            threads = [threading.Thread(target=call_live)
                       for _ in range(8)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=10)
            self.assertEqual(errors, [])
            self.assertTrue(all(r is fake for r in results))
            self.assertIsNone(sequence_model._STASHED_MODEL)

    def test_collector_pruning_covers_oversized_window(self):
        from multi_game_collector import GameModeCollector
        collector = GameModeCollector.__new__(GameModeCollector)
        collector.backfill_window = 20
        collector._last_window_size = 100
        from collections import OrderedDict
        collector.seen_periods = OrderedDict(
            (str(i), None) for i in range(150))
        collector._prune_seen_periods()
        self.assertEqual(len(collector.seen_periods), 150)


class FrontendTests(unittest.TestCase):
    def test_host_port_validation_and_csp(self):
        import start_frontend
        self.assertFalse(start_frontend.host_header_allowed(
            "localhost:99999", "127.0.0.1"))
        self.assertFalse(start_frontend.host_header_allowed(
            "localhost:abc", "127.0.0.1"))
        self.assertTrue(start_frontend.host_header_allowed(
            "[::1]:8000", "127.0.0.1"))
        server = start_frontend.create_server("127.0.0.1", 0)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            conn.request("GET", "/dashboard.html")
            resp = conn.getresponse()
            resp.read()
            self.assertIn("default-src 'self'",
                          resp.getheader("Content-Security-Policy") or "")
            conn.close()
        finally:
            server.shutdown()
            server.server_close()

    def test_ipv6_server_class_selected(self):
        import start_frontend
        try:
            server = start_frontend.create_server("::1", 0)
        except OSError:
            self.skipTest("IPv6 loopback unavailable")
        try:
            self.assertIsInstance(server, start_frontend.FrontendServerV6)
        finally:
            server.server_close()


if __name__ == "__main__":
    unittest.main()
