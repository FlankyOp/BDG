"""
Main Module
Entry point for the BDG Game Prediction Engine.
Handles CLI, continuous polling, and result logging.
"""

import argparse
import logging
import sys
import time
import json
import os
import shutil
import glob
from typing import Any, Dict, Optional, List, cast
from datetime import datetime

try:  # Load .env before config-reading imports below (no override).
    from env_loader import load_dotenv  # type: ignore
    load_dotenv()
except ImportError:
    pass

from data_fetcher import DataFetcher, create_sample_data  # type: ignore
from wingo import color_matches, get_colors  # type: ignore
from pattern_detector import ColorMapper, SizeMapper  # type: ignore
from predictor import Predictor  # type: ignore
from config import Config  # type: ignore
import firebase_client  # type: ignore
from telegram_sender import send_prediction  # type: ignore
from bdg_types import PredictionDict  # type: ignore
try:
    from sequence_model import get_global_model  # type: ignore
    lstm_import_ok = True
except Exception:
    get_global_model = None  # type: ignore
    lstm_import_ok = False

# Configure logging
LOG_DIR = os.getenv("BDG_LOG_DIR", "logs")
if not os.path.exists(LOG_DIR):
    os.makedirs(LOG_DIR)

LOG_FILE = os.path.join(LOG_DIR, f"bdg_predictor_{datetime.now().strftime('%Y%m%d')}.log")

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    handlers=[
        logging.FileHandler(LOG_FILE),
        logging.StreamHandler()
    ]
)

logger = logging.getLogger(__name__)


class PredictionEngine:
    """Main prediction engine controller."""
    
    def __init__(self, use_sample_data: bool = False):
        """
        Initialize prediction engine.
        
        Args:
            use_sample_data: If True, use sample data instead of API
        """
        self.data_fetcher = DataFetcher()
        self.use_sample_data = use_sample_data
        self.prediction_history: List[Dict[str, Any]] = []
        self.results_file: str = os.path.join(LOG_DIR, f"predictions_{datetime.now().strftime('%Y%m%d')}.json")
        self.learning_file: str = os.path.join(LOG_DIR, "adaptive_weights.json")
        self.game_code: str = Config.GAME_CODE
        self.learning_profile: Dict[str, float] = self._load_learning_profile()
        self.pending_feedback: Optional[Dict[str, Any]] = None
        self.pending_status_eval: Optional[Dict[str, Any]] = None
        self._firestore_lstm_bootstrapped: bool = False

    @staticmethod
    def _number_to_color(number: int) -> str:
        return ColorMapper.get_color(number)

    @staticmethod
    def _number_to_size(number: int) -> str:
        return SizeMapper.get_size(number)

    @staticmethod
    def _color_tokens(color_value: Any) -> List[str]:
        raw = str(color_value or "").replace("|", ",").replace("/", ",")
        parts = [p.strip().title() for p in raw.split(",") if p.strip()]
        return parts  # empty = missing colour: unscored, never default Red

    def _fetch_latest_draw_rows(self) -> List[Dict[str, Any]]:
        """Fetch the latest normalized draw rows once for the active game code."""
        if self.use_sample_data:
            logger.info("Using sample data (API disabled)")
            sample = create_sample_data()
            base_period = int(datetime.now().strftime("%Y%m%d%H%M%S"))
            return [
                {
                    "period": str(base_period - index),
                    "number": number,
                    "color": self._number_to_color(number),
                    "size": self._number_to_size(number),
                }
                for index, number in enumerate(sample)
            ]

        data = self.data_fetcher.fetch_past_draws(game_code=self.game_code)
        if not data:
            return []

        rows = self.data_fetcher.extract_draws(data)
        for idx, row in enumerate(rows):
            num = row.get("number")
            row["size"] = self._number_to_size(num)
            row["streak"] = self._calc_streak(num, [r["number"] for r in rows], idx)
            row["pattern"] = self._calc_pattern(num, [r["number"] for r in rows], idx)
        return rows

    @staticmethod
    def _calc_streak(num, arr, idx):
        streak = 1
        for i in range(idx + 1, len(arr)):
            if arr[i] == num:
                streak += 1
            else:
                break
        return streak

    @staticmethod
    def _calc_pattern(num, arr, idx):
        if idx == 0:
            return "-"
        last = arr[idx - 1]
        if num == last:
            return "Repeat"
        if (num % 2) == (last % 2):
            return "Even/Odd"
        return "Switch"

    @staticmethod
    def _select_period_rows(rows: List[Dict[str, Any]], period: Optional[str]) -> List[Dict[str, Any]]:
        if not rows or not period:
            return rows

        for index, row in enumerate(rows):
            if PredictionEngine._normalise_period(row.get("period")) == \
                    PredictionEngine._normalise_period(period):
                return rows[index:]  # type: ignore

        return rows

    def _safe_firebase_push(self, operation_name: str, func: Any, *args: Any, **kwargs: Any) -> None:
        if self.use_sample_data:
            logger.info("[SAMPLE] Skipping Firebase %s (sample mode)", operation_name)
            return
        try:
            func(*args, **kwargs)
        except Exception as exc:
            logger.warning("Firebase %s failed: %s", operation_name, exc)

    def _backup_corrupt_results_file(self) -> None:
        if not os.path.exists(self.results_file):
            return

        backup_file = f"{self.results_file}.corrupt_{datetime.now().strftime('%Y%m%d_%H%M%S')}"
        try:
            shutil.copy2(self.results_file, backup_file)
            logger.warning("Backed up corrupted history file to %s", backup_file)
        except Exception as backup_exc:
            logger.warning("Failed to back up corrupted history file: %s", backup_exc)

    def _load_saved_predictions(self) -> List[Dict[str, Any]]:
        if not os.path.exists(self.results_file):
            return []

        try:
            with open(self.results_file, "r") as f:
                loaded = json.load(f)
            if isinstance(loaded, list):
                return cast(List[Dict[str, Any]], loaded)
        except Exception as exc:
            logger.warning("Failed to load saved predictions: %s", exc)
            self._backup_corrupt_results_file()

        return []

    @staticmethod
    def _safe_int(value: Any) -> Optional[int]:
        try:
            parsed = int(value)
            return parsed if 0 <= parsed <= 9 else None
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _normalise_period(period: Any) -> str:
        """Canonical period text: numeric periods lose leading zeros."""
        text = str(period).strip() if period is not None else ""
        return text.lstrip("0") or ("0" if text else "")

    @staticmethod
    def _period_cmp(a: Any, b: Any) -> Optional[int]:
        """-1/0/1 comparing periods numerically; None if not comparable."""
        try:
            av, bv = int(str(a).strip()), int(str(b).strip())
        except (TypeError, ValueError):
            return 0 if str(a) == str(b) else None
        return (av > bv) - (av < bv)

    @staticmethod
    def _find_period_row(rows: List[Dict[str, Any]],
                         period: Any) -> Optional[Dict[str, Any]]:
        """Row for exactly ``period`` in a newest-first window, if present."""
        if period is None:
            return None
        for row in rows or []:
            if PredictionEngine._normalise_period(row.get("period")) == \
                    PredictionEngine._normalise_period(period):
                return row
        return None

    def _pending_period_state(self, target_period: Any,
                              actual_period: Any) -> str:
        """Classify a pending prediction vs an actual draw period.

        "match"   -> actual is exactly the predicted target period: score it.
        "waiting" -> actual is before the target: keep pending, do not score.
        "expired" -> target period has passed (or is missing/uncomparable)
                     and the exact draw is not in hand: drop the pending
                     prediction WITHOUT scoring, so a later draw is never
                     mis-scored as the predicted one.
        """
        if target_period is None or str(target_period) == "":
            return "expired"
        cmp = self._period_cmp(actual_period, target_period)
        if cmp == 0:
            return "match"
        if cmp is not None and cmp < 0:
            return "waiting"
        return "expired"

    @staticmethod
    def _predicted_color_hit(predicted_color: Any, actual_number: int) -> bool:
        """Colour hit under canonical semantics (Violet hits 0 and 5)."""
        return any(color_matches(token, actual_number)
                   for token in PredictionEngine._color_tokens(predicted_color))

    def _evaluate_pending_status(
        self,
        actual_number: int,
        actual_period: str,
        actual_color_value: Any = None,
    ) -> Optional[Dict[str, Any]]:
        """Evaluate the pending prediction ONLY against its target period.

        Callers should pass the exact target-period row when it is in
        the fetched window.  If the actual period is before the
        target, the prediction stays pending; if the target has
        passed without its exact draw, it expires unscored.  Colour
        scoring uses wingo.color_matches, so Violet hits 0/5, Red
        hits 0 (not 5) and Green hits 5 (not 0).
        """
        if not self.pending_status_eval:
            return None

        payload = self.pending_status_eval
        assert payload is not None
        predicted_raw = payload.get("predicted", {})
        if not predicted_raw:
            self.pending_status_eval = None
            return None

        state = self._pending_period_state(payload.get("target_period"),
                                           actual_period)
        if state == "waiting":
            logger.info("Hit/Miss pending: target period %s not drawn yet "
                        "(latest %s)", payload.get("target_period"), actual_period)
            return None
        if state == "expired":
            logger.warning("Hit/Miss expired unscored: target period %s, "
                           "actual period %s (exact draw not available)",
                           payload.get("target_period"), actual_period)
            self.pending_status_eval = None
            return None

        predicted = cast(Dict[str, Dict[str, Any]], predicted_raw)
        primary = predicted.get("primary", {})
        predicted_number = int(primary.get("number", 0))
        predicted_color = str(primary.get("color") or "")
        predicted_size = str(primary.get("size") or "")

        color_tokens = list(get_colors(actual_number))
        actual_color = color_tokens[0]
        actual_size = self._number_to_size(actual_number)

        candidate_status: Dict[str, Dict[str, str]] = {}
        for label, candidate in predicted.items():
            c_num = int(candidate.get("number", -1))
            c_color = str(candidate.get("color") or "")
            c_size = str(candidate.get("size") or "")
            candidate_status[label] = {
                "number": "HIT" if c_num == actual_number else "MISS",
                "color": ("UNSCORED" if not c_color else
                          "HIT" if self._predicted_color_hit(c_color, actual_number)
                          else "MISS"),
                "size": ("UNSCORED" if not c_size else
                         "HIT" if c_size == actual_size else "MISS"),
            }

        evaluation: Dict[str, Any] = {
            "target_period": payload.get("target_period"),
            "actual_period": actual_period,
            "predicted": predicted,
            "actual": {
                "number": actual_number,
                "color": actual_color,
                "color_tokens": color_tokens,
                "size": actual_size,
            },
            "status": {
                "number": "HIT" if predicted_number == actual_number else "MISS",
                "color": ("UNSCORED" if not predicted_color else
                          "HIT" if self._predicted_color_hit(predicted_color, actual_number)
                          else "MISS"),
                "size": ("UNSCORED" if not predicted_size else
                         "HIT" if predicted_size == actual_size else "MISS"),
            },
            "candidates": candidate_status,
            "evaluated_at": datetime.now().isoformat(),
        }

        self.pending_status_eval = None
        return evaluation

    # ==================== DATA RETRIEVAL ====================
    
    def fetch_latest_draws(self, period: Optional[str] = None, latest_rows: Optional[List[Dict[str, Any]]] = None) -> Optional[List[int]]:
        """
        Fetch latest game draws.
        
        Args:
            period: Optional game period ID within the fetched history window
            latest_rows: Optional prefetched normalized rows to avoid duplicate API calls
            
        Returns:
            List of latest draw numbers or None on error
        """
        try:
            draws = latest_rows if latest_rows is not None else self._fetch_latest_draw_rows()
            if not draws:
                if self.use_sample_data:
                    return create_sample_data()
                logger.error("Failed to fetch data from API; no sample fallback in live mode")
                return None

            selected_rows = self._select_period_rows(draws, period)
            if period and selected_rows is draws:
                logger.warning("Requested period %s not present in latest history window; using newest data", period)

            numbers = [int(d["number"]) for d in selected_rows[:Config.HISTORY_DRAWS_LIMIT]]  # type: ignore
            if numbers:
                return numbers
            return create_sample_data() if self.use_sample_data else None

        except Exception as e:
            logger.error(f"Error fetching draws: {e}")
            return create_sample_data() if self.use_sample_data else None
    
    def run_single_prediction(self, period: Optional[str] = None) -> Optional[Dict[str, Any]]:
        """
        Run a single prediction.
        
        Args:
            period: Game period (auto-detected if None)
            
        Returns:
            Prediction result dictionary
        """
        if self.use_sample_data:
            logger.info("[SAMPLE] Generating single prediction from SAMPLE "
                        "data; no external writes/notifications/learning")
            print("\n[SAMPLE DATA] Offline demo prediction -- not live, "
                  "nothing will be sent or stored externally.\n")
        else:
            logger.info("Generating single prediction...")

        latest_draws = self._fetch_latest_draw_rows()
        if not latest_draws:
            logger.error("Could not fetch latest draws.")
            return None

        selected_rows = self._select_period_rows(latest_draws, period)
        current_row = selected_rows[0] if selected_rows else latest_draws[0]
        period_str = current_row["period"]
        if period_str is None:
            logger.error("Could not extract period from latest draws.")
            return None
        logger.info(f"Using latest period from API: {period_str}")
        
        draws = self.fetch_latest_draws(period_str, latest_rows=latest_draws)
        if not draws or len(draws) < 10:
            logger.error("Insufficient draw data")
            return None

        # Evaluate previous prediction ONLY against its exact target
        # period: use that row from the window if present (latest may
        # already be past it); otherwise _evaluate_pending_status
        # keeps it pending (target not drawn) or expires it unscored
        # (target passed, exact draw unavailable).
        _eval_target = (self.pending_status_eval or {}).get("target_period")
        _eval_row = self._find_period_row(latest_draws, _eval_target) \
            or latest_draws[0]
        hit_miss_status = self._evaluate_pending_status(
            actual_number=int(_eval_row["number"]),
            actual_period=str(_eval_row["period"]),
            actual_color_value=_eval_row.get("color"),
        )
        if hit_miss_status:
            self._safe_firebase_push("push_hit_miss_status", firebase_client.push_hit_miss_status, self.game_code, hit_miss_status)
            logger.info(
                "Hit/Miss | Number: %s | Color: %s | Size: %s",
                hit_miss_status["status"]["number"],
                hit_miss_status["status"]["color"],
                hit_miss_status["status"]["size"],
            )

        # Self-learning feedback only from the exact target-period draw,
        # and never in sample mode.
        if Config.ENABLE_SELF_LEARNING and not self.use_sample_data:
            _fb_target = (self.pending_feedback or {}).get("target_period")
            _fb_row = self._find_period_row(latest_draws, _fb_target) \
                or latest_draws[0]
            self._apply_feedback(actual_number=int(_fb_row["number"]),
                                 actual_period=str(_fb_row["period"]))

        # Incremental LSTM training on the latest draw window.
        if lstm_import_ok and Config.LSTM_ENABLED and not self.use_sample_data:
            lstm = get_global_model()  # type: ignore
            if lstm:
                try:
                    if not lstm.model_available:
                        pass  # torch not installed — silent no-op
                    elif not lstm.is_ready and not self._firestore_lstm_bootstrapped:
                        # Cold-start memory: actual draws only.
                        # Prediction logs are NOT training data - training on
                        # the model's own past predictions reinforces its
                        # biases and inflates apparent confidence.
                        try:
                            fs_draws = firebase_client.fetch_firestore_history(
                                limit=5000, game_code=self.game_code)
                        except firebase_client.FirestoreIndexError as _idx_exc:
                            # Distinct from empty history: train on the
                            # API window only until the index is ready.
                            logger.error("[Firestore] %s", _idx_exc)
                            fs_draws = []
                        _fs: List[int] = fs_draws if isinstance(fs_draws, list) else []
                        # API window is newest; append older Firestore draws,
                        # dropping the overlap if Firestore starts with the
                        # same newest sequence.
                        combined_train_draws = list(draws)
                        overlap = 0
                        for k in range(min(len(draws), len(_fs)), 0, -1):
                            if _fs[:k] == draws[-k:] or _fs[:k] == draws[:k]:
                                overlap = k
                                break
                        combined_train_draws.extend(_fs[overlap:])
                        combined_train_draws = combined_train_draws[:8000]
                        logger.info(
                            "[LSTM] Cold-start memory: API=%d + Firestore=%d (overlap %d) => train=%d",
                            len(draws), len(_fs), overlap, len(combined_train_draws),
                        )
                        lstm.train_full(combined_train_draws if combined_train_draws else draws)
                        self._firestore_lstm_bootstrapped = True
                    else:
                        lstm.update(draws)
                        self._firestore_lstm_bootstrapped = True
                except Exception as _lstm_exc:
                    logger.warning("[LSTM] Training step skipped: %s", _lstm_exc)

        # Persist this draw to Firestore bdg_history (live mode only;
        # _safe_firebase_push also gates sample mode).
        if latest_draws and not self.use_sample_data:
            try:
                _latest = latest_draws[0]
                _num = int(_latest["number"])
                self._safe_firebase_push(
                    "push_draw_to_firestore",
                    firebase_client.push_draw_to_firestore,
                    period=str(_latest["period"]),
                    number=_num,
                    color=ColorMapper.get_color(_num),
                    size=SizeMapper.get_size(_num),
                    game_code=self.game_code,
                )
            except Exception as _fs_exc:
                logger.debug("[Firestore] Draw write skipped: %s", _fs_exc)

        # Generate prediction. Sample mode must not use a live-trained
        # LSTM checkpoint for inference either: isolation must cover
        # Predictor construction (pattern analysis reads the LSTM
        # singleton there), not just generate_prediction(). The
        # explicit isolated=True avoids relying on the env flag
        # alone; the flag is still set as a belt-and-braces guard
        # for any other checkpoint reader in the call tree.
        _prev_disable = os.environ.get("BDG_DISABLE_CHECKPOINT")
        if self.use_sample_data:
            os.environ["BDG_DISABLE_CHECKPOINT"] = "1"
        try:
            predictor = Predictor(
                draws, period_str,
                weight_profile=self.learning_profile,
                isolated=True if self.use_sample_data else None)
            prediction = predictor.generate_prediction()
        finally:
            if self.use_sample_data:
                if _prev_disable is None:
                    os.environ.pop("BDG_DISABLE_CHECKPOINT", None)
                else:
                    os.environ["BDG_DISABLE_CHECKPOINT"] = _prev_disable
        prediction["sample_data"] = bool(self.use_sample_data)
        prediction["data_source"] = "sample" if self.use_sample_data else "live"
        if self.use_sample_data:
            print("[SAMPLE DATA] Prediction below is from sample data only.")
        print(predictor.format_output(prediction))

        if self.use_sample_data:
            logger.info("[SAMPLE] Skipping Telegram notification (sample mode)")
        else:
            send_prediction(cast(PredictionDict, prediction))

        self._capture_pending_feedback(predictor, prediction)
        alternative = prediction.get("alternative_prediction") or prediction["primary_prediction"]
        backup = prediction.get("backup_prediction") or prediction.get("strong_possibility") or alternative
        self.pending_status_eval = {
            "target_period": prediction.get("next_period"),
            "predicted": {
                "primary": {
                    "number": int(prediction["primary_prediction"]["number"]),
                    "color": str(prediction["primary_prediction"]["color"]),
                    "size": str(prediction["primary_prediction"]["size"]),
                },
                "alternative": {
                    "number": int(alternative["number"]),
                    "color": str(alternative["color"]),
                    "size": str(alternative["size"]),
                },
                "backup": {
                    "number": int(backup["number"]),
                    "color": str(backup["color"]),
                    "size": str(backup["size"]),
                },
            },
            "created_at": prediction.get("timestamp"),
        }

        self.prediction_history.append(prediction)
        if self.use_sample_data:
            logger.info("[SAMPLE] Not saving sample prediction to %s",
                        self.results_file)
        else:
            self._save_prediction(prediction)

        self._safe_firebase_push(
            "push_game_state",
            firebase_client.push_game_state,
            self.game_code,
            live_data={"current": {"issueNumber": period_str, "endTime": int(time.time() * 1000) + 60000}, "next": {"issueNumber": prediction["next_period"]}},
            history_data=self._get_recent_history(period_str, latest_rows=latest_draws),
        )
        self._safe_firebase_push("push_prediction", firebase_client.push_prediction, self.game_code, prediction)

        return prediction

    # ==================== SELF LEARNING ====================

    def _default_weights(self) -> Dict[str, float]:
        return {
            "trend": Config.WEIGHT_TREND,
            "frequency": Config.WEIGHT_FREQUENCY,
            "cycle": Config.WEIGHT_CYCLE,
            "streak": Config.WEIGHT_STREAK,
            "noise": Config.WEIGHT_NOISE,
            "sequence": Config.WEIGHT_SEQUENCE,
        }

    def _normalize_weights(self, profile: Dict[str, float]) -> Dict[str, float]:
        floor = Config.MIN_WEIGHT_FLOOR
        adjusted = {k: max(float(v), floor) for k, v in profile.items()}
        total = sum(adjusted.values()) or 1.0
        return {k: v / total for k, v in adjusted.items()}

    def _load_learning_profile(self) -> Dict[str, float]:
        defaults = self._default_weights()
        if not os.path.exists(self.learning_file):
            return self._normalize_weights(defaults)

        try:
            with open(self.learning_file, "r") as f:
                data = json.load(f)
            if isinstance(data, dict):
                data_dict = cast(Dict[str, Any], data)
                parsed: Dict[str, float] = {}
                for k, v in data_dict.items():
                    if k in defaults:
                        try:
                            parsed[k] = float(v)
                        except (TypeError, ValueError):
                            continue
                merged = {**defaults, **parsed}
                return self._normalize_weights(merged)
        except Exception as e:
            logger.warning(f"Failed to load adaptive weights: {e}")

        return self._normalize_weights(defaults)

    def _save_learning_profile(self) -> None:
        if self.use_sample_data:
            logger.info("[SAMPLE] Skipping learning-profile save (sample mode)")
            return
        try:
            with open(self.learning_file, "w") as f:
                json.dump(self.learning_profile, f, indent=2)
        except Exception as e:
            logger.warning(f"Failed to save adaptive weights: {e}")

    def _capture_pending_feedback(self, predictor: Predictor, prediction: Dict[str, Any]) -> None:
        primary = int(prediction["primary_prediction"]["number"])
        alt = int(prediction["alternative_prediction"]["number"]) if prediction.get("alternative_prediction") else primary
        backup_prediction = prediction.get("backup_prediction") or prediction.get("strong_possibility")
        backup = int(backup_prediction["number"]) if backup_prediction else alt

        self.pending_feedback = {
            "target_period": prediction.get("next_period"),
            "primary": primary,
            "alternative": alt,
            "backup": backup,
            "components": {
                primary: predictor.probability_engine.get_weight_components(primary),
                alt: predictor.probability_engine.get_weight_components(alt),
                backup: predictor.probability_engine.get_weight_components(backup),
            },
        }

    def _apply_feedback(self, actual_number: int,
                        actual_period: Optional[str] = None) -> None:
        """Apply self-learning ONLY for the exact target-period draw.

        Sample mode never learns.  If ``actual_period`` is given and
        is before the target, feedback stays pending; if the target
        has passed without its exact draw, it expires without a
        learning update.  (actual_period=None preserves the old
        direct-call behaviour for callers without period context.)
        """
        if self.use_sample_data:
            logger.info("[SAMPLE] Skipping self-learning update (sample mode)")
            return
        if not self.pending_feedback:
            return
        if actual_period is not None:
            state = self._pending_period_state(
                self.pending_feedback.get("target_period"), actual_period)
            if state == "waiting":
                return
            if state == "expired":
                logger.warning("Self-learning feedback expired unapplied: "
                               "target period %s, actual period %s",
                               self.pending_feedback.get("target_period"),
                               actual_period)
                self.pending_feedback = None
                return

        learning_rate = Config.LEARNING_RATE
        payload = self.pending_feedback
        assert payload is not None
        primary = payload["primary"]
        alternative = payload["alternative"]
        backup = payload["backup"]
        components: Dict[int, Dict[str, float]] = payload["components"]

        signals: Dict[int, float] = {
            primary: -0.5,
            alternative: 0.0,
            backup: 0.0,
        }
        if actual_number == primary:
            signals[primary] = 1.0
        elif actual_number == alternative:
            signals[alternative] = 0.5
        elif actual_number == backup:
            signals[backup] = 0.25

        updated = self.learning_profile.copy()
        for number, signal in signals.items():
            comp = components.get(number, {})  # type: ignore
            for factor, value in comp.items():  # type: ignore
                if factor in updated:
                    updated[factor] = updated[factor] + learning_rate * signal * value  # type: ignore

        self.learning_profile = self._normalize_weights(updated)
        self._save_learning_profile()
        self.pending_feedback = None
    
    def run_continuous_polling(self, interval_seconds: int = 30, max_runs: Optional[int] = None) -> None:
        """
        Run continuous polling mode (check for updates every N seconds).
        
        Args:
            interval_seconds: Seconds between polls (default: 30)
            max_runs: Maximum number of runs (None = infinite)
        """
        logger.info(f"Starting continuous polling (interval: {interval_seconds}s)")
        
        run_count = 0
        
        try:
            while True:
                if max_runs is not None and run_count >= int(max_runs):  # type: ignore
                    logger.info(f"Reached max runs ({max_runs})")
                    break
                
                run_count += 1  # type: ignore
                logger.info(f"Poll #{run_count} - {datetime.now()}")
                
                # Run prediction against the latest available period.
                self.run_single_prediction()
                
                # Log summary
                logger.info(f"Waiting {interval_seconds} seconds for next poll...")
                print(f"\n[POLLING] Next check in {interval_seconds} seconds... (Ctrl+C to stop)\n")
                
                time.sleep(interval_seconds)
                
        except KeyboardInterrupt:
            logger.info("Polling interrupted by user")
            print("\n[STOPPED] Polling halted by user")
        except Exception as e:
            logger.error(f"Error during polling: {e}")
        
        self._print_session_summary()
    
    # ==================== RESULT LOGGING ====================
    
    def _save_prediction(self, prediction: Dict[str, Any]) -> None:
        """Save prediction to JSON file."""
        try:
            existing = self._load_saved_predictions()
            existing.append(prediction)

            with open(self.results_file, 'w') as f:
                json.dump(existing, f, indent=2)
            
            logger.info(f"Prediction saved to {self.results_file}")
            
        except Exception as e:
            logger.error(f"Error saving prediction: {e}")
            self._backup_corrupt_results_file()

            if os.path.exists(self.results_file):
                backup_file = f"{self.results_file}.corrupt_{datetime.now().strftime('%Y%m%d_%H%M%S')}"
                try:
                    shutil.copy2(self.results_file, backup_file)
                    logger.warning("Backed up corrupted history file to %s", backup_file)
                except Exception as backup_exc:
                    logger.warning("Failed to back up corrupted history file: %s", backup_exc)
    
    def _get_recent_history(self, period: Optional[str], latest_rows: Optional[List[Dict[str, Any]]] = None) -> List[Dict[str, Any]]:
        """Safely get recent history draws, handling None cases."""
        if period is None:
            logger.warning("No period for _get_recent_history")
            return []

        rows = latest_rows if latest_rows is not None else self._fetch_latest_draw_rows()
        return self._select_period_rows(rows, period)

    def _print_session_summary(self) -> None:
        """Print summary of polling session."""
        if not self.prediction_history:
            return
        
        print("\n" + "="*60)
        print("         POLLING SESSION SUMMARY")
        print("="*60)
        print(f"Total predictions: {len(self.prediction_history)}")
        print(f"Session duration: {datetime.now()}")
        print(f"Results file: {self.results_file}")
        print("="*60 + "\n")
    
    # ==================== ANALYSIS TOOLS ====================
    
    def analyze_recent_predictions(self, num_predictions: int = 5) -> None:
        """
        Analyze recent predictions for patterns.
        
        Args:
            num_predictions: Number of recent predictions to analyze
        """
        history = self._load_saved_predictions() or self.prediction_history
        if not history:
            logger.warning("No prediction history available")
            return
        
        recent = history[-num_predictions:]  # type: ignore
        
        print("\n" + "="*60)
        print("         RECENT PREDICTIONS ANALYSIS")
        print("="*60 + "\n")
        
        for i, pred in enumerate(recent, 1):
            primary = pred["primary_prediction"]
            print(f"Prediction #{i}")
            print(f"  Best Number: {primary['number']} ({primary['color']}, {primary['size']})")
            print(f"  Score (uncalibrated): {primary['accuracy']}")
            print()
    
    def export_predictions(self, filename: Optional[str] = None) -> None:
        """
        Export predictions to CSV or JSON.
        
        Args:
            filename: Export filename (defaults to auto-generated)
        """
        if not filename:
            filename = f"bdg_predictions_{datetime.now().strftime('%Y%m%d_%H%M%S')}.json"
        
        try:
            export_data = self._load_saved_predictions() or self.prediction_history
            with open(filename, 'w') as f:
                json.dump(export_data, f, indent=2)
            
            logger.info(f"Predictions exported to {filename}")
            print(f"\nPredictions exported to: {filename}")
            
        except Exception as e:
            logger.error(f"Error exporting predictions: {e}")


def print_menu() -> None:
    """Print main menu."""
    print("\n" + "="*60)
    print("    BDG GAME PREDICTION ENGINE - MAIN MENU")
    print("="*60)
    print("1. Single Prediction")
    print("2. Continuous Polling (30 seconds interval)")
    print("3. Continuous Polling (Custom interval)")
    print("4. View Recent Predictions")
    print("5. Export Predictions")
    print("6. Exit")
    print("="*60)


def prompt_polling_interval() -> int:
    """Prompt until a valid positive polling interval is entered."""
    while True:
        raw_value = input("Enter interval in seconds: ").strip()
        try:
            interval = int(raw_value)
            if interval > 0:
                return interval
        except ValueError:
            pass

        print("Invalid interval. Please enter a positive whole number.")
    return 30


def _positive_int(value: str) -> int:
    parsed = int(value)
    if parsed <= 0:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return parsed


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    """Parse CLI args.  --help/-h prints help and exits (argparse)."""
    parser = argparse.ArgumentParser(
        prog="main.py",
        description="BDG Game Prediction Engine. With no flags, starts "
                    "the interactive menu.")
    parser.add_argument("--sample", "-s", action="store_true",
                        help="use sample data only; no external writes, "
                             "notifications or learning")
    parser.add_argument("--continuous", "-c", action="store_true",
                        help="run continuous polling instead of the menu")
    parser.add_argument("--interval", type=_positive_int,
                        default=Config.DEFAULT_POLLING_INTERVAL,
                        help="polling interval in seconds "
                             "(default: %(default)s)")
    parser.add_argument("--max-runs", type=_positive_int, default=None,
                        help="stop continuous polling after N runs")
    return parser.parse_args(argv)


def main(argv: Optional[List[str]] = None):
    """Main entry point.  --help exits before any menu/engine work."""
    args = parse_args(argv)
    try:  # .env for entry-point runs (already loaded at import; idempotent).
        from env_loader import load_dotenv  # type: ignore
        load_dotenv()
    except ImportError:
        pass
    logger.info("BDG Game Prediction Engine started")
    print("\n" + "="*60)
    print("    BDG GAME PREDICTION ENGINE")
    print("    Automatic Pattern Analysis & Prediction System")
    if args.sample:
        print("    [SAMPLE DATA] Offline demo -- no external writes, "
              "notifications or learning")
    print("="*60 + "\n")

    engine = PredictionEngine(use_sample_data=args.sample)

    # Quick mode options
    if args.continuous:
        engine.run_continuous_polling(interval_seconds=args.interval,
                                      max_runs=args.max_runs)
        return

    # Interactive menu
    while True:
        print_menu()
        choice = input("Select option (1-6): ").strip()

        if choice == "1":
            print("\nGenerating single prediction...")
            engine.run_single_prediction()

        elif choice == "2":
            print("\nStarting continuous polling (30s interval)...")
            print("Press Ctrl+C to stop.\n")
            engine.run_continuous_polling(interval_seconds=30, max_runs=None)

        elif choice == "3":
            custom_interval = prompt_polling_interval()
            print(f"\nStarting continuous polling ({custom_interval}s interval)...")
            print("Press Ctrl+C to stop.\n")
            engine.run_continuous_polling(interval_seconds=custom_interval, max_runs=None)

        elif choice == "4":
            print("\nRecent predictions:")
            engine.analyze_recent_predictions(num_predictions=5)

        elif choice == "5":
            filename = input("Enter export filename (press Enter for auto): ").strip()
            if not filename:
                filename = None
            engine.export_predictions(filename)

        elif choice == "6":
            print("\nExiting...")
            logger.info("Application closed by user")
            break

        else:
            print("Invalid option. Please try again.")

if __name__ == "__main__":
    main()
