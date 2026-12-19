#!/usr/bin/env python3
"""Honest, time-ordered backtest scaffold. Local/fixture data only.

Usage:
  python bdg_predictor/tools/backtest.py --fixture
  python bdg_predictor/tools/backtest.py --input draws.json
  python bdg_predictor/tools/backtest.py --input draws.csv

Input: JSON list of numbers (oldest-first), JSON list of {"number": n}
rows, or CSV with a `number` column. This script never contacts BDG,
Firebase, Discord or any betting service.

Method: expanding-window walk-forward. For each step after `--warmup`
draws, predictors see only earlier draws. Baselines (uniform, most
frequent, last-number repeat) are reported next to the model so a
"good" hit rate can be judged against chance: number top-1 chance is
10%, top-3 is 30%, size/colour roughly 50%/50% (colour base rates vary
because 0 and 5 are dual-colour in the real game).

Until this is run on a large real history, model scores must be treated
as uncalibrated. A fixture run proves the harness works, nothing more.

Checkpoint isolation (future-data leak guard): the live predictor can
load a global LSTM checkpoint trained on draws *after* the backtest
window, which would contaminate walk-forward evaluation. Backtest
therefore forces ``BDG_DISABLE_CHECKPOINT=1`` for the duration of every
run (see ``run_backtest``/``main``): ``sequence_model`` then neither
loads nor saves the on-disk checkpoint, and a checkpoint-loaded
singleton already present in the process is replaced with a fresh
untrained model. There is deliberately no flag to re-enable it here.
"""
import argparse
import contextlib
import csv
import json
import os
import random
import sys
from collections import Counter
from pathlib import Path
from typing import Callable, Dict, List, Sequence

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from wingo import get_color, get_size  # noqa: E402


def load_draws(path: str) -> List[int]:
    text = Path(path).read_text()
    if path.endswith(".csv"):
        rows = list(csv.DictReader(text.splitlines()))
        return [int(r["number"]) for r in rows]
    data = json.loads(text)
    if isinstance(data, dict):
        data = data.get("draws") or data.get("list") or []
    draws = []
    for item in data:
        draws.append(int(item["number"]) if isinstance(item, dict) else int(item))
    return draws


def fixture_draws(n: int = 300, seed: int = 7) -> List[int]:
    """Deterministic uniform-random draws: expected result is chance."""
    rng = random.Random(seed)
    return [rng.randint(0, 9) for _ in range(n)]


def _uniform(history: Sequence[int]) -> List[int]:
    return [0, 1, 2]


def _most_frequent(history: Sequence[int]) -> List[int]:
    counts = Counter(history)
    return [n for n, _ in sorted(counts.items(),
                                  key=lambda kv: (-kv[1], kv[0]))[:3]]


def _repeat_last(history: Sequence[int]) -> List[int]:
    last = history[-1]
    return [last, (last + 1) % 10, (last + 2) % 10]


@contextlib.contextmanager
def checkpoint_isolation():
    """Force BDG_DISABLE_CHECKPOINT=1, restoring the prior value after.

    Must wrap any predictor use: the flag is read when the global
    LSTM model is created/used, so setting it only at import time
    would be too late if live code already loaded a checkpoint.
    """
    previous = os.environ.get("BDG_DISABLE_CHECKPOINT")
    os.environ["BDG_DISABLE_CHECKPOINT"] = "1"
    try:
        yield
    finally:
        if previous is None:
            os.environ.pop("BDG_DISABLE_CHECKPOINT", None)
        else:
            os.environ["BDG_DISABLE_CHECKPOINT"] = previous


def _model(history: Sequence[int]) -> List[int]:
    # Predictor expects newest-first. Checkpoint isolation is also
    # enforced here so calling PREDICTORS["model"] directly (outside
    # run_backtest) cannot leak a future-trained checkpoint either.
    from predictor import Predictor
    with checkpoint_isolation():
        result = Predictor(list(reversed(history))).generate_prediction()
    picks = []
    for slot in ("primary_prediction", "alternative_prediction",
                 "backup_prediction"):
        entry = result.get(slot)
        if entry:
            picks.append(int(entry["number"]))
    return picks


PREDICTORS: Dict[str, Callable[[Sequence[int]], List[int]]] = {
    "uniform_baseline": _uniform,
    "most_frequent_baseline": _most_frequent,
    "repeat_last_baseline": _repeat_last,
    "model": _model,
}


def run_backtest(draws: Sequence[int], warmup: int = 50,
                 predictors=None) -> Dict[str, Dict[str, float]]:
    """Walk-forward evaluation. `draws` must be oldest-first.

    Runs under checkpoint isolation (BDG_DISABLE_CHECKPOINT=1) so no
    predictor can load the global LSTM checkpoint trained on later
    draws; the previous environment value is restored afterwards.
    """
    if any(not (0 <= int(d) <= 9) for d in draws):
        raise ValueError("draws must be integers 0-9")
    predictors = predictors or PREDICTORS
    stats = {name: Counter() for name in predictors}
    with checkpoint_isolation():
        return _run_walk_forward(draws, warmup, predictors, stats)


def _run_walk_forward(draws, warmup, predictors, stats):
    for i in range(warmup, len(draws)):
        history, actual = draws[:i], int(draws[i])
        for name, fn in predictors.items():
            picks = fn(history)
            if not picks:
                continue
            s = stats[name]
            s["n"] += 1
            s["top1"] += int(picks[0] == actual)
            s["top3"] += int(actual in picks[:3])
            s["size"] += int(get_size(picks[0]) == get_size(actual))
            s["color"] += int(get_color(picks[0]) == get_color(actual))
    report = {}
    for name, s in stats.items():
        n = s["n"]
        report[name] = {
            "sample_size": n,
            "top1_hit_rate": round(s["top1"] / n, 4) if n else 0.0,
            "top3_hit_rate": round(s["top3"] / n, 4) if n else 0.0,
            "size_hit_rate": round(s["size"] / n, 4) if n else 0.0,
            "color_hit_rate": round(s["color"] / n, 4) if n else 0.0,
        }
    return report


def main() -> int:
    # Set before any predictor import/use in this process as well;
    # run_backtest additionally scopes/restores it for library callers.
    os.environ["BDG_DISABLE_CHECKPOINT"] = "1"
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", help="JSON/CSV file of draws, oldest-first")
    parser.add_argument("--fixture", action="store_true",
                        help="run on deterministic uniform-random fixture data")
    parser.add_argument("--warmup", type=int, default=50)
    parser.add_argument("--no-model", action="store_true",
                        help="baselines only (faster)")
    # Note: the global LSTM checkpoint is always disabled during a
    # backtest (BDG_DISABLE_CHECKPOINT=1, forced by run_backtest) to
    # prevent future-data leakage; there is no opt-out flag.
    args = parser.parse_args()
    if args.fixture:
        draws, source = fixture_draws(), "fixture (uniform random; expect chance)"
    elif args.input:
        draws, source = load_draws(args.input), args.input
    else:
        parser.error("pass --fixture or --input FILE")
    predictors = {k: v for k, v in PREDICTORS.items()
                  if not (args.no_model and k == "model")}
    report = run_backtest(draws, warmup=args.warmup, predictors=predictors)
    print(json.dumps({
        "source": source,
        "draws": len(draws),
        "warmup": args.warmup,
        "chance_reference": {"top1": 0.10, "top3": 0.30,
                             "size": 0.50, "color": "~0.50"},
        "calibrated": False,
        "note": "Scores are uncalibrated until validated on large real "
                "history; compare against baselines, not against 100%.",
        "results": report,
    }, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
