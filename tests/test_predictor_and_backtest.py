import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent
                       / "bdg_predictor" / "tools"))
import backtest  # noqa: E402
from predictor import Predictor  # noqa: E402
from wingo import get_color, get_size  # noqa: E402

DRAWS = [3, 7, 1, 9, 0, 5, 2, 8, 4, 6] * 12


class TestPredictor(unittest.TestCase):
    def test_output_shape_and_honest_labelling(self):
        result = Predictor(DRAWS, period="100").generate_prediction()
        self.assertFalse(result["calibrated"])
        self.assertIn("uncalibrated", result["disclaimer"])
        for slot in ("primary_prediction", "alternative_prediction",
                     "backup_prediction"):
            entry = result[slot]
            self.assertIn(entry["number"], range(10))
            self.assertEqual(entry["color"], get_color(entry["number"]))
            self.assertEqual(entry["size"], get_size(entry["number"]))
            self.assertFalse(entry["calibrated"])
            self.assertIn("score", entry)
        self.assertNotIn("best_bet", result["summary"])

    def test_rejects_empty_and_out_of_range(self):
        with self.assertRaises(ValueError):
            Predictor([])
        with self.assertRaises(ValueError):
            Predictor([1, 99])


class TestBacktest(unittest.TestCase):
    def test_baselines_on_fixture_near_chance(self):
        report = backtest.run_backtest(
            backtest.fixture_draws(300), warmup=50,
            predictors={k: v for k, v in backtest.PREDICTORS.items()
                        if k != "model"})
        for name, stats in report.items():
            self.assertEqual(stats["sample_size"], 250, name)
            self.assertLess(stats["top1_hit_rate"], 0.25, name)
            self.assertLess(stats["top3_hit_rate"], 0.5, name)

    def test_backtest_disables_global_checkpoint(self):
        # Future-data leak guard: BDG_DISABLE_CHECKPOINT must be set
        # while predictors run, and restored afterwards.
        import os
        seen = []

        def spy(history):
            seen.append(os.environ.get("BDG_DISABLE_CHECKPOINT"))
            return [0, 1, 2]

        previous = os.environ.pop("BDG_DISABLE_CHECKPOINT", None)
        try:
            backtest.run_backtest([1] * 60, warmup=50,
                                  predictors={"spy": spy})
            self.assertTrue(seen and all(v == "1" for v in seen))
            self.assertNotIn("BDG_DISABLE_CHECKPOINT", os.environ)
        finally:
            if previous is not None:
                os.environ["BDG_DISABLE_CHECKPOINT"] = previous

    def test_walk_forward_uses_only_history(self):
        seen_lengths = []

        def spy(history):
            seen_lengths.append(len(history))
            return [0, 1, 2]

        backtest.run_backtest([1] * 60, warmup=50,
                              predictors={"spy": spy})
        self.assertEqual(seen_lengths, list(range(50, 60)))


if __name__ == "__main__":
    unittest.main()
