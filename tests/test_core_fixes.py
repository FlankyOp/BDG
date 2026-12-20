"""Offline regression tests for core fixes (colour semantics, sample
gating, exact-period hit/miss, collector dedupe, nAnB, Counter path,
Firestore history).  Fakes/mocks only -- no network, no credentials.
"""
import contextlib
import io
import os
import sys
import tempfile
import unittest
from collections import OrderedDict
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "bdg_predictor"))
os.environ.setdefault("BDG_LOG_DIR", "/tmp/bdg-test-logs")
for _var in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID", "DISCORD_WEBHOOK_URL"):
    os.environ.pop(_var, None)

import firebase_client  # noqa: E402
import main as main_module  # noqa: E402
import multi_game_collector as collector_module  # noqa: E402
from data_fetcher import DataFetcher  # noqa: E402
from pattern_detector import PatternDetector  # noqa: E402
from probability_engine import ProbabilityEngine  # noqa: E402
from wingo import (NUMBER_COLOR_MAP, NUMBER_COLORS, color_matches,  # noqa: E402
                   get_color, get_colors, validate_number)


class TestColourSemantics(unittest.TestCase):
    def test_primary_map_and_full_colours(self):
        self.assertEqual(NUMBER_COLOR_MAP, {
            0: "Red", 1: "Green", 2: "Red", 3: "Green", 4: "Red",
            5: "Green", 6: "Red", 7: "Green", 8: "Red", 9: "Green"})
        self.assertEqual(get_color(5), "Green")
        self.assertEqual(get_color(0), "Red")
        self.assertEqual(get_colors(0), ("Red", "Violet"))
        self.assertEqual(get_colors(5), ("Green", "Violet"))
        for n in (1, 2, 3, 4, 6, 7, 8, 9):
            self.assertEqual(get_colors(n), (NUMBER_COLOR_MAP[n],))
            self.assertEqual(NUMBER_COLORS[n], get_colors(n))

    def test_color_matches(self):
        self.assertTrue(color_matches("Violet", 0))
        self.assertTrue(color_matches("Violet", 5))
        for n in (1, 2, 3, 4, 6, 7, 8, 9):
            self.assertFalse(color_matches("Violet", n))
        self.assertTrue(color_matches("Red", 0))
        self.assertFalse(color_matches("Red", 5))
        self.assertTrue(color_matches("Green", 5))
        self.assertFalse(color_matches("Green", 0))
        self.assertFalse(color_matches("Blue", 5))
        self.assertFalse(color_matches(None, 5))

    def test_validate_number_rejects_bool_and_float(self):
        for bad in (True, False, 3.9, 3.0, -1, 10, "3.5", None):
            with self.assertRaises(ValueError):
                validate_number(bad)
        self.assertEqual(validate_number(7), 7)
        self.assertEqual(validate_number("7"), 7)

    def test_page_size_contract(self):
        fetcher = DataFetcher(session=mock.Mock())
        for bad in (0, -1, 501, 3.9, 10.0, True, "10", None):
            with self.assertRaises(ValueError):
                fetcher.fetch_past_draws(game_code="WinGo_1M", page_size=bad)
        fetcher.session.get.assert_not_called()


class TestProbabilityVioletAndCounter(unittest.TestCase):
    def _engine(self, next_color):
        patterns = {"color_patterns": {"nAnB_pattern": {
            "type": "2A2B", "strength": 0.8, "next_color": next_color}}}
        return ProbabilityEngine([1, 2, 3, 4, 6, 7, 8, 9], patterns)

    def test_violet_is_own_family_hitting_0_and_5(self):
        engine = self._engine("Violet")
        self.assertGreater(engine.calculate_color_weight(0), 0)
        self.assertGreater(engine.calculate_color_weight(5), 0)
        self.assertEqual(engine.calculate_color_weight(2), 0)  # Red only
        self.assertEqual(engine.calculate_color_weight(1), 0)  # Green only

    def test_red_and_green_dual_colour(self):
        red = self._engine("Red")
        self.assertGreater(red.calculate_color_weight(0), 0)
        self.assertEqual(red.calculate_color_weight(5), 0)
        green = self._engine("Green")
        self.assertGreater(green.calculate_color_weight(5), 0)
        self.assertEqual(green.calculate_color_weight(0), 0)

    def test_counter_path_fft_cycle(self):
        # Regression: calculate_cycle_weight used Counter without an
        # import (NameError) on the FFT/seasonality branch.
        patterns = {
            "cycles": [{"strength": 0.9, "next_number": 9, "pattern": [9]}],
            "seasonality": {"detected": True, "strength": 0.5,
                            "period": 2, "next_peak_offset": 0},
        }
        engine = ProbabilityEngine([1, 1, 2, 1, 3, 1, 4, 1], patterns)
        self.assertEqual(engine.calculate_cycle_weight(1), 1.0)
        self.assertGreater(engine.calculate_confidence_score(1), 0)


class TestNAnB(unittest.TestCase):
    def _next_color(self, chrono_numbers):
        # PatternDetector takes newest-first draws.
        detector = PatternDetector(list(reversed(chrono_numbers)))
        result = detector._detect_nAnB_pattern()
        return result

    def test_2a2b_next_colour_restarts_cycle(self):
        # Chronological ...R R G G -> next is Red (cycle restarts),
        # regardless of total window length (old code inverted this
        # when len(window) % 4 == 0).
        cases = [
            [2, 2, 1, 1],
            [1, 2, 1, 2, 2, 2, 1, 1],
            [1, 2, 3, 4, 6, 7, 8, 9, 2, 2, 1, 1],
            [3, 7, 2, 2, 1, 1],
        ]
        for chrono in cases:
            result = self._next_color(chrono)
            self.assertEqual(result["type"], "2A2B", chrono)
            self.assertEqual(result["next_color"], "Red", chrono)

    def test_2a2b_green_first(self):
        result = self._next_color([1, 1, 2, 2])  # G G R R -> next Green
        self.assertEqual(result["type"], "2A2B")
        self.assertEqual(result["next_color"], "Green")

    def test_3a3b_and_1a1b(self):
        result = self._next_color([2, 2, 2, 1, 1, 1])  # RRRGGG -> Red
        self.assertEqual(result["type"], "3A3B")
        self.assertEqual(result["next_color"], "Red")
        result = self._next_color([4, 3, 2, 1])  # chrono R G R G -> next Red
        self.assertEqual(result["type"], "1A1B")
        self.assertEqual(result["next_color"], "Red")

    def test_rrg_partial_detected(self):
        # Chrono R R G: partial 2A2B, Green continues to complete it.
        for chrono in ([2, 2, 1], [1, 2, 2, 1], [3, 2, 2, 1]):
            result = self._next_color(chrono)
            self.assertEqual(result["type"], "2A2B", chrono)
            self.assertEqual(result["next_color"], "Green", chrono)
            self.assertTrue(result["in_progress"], chrono)
            self.assertEqual(result["confidence"], "low", chrono)
            self.assertLessEqual(result["strength"], 0.60, chrono)
        result = self._next_color([1, 1, 2])  # G G R -> Red continues
        self.assertEqual(result["type"], "2A2B")
        self.assertEqual(result["next_color"], "Red")

    def test_repeated_1a1b_confidence_capped(self):
        for repeats in (2, 3, 6, 12):
            chrono = [2, 1] * repeats  # R G R G ... -> next Red
            result = self._next_color(chrono)
            self.assertEqual(result["type"], "1A1B", repeats)
            self.assertEqual(result["next_color"], "Red", repeats)
            self.assertNotEqual(result["confidence"], "high", repeats)
            self.assertLessEqual(result["strength"], 0.70, repeats)
        # A single alternation is not a 1A1B pattern at all.
        self.assertIsNone(self._next_color([2, 1, 2])["type"])
        self.assertIsNone(self._next_color([2, 2, 1, 2])["type"])


# ---------------------------------------------------------------- main.py

class FakePredictor:
    last_isolated = "unset"

    def __init__(self, draws, period, weight_profile=None, isolated=None):
        self.period = period
        FakePredictor.last_isolated = isolated
        self.probability_engine = mock.Mock()
        self.probability_engine.get_weight_components.return_value = {
            "trend": 0.1, "frequency": 0.1, "cycle": 0.1,
            "streak": 0.1, "noise": 0.1, "sequence": 0.1}

    def generate_prediction(self):
        return {
            "primary_prediction": {"number": 5, "color": "Green",
                                   "size": "Big", "accuracy": 0.5},
            "alternative_prediction": {"number": 0, "color": "Red",
                                       "size": "Small", "accuracy": 0.4},
            "backup_prediction": {"number": 7, "color": "Green",
                                  "size": "Big", "accuracy": 0.3},
            "next_period": str(int(self.period) + 1),
            "timestamp": "2026-01-01T00:00:00",
        }

    def format_output(self, prediction):
        return "fake prediction"


def _rows(start=200, count=15):
    return [{"period": str(start - i), "number": i % 10,
             "color": get_color(i % 10), "size": "Small"}
            for i in range(count)]


class TestMainHelpAndSampleGating(unittest.TestCase):
    def test_help_prints_and_exits(self):
        for argv in (["--help"], ["-h"]):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                with self.assertRaises(SystemExit) as ctx:
                    main_module.main(argv)
            self.assertEqual(ctx.exception.code, 0)
            self.assertIn("usage:", out.getvalue())
            self.assertIn("--sample", out.getvalue())

    def test_parse_args(self):
        args = main_module.parse_args(
            ["--sample", "-c", "--interval=5", "--max-runs=2"])
        self.assertTrue(args.sample)
        self.assertTrue(args.continuous)
        self.assertEqual(args.interval, 5)
        self.assertEqual(args.max_runs, 2)
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                main_module.parse_args(["--interval=0"])

    def test_sample_mode_no_external_writes(self):
        engine = main_module.PredictionEngine(use_sample_data=True)
        with tempfile.TemporaryDirectory() as tmp:
            engine.results_file = os.path.join(tmp, "predictions.json")
            engine.learning_file = os.path.join(tmp, "weights.json")
            engine.pending_feedback = {
                "target_period": "201", "primary": 5, "alternative": 0,
                "backup": 7,
                "components": {5: {"trend": 1.0}, 0: {}, 7: {}}}
            before = dict(engine.learning_profile)
            with mock.patch.object(main_module, "Predictor", FakePredictor), \
                 mock.patch.object(main_module, "send_prediction") as telegram, \
                 mock.patch.object(main_module, "get_global_model") as lstm, \
                 mock.patch.object(main_module.firebase_client,
                                   "push_prediction") as push_pred, \
                 mock.patch.object(main_module.firebase_client,
                                   "push_game_state") as push_state, \
                 mock.patch.object(main_module.firebase_client,
                                   "push_hit_miss_status") as push_hm, \
                 mock.patch.object(main_module.firebase_client,
                                   "push_draw_to_firestore") as push_draw, \
                 mock.patch.object(main_module.firebase_client,
                                   "fetch_firestore_history") as fetch_hist:
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    prediction = engine.run_single_prediction()
            self.assertIsNotNone(prediction)
            self.assertTrue(prediction["sample_data"])
            self.assertIs(FakePredictor.last_isolated, True)
            self.assertEqual(prediction["data_source"], "sample")
            self.assertIn("SAMPLE", out.getvalue())
            for called in (telegram, lstm, push_pred, push_state, push_hm,
                           push_draw, fetch_hist):
                called.assert_not_called()
            self.assertEqual(engine.learning_profile, before)
            self.assertFalse(os.path.exists(engine.results_file))
            self.assertFalse(os.path.exists(engine.learning_file))

    def test_live_mode_still_writes_and_scores_exact_period(self):
        engine = main_module.PredictionEngine(use_sample_data=False)
        rows = _rows(start=200)
        engine._fetch_latest_draw_rows = lambda: list(rows)
        # Pending target is period 199 (second row); latest is 200.
        engine.pending_status_eval = {
            "target_period": "199",
            "predicted": {"primary": {"number": 1, "color": "Green",
                                      "size": "Small"}}}
        with mock.patch.object(main_module, "Predictor", FakePredictor), \
             mock.patch.object(main_module, "send_prediction") as telegram, \
             mock.patch.object(main_module, "lstm_import_ok", False), \
             mock.patch.object(engine, "_save_prediction") as save, \
             mock.patch.object(main_module.firebase_client,
                               "push_prediction") as push_pred, \
             mock.patch.object(main_module.firebase_client,
                               "push_game_state") as push_state, \
             mock.patch.object(main_module.firebase_client,
                               "push_hit_miss_status") as push_hm, \
             mock.patch.object(main_module.firebase_client,
                               "push_draw_to_firestore") as push_draw:
            with contextlib.redirect_stdout(io.StringIO()):
                prediction = engine.run_single_prediction()
        self.assertFalse(prediction["sample_data"])
        self.assertIsNone(FakePredictor.last_isolated)
        telegram.assert_called_once()
        push_pred.assert_called_once()
        push_state.assert_called_once()
        push_draw.assert_called_once()
        save.assert_called_once()
        # Scored against exact target row 199, not latest 200.
        push_hm.assert_called_once()
        status = push_hm.call_args[0][1]
        self.assertEqual(status["actual_period"], "199")
        self.assertEqual(status["status"]["number"], "HIT")


class TestHitMissPeriods(unittest.TestCase):
    def _engine(self, target="100", color="Violet", number=5):
        engine = main_module.PredictionEngine(use_sample_data=True)
        engine.pending_status_eval = {
            "target_period": target,
            "predicted": {
                "primary": {"number": number, "color": color, "size": "Big"},
                "alternative": {"number": 0, "color": "Red", "size": "Small"},
                "backup": {"number": 5, "color": "Green", "size": "Big"}}}
        return engine

    def test_exact_match_scores_dual_colour(self):
        engine = self._engine()
        result = engine._evaluate_pending_status(5, "100", "Green")
        self.assertEqual(result["status"]["color"], "HIT")   # Violet hits 5
        self.assertEqual(result["actual"]["color_tokens"], ["Green", "Violet"])
        self.assertEqual(result["candidates"]["alternative"]["color"], "MISS")
        self.assertEqual(result["candidates"]["backup"]["color"], "HIT")
        self.assertIsNone(engine.pending_status_eval)

    def test_waiting_keeps_pending(self):
        engine = self._engine()
        self.assertIsNone(engine._evaluate_pending_status(5, "99", "Green"))
        self.assertIsNotNone(engine.pending_status_eval)

    def test_passed_period_expires_unscored(self):
        engine = self._engine()
        self.assertIsNone(engine._evaluate_pending_status(5, "101", "Green"))
        self.assertIsNone(engine.pending_status_eval)

    def test_missing_target_expires_unscored(self):
        engine = self._engine(target=None)
        self.assertIsNone(engine._evaluate_pending_status(5, "100", "Green"))
        self.assertIsNone(engine.pending_status_eval)

    def test_feedback_period_gating(self):
        engine = main_module.PredictionEngine(use_sample_data=False)
        engine.pending_feedback = {
            "target_period": "100", "primary": 5, "alternative": 0,
            "backup": 7, "components": {5: {"trend": 1.0}, 0: {}, 7: {}}}
        before = dict(engine.learning_profile)
        with mock.patch.object(engine, "_save_learning_profile"):
            engine._apply_feedback(5, actual_period="99")   # waiting
            self.assertIsNotNone(engine.pending_feedback)
            engine._apply_feedback(5, actual_period="101")  # expired
            self.assertIsNone(engine.pending_feedback)
        self.assertEqual(engine.learning_profile, before)


# ------------------------------------------------------------- env loader

class TestEnvLoaderEscapesAndExport(unittest.TestCase):
    def _load(self, text):
        import env_loader
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, ".env")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(text)
            with mock.patch.dict(os.environ, {}, clear=False):
                for key in list(os.environ):
                    if key.startswith("BDG_X_") or key == "export":
                        del os.environ[key]
                return env_loader.load_dotenv(path)

    def test_escaped_quote_and_export_whitespace(self):
        applied = self._load(
            'export\tBDG_X_TAB=tabbed\n'
            'export  BDG_X_SPACES=spaced\n'
            'BDG_X_ESC="a\\"b"\n'
            'BDG_X_BSLASH="a\\\\"\n'
            'export=not-a-prefix\n'
            'BDG_X_AFTER=ok\n')
        self.assertEqual(applied["BDG_X_TAB"], "tabbed")
        self.assertEqual(applied["BDG_X_SPACES"], "spaced")
        self.assertEqual(applied["BDG_X_ESC"], 'a"b')
        self.assertEqual(applied["BDG_X_BSLASH"], "a\\")
        self.assertEqual(applied["export"], "not-a-prefix")
        self.assertEqual(applied["BDG_X_AFTER"], "ok")

    def test_multiline_inner_lines_cannot_leak(self):
        # export<TAB> prefix and an escaped quote on the opening
        # line: the value is still open, so the assignment-looking
        # inner line is inside the quoted value, not a variable.
        applied = self._load(
            'export\tBDG_X_MULTI="a\\"b\n'
            'BDG_X_INJECTED=evil\n'
            'still inside"\n'
            'BDG_X_AFTER=ok\n')
        self.assertNotIn("BDG_X_MULTI", applied)
        self.assertNotIn("BDG_X_INJECTED", applied)
        self.assertEqual(applied["BDG_X_AFTER"], "ok")

    def test_multiline_single_quote_with_export_tab(self):
        applied = self._load(
            "export\tBDG_X_MULTI='open\n"
            "BDG_X_INJECTED=evil\n"
            "'\n"
            "BDG_X_AFTER=ok\n")
        self.assertNotIn("BDG_X_INJECTED", applied)
        self.assertEqual(applied["BDG_X_AFTER"], "ok")


# ------------------------------------------------------------- collector

class _WindowFetcher:
    def __init__(self):
        self.rows = []

    def fetch_past_draws(self, game_code=None, page_size=None):
        return {"rows": self.rows}

    def extract_draws(self, payload):
        return list(payload["rows"])


class TestCollectorDedupePruning(unittest.TestCase):
    def test_pruning_never_restores_seen_draws(self):
        fetcher = _WindowFetcher()
        stored = []

        def fake_push(period, number, color, size, game_code=None):
            stored.append(period)
            return True

        with mock.patch.object(collector_module, "DataFetcher",
                               lambda: fetcher), \
             mock.patch.object(collector_module.firebase_client,
                               "push_draw_to_firestore", fake_push):
            collector = collector_module.GameModeCollector("WinGo_1M")
            collector.backfill_window = 3  # capacity = 12
            self.assertIsInstance(collector.seen_periods, OrderedDict)
            # Slide a 3-draw window forward one period at a time,
            # well past capacity; pruning must never re-store.
            for latest in range(3, 40):
                fetcher.rows = [{"period": str(p), "number": p % 10}
                                for p in (latest, latest - 1, latest - 2)]
                collector.collect()
                self.assertLessEqual(len(collector.seen_periods), 12)
                for p in (latest, latest - 1, latest - 2):
                    self.assertIn(str(p), collector.seen_periods)
            # Re-polling the same window stores nothing.
            self.assertEqual(collector.collect(), 0)
        self.assertEqual(len(stored), len(set(stored)))
        self.assertEqual(stored, [str(p) for p in range(1, 40)])

    def test_prune_evicts_oldest_only(self):
        with mock.patch.object(collector_module, "DataFetcher",
                               lambda: _WindowFetcher()):
            collector = collector_module.GameModeCollector("WinGo_1M")
        collector.backfill_window = 3
        for p in range(20):
            collector.seen_periods[str(p)] = None
        collector._prune_seen_periods()
        self.assertEqual(list(collector.seen_periods),
                         [str(p) for p in range(8, 20)])


# -------------------------------------------------------------- Firestore

class _FakeDoc:
    def __init__(self, data):
        self._data = data

    def to_dict(self):
        return self._data


class _FakeSnapshot:
    def __init__(self, data):
        self._data = data
        self.exists = data is not None

    def to_dict(self):
        return self._data


class _FakeDocRef:
    def __init__(self, client, doc_id):
        self.client, self.doc_id = client, doc_id

    def get(self):
        return _FakeSnapshot(self.client.store.get(self.doc_id))

    def set(self, data, merge=False):
        self.client.writes.append((self.doc_id, dict(data), merge))
        if merge and self.doc_id in self.client.store:
            self.client.store[self.doc_id].update(data)
        else:
            self.client.store[self.doc_id] = dict(data)


class _FakeQuery:
    def __init__(self, client):
        self.client = client

    def where(self, field, op, value):
        self.client.calls.append(("where", field, op, value))
        return self

    def order_by(self, field, direction=None):
        self.client.calls.append(("order_by", field, direction))
        return self

    def limit(self, n):
        self.client.calls.append(("limit", n))
        return self

    def get(self):
        if self.client.error is not None:
            raise self.client.error
        return [_FakeDoc(d) for d in self.client.docs]

    def document(self, doc_id):
        return _FakeDocRef(self.client, doc_id)


class _FakeFirestore:
    def __init__(self, docs=(), error=None):
        self.docs = list(docs)
        self.error = error
        self.calls, self.writes, self.store = [], [], {}

    def collection(self, name):
        self.calls.append(("collection", name))
        return _FakeQuery(self)


class TestFirestoreHistory(unittest.TestCase):
    def test_ordering_by_period_numeric_desc_missing_ts_ok(self):
        client = _FakeFirestore(docs=[
            {"number": 1, "period": "99", "game_code": "WinGo_1M"},
            {"number": 2, "period": "1000", "game_code": "WinGo_1M"},
            {"number": 3, "period": "100", "game_code": "WinGo_1M"},
        ])  # no ts anywhere: legacy docs still count
        draws = firebase_client.fetch_firestore_history(
            limit=10, game_code="WinGo_1M", client=client)
        self.assertEqual(draws, [2, 3, 1])  # 1000 > 100 > 99 numerically
        order = [c for c in client.calls if c[0] == "order_by"][0]
        self.assertEqual(order[1], "period_num")
        self.assertIn("DESC", str(order[2]))

    def test_legacy_missing_game_code_skipped_when_filtered(self):
        docs = [
            {"number": 1, "period": "102", "game_code": "WinGo_1M"},
            {"number": 2, "period": "101"},  # legacy, no game_code
            {"number": 3, "period": "100", "game_code": "WinGo_5M"},
        ]
        filtered = firebase_client.fetch_firestore_history(
            game_code="WinGo_1M", client=_FakeFirestore(docs))
        self.assertEqual(filtered, [1])
        unfiltered = firebase_client.fetch_firestore_history(
            client=_FakeFirestore(docs))
        self.assertEqual(unfiltered, [1, 2, 3])

    def test_index_error_surfaces_distinctly(self):
        client = _FakeFirestore(error=Exception(
            "FAILED_PRECONDITION: The query requires an index. "
            "You can create it here: https://console.firebase.google.com/"))
        with self.assertRaises(firebase_client.FirestoreIndexError):
            firebase_client.fetch_firestore_history(
                game_code="WinGo_1M", client=client)

    def test_ordinary_error_returns_empty(self):
        client = _FakeFirestore(error=Exception("network unavailable"))
        self.assertEqual(firebase_client.fetch_firestore_history(
            game_code="WinGo_1M", client=client), [])

    def test_duplicate_write_preserves_original_ts(self):
        client = _FakeFirestore()
        self.assertTrue(firebase_client.push_draw_to_firestore(
            "123", 5, "Violet", "Big", game_code="WinGo_1M", client=client))
        stored = client.store["WinGo_1M_123"]
        self.assertEqual(stored["color"], "Green")  # canonical primary
        original_ts = stored["ts"]
        self.assertTrue(firebase_client.push_draw_to_firestore(
            "123", 5, "Green", "Big", game_code="WinGo_1M", client=client))
        self.assertEqual(client.store["WinGo_1M_123"]["ts"], original_ts)
        _doc_id, second_payload, merge = client.writes[1]
        self.assertTrue(merge)
        self.assertNotIn("ts", second_payload)

    def test_push_rejects_bool_float_number(self):
        client = _FakeFirestore()
        self.assertFalse(firebase_client.push_draw_to_firestore(
            "123", True, "Green", "Small", client=client))
        self.assertFalse(firebase_client.push_draw_to_firestore(
            "124", 3.9, "Green", "Small", client=client))
        self.assertEqual(client.writes, [])


if __name__ == "__main__":
    unittest.main()
