#!/usr/bin/env python3
"""BDG Predictor - Model API Server (canonical implementation).

Read-only prediction/history/stats API plus an opt-in Discord
notification endpoint. There is no bet-placement or command-queue
capability in this server.

  GET  /health
  GET  /api/history?game=WinGo_1M&pageSize=100
  GET  /api/advanced/predict?game=WinGo_1M
  GET  /api/stats?game=WinGo_1M        (real stored stats, or
      insufficient_data with HTTP 503 -- same status/shape convention
      as /api/advanced/predict: status, error, sample_size/draws_used,
      calibrated; stats additionally carries data: null)
  POST /api/notify/discord             (disabled unless
      DISCORD_NOTIFY_ENABLED=true and DISCORD_NOTIFY_TOKEN is
      presented per request)

Scores are uncalibrated model scores, never measured accuracy. When data
is insufficient or upstream fails, endpoints return explicit errors -
never mock predictions or fabricated stats.
"""
import argparse
import hmac
import http.server
import json
import logging
import math
import os
import re
import threading
import time
import urllib.parse
from http import HTTPStatus
from typing import Any, Dict, List, Optional, Tuple

from data_fetcher import DataFetcher
from env_loader import load_dotenv
from predictor import Predictor
from pattern_detector import PatternDetector
from wingo import (GAME_CODES, get_color, get_size,
                   is_valid_game_code, next_period_id)

logging.basicConfig(level=logging.INFO, format="%(asctime)s  %(levelname)s  %(message)s")
logger = logging.getLogger(__name__)

MIN_DRAWS_FOR_PREDICTION = 10
MAX_PAGE_SIZE = 500
MAX_BODY_BYTES = 64 * 1024


def _env_bool(name: str, default: bool = False) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _env_float(name: str, default: float) -> float:
    """Parse a float env var; invalid or non-finite values fall back.

    NaN/Infinity are treated as misconfiguration: log the variable
    name (never its value) and use the safe default.
    """
    raw = os.getenv(name, "")
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        logger.warning("Ignoring invalid %s; using default %s", name, default)
        return default
    if not math.isfinite(value):
        logger.warning("Ignoring non-finite %s; using default %s", name, default)
        return default
    return value


def allowed_origins() -> List[str]:
    raw = os.getenv("ALLOWED_ORIGINS",
                    "http://127.0.0.1:8000,http://localhost:8000")
    return [o.strip() for o in raw.split(",") if o.strip()]


def notify_token_configured() -> bool:
    return bool(os.getenv("DISCORD_NOTIFY_TOKEN"))


def is_authorized(headers: Any) -> bool:
    """Constant-time check of Bearer / X-Notify-Token.

    The expected token comes from DISCORD_NOTIFY_TOKEN.
    """
    expected = os.getenv("DISCORD_NOTIFY_TOKEN", "")
    if not expected:
        return False
    presented = ""
    auth = headers.get("Authorization", "") if headers else ""
    if not isinstance(auth, str):
        auth = ""
    if auth.lower().startswith("bearer "):
        presented = auth[7:].strip()
    if not presented and headers:
        presented = headers.get("X-Notify-Token", "") or ""
    if not isinstance(presented, str) or not presented:
        return False
    try:
        return hmac.compare_digest(presented.encode("utf-8"),
                                   expected.encode("utf-8"))
    except UnicodeEncodeError:
        return False

# fullmatch() everywhere: "$" would match before a trailing newline.
_PAGE_SIZE_RE = re.compile(r"[0-9]+")


def parse_page_size(raw: Any, default: int = 100) -> int:
    """Validate pageSize/page_size; raise ValueError on anything invalid.

    Callers turn ValueError into HTTP 400. Strings must be plain ASCII
    decimal digits (``^[0-9]+$``): int() alone would silently accept
    ``"1_0"``, ``"+10"`` and surrounding whitespace. Bools and floats
    are rejected rather than silently truncated/coerced.
    """
    if raw is None or raw == "":
        return default
    if isinstance(raw, bool):
        raise ValueError("pageSize must be an integer")
    if isinstance(raw, int):
        value = raw
    elif isinstance(raw, str) and len(raw) <= 18 \
            and _PAGE_SIZE_RE.fullmatch(raw):
        value = int(raw)
    else:
        raise ValueError("pageSize must be an integer")
    if not 1 <= value <= MAX_PAGE_SIZE:
        raise ValueError(f"pageSize must be between 1 and {MAX_PAGE_SIZE}")
    return value


def validate_game(game: Optional[str]) -> str:
    game = game or "WinGo_1M"
    if not is_valid_game_code(game):
        raise ValueError(f"game must be one of {', '.join(GAME_CODES)}")
    return game


def _remap_draws(draws: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    out = []
    for d in draws:
        number = int(d.get("number", 0))
        out.append({
            "issueNumber": d.get("period", ""),
            "number": number,
            "colour": get_color(number),
            "color": get_color(number),
            "size": get_size(number),
        })
    return out


# Bounds for the Discord notify payload: field values are rendered into
# a Discord embed, so cap lengths and reject nested structures instead
# of stringifying arbitrary JSON (which also turned bad input into a
# 500 from deep inside the notifier).
_NOTIFY_FIELD_LIMITS = {"number": 64, "size": 64, "color": 64,
                        "confidence": 64, "pattern": 200}


def validate_notify_payload(data: Dict[str, Any]):
    """Validate a notify request body; return (game, period, pred_data).

    Raises ValueError (HTTP 400) on a non-dict ``pred_data``, non-scalar
    or over-long field values, or an over-long/non-scalar period.
    Unknown pred_data keys are dropped, not forwarded.
    """
    game_raw = data.get("game", "WinGo_1M")
    if not isinstance(game_raw, str):
        raise ValueError("game must be a string")
    game = validate_game(game_raw)
    period_raw = data.get("period", "")
    if isinstance(period_raw, bool) \
            or not isinstance(period_raw, (str, int)):
        raise ValueError("period must be a string")
    period = str(period_raw)
    if len(period) > 64:
        raise ValueError("period is too long (max 64 characters)")
    pred_raw = data.get("pred_data")
    if pred_raw is None:
        pred_raw = {}
    if not isinstance(pred_raw, dict):
        raise ValueError("pred_data must be an object")
    pred_data: Dict[str, Any] = {}
    for field, limit in _NOTIFY_FIELD_LIMITS.items():
        if field not in pred_raw or pred_raw[field] is None:
            continue
        value = pred_raw[field]
        if isinstance(value, bool) \
                or not isinstance(value, (str, int, float)):
            raise ValueError(f"pred_data.{field} must be a scalar")
        if isinstance(value, float) and not math.isfinite(value):
            raise ValueError(f"pred_data.{field} must be finite")
        if len(str(value)) > limit:
            raise ValueError(
                f"pred_data.{field} is too long (max {limit} characters)")
        pred_data[field] = value
    return game, period, pred_data


def _safe_stat_count(value: Any) -> int:
    """Non-negative int from a stored stat; junk/bool/non-finite -> 0."""
    if isinstance(value, bool):
        return 0
    if isinstance(value, int):
        return max(0, value)
    if isinstance(value, float):
        return int(value) if math.isfinite(value) and value > 0 \
            and value == int(value) else 0
    if isinstance(value, str) and len(value.strip()) <= 18 \
            and _PAGE_SIZE_RE.fullmatch(value.strip()):
        return int(value.strip())
    return 0


def stats_sample_size(summary: Dict[str, Any]) -> int:
    """Recorded predictions represented by a hit/miss summary.

    Normally ``total_predictions``; legacy summaries written before
    that field (or with it lost) still carry per-field hit/miss (and
    ``*_scored``) counts, so derive the sample size from the largest
    scored denominator instead of reporting 0/insufficient_data.
    """
    sample = _safe_stat_count(summary.get("total_predictions"))
    for field in ("number", "color", "size"):
        scored = _safe_stat_count(summary.get(f"{field}_scored"))
        if not scored:
            scored = (_safe_stat_count(summary.get(f"{field}_hit"))
                      + _safe_stat_count(summary.get(f"{field}_miss")))
        sample = max(sample, scored)
    return sample


class BDGHandler(http.server.BaseHTTPRequestHandler):
    server_version = "BDGModelAPI/2.0"

    def __init__(self, *args, **kwargs):
        self._fetcher = DataFetcher()
        super().__init__(*args, **kwargs)

    # --- CORS: reflect only allowlisted origins, never "*" ---
    def _send_cors_headers(self):
        origin = self.headers.get("Origin", "")
        if origin and origin in allowed_origins():
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers",
                         "Content-Type, Authorization, X-Notify-Token")

    def send_error(self, code, message=None, explain=None):
        self.send_json({"status": "error", "error": message or "error"},
                       status=code)

    def send_json(self, data: Dict[str, Any], status: int = HTTPStatus.OK):
        payload = json.dumps(data).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self._send_cors_headers()
        self.end_headers()
        self.wfile.write(payload)

    def do_OPTIONS(self):
        self.send_response(HTTPStatus.NO_CONTENT)
        self._send_cors_headers()
        self.end_headers()


    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        qs = urllib.parse.parse_qs(parsed.query)
        try:
            # Validate pageSize/page_size wherever supplied so an
            # invalid value is a consistent 400 on every endpoint,
            # never silently ignored or an unhandled crash.
            for param in ("pageSize", "page_size"):
                if param in qs:
                    parse_page_size(qs[param][0])
            if parsed.path == "/api/history":
                self._serve_history(qs)
            elif parsed.path == "/api/advanced/predict":
                self._serve_prediction(qs)
            elif parsed.path == "/api/stats":
                self._serve_stats(qs)
            elif parsed.path == "/health":
                self.send_json({"status": "healthy", "server": "BDG Model API",
                                "read_only": True})
            else:
                self.send_error(HTTPStatus.NOT_FOUND, "Not Found")
        except ValueError as exc:
            self.send_json({"status": "error", "error": str(exc)},
                           status=HTTPStatus.BAD_REQUEST)
        except BrokenPipeError:
            pass
        except Exception:
            logger.exception("GET %s failed", parsed.path)
            self.send_json({"status": "error", "error": "internal error"},
                           status=HTTPStatus.INTERNAL_SERVER_ERROR)

    def _read_json_body(self) -> Optional[Dict[str, Any]]:
        try:
            length = int(self.headers.get("Content-Length", 0))
        except ValueError:
            return None
        if length <= 0:
            return {}
        if length > MAX_BODY_BYTES:
            return None
        try:
            data = json.loads(self.rfile.read(length).decode("utf-8"))
        except (ValueError, UnicodeDecodeError, RecursionError):
            return None
        return data if isinstance(data, dict) else None

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        try:
            data = self._read_json_body()
            if data is None:
                self.send_json({"status": "error",
                                "error": "invalid JSON body"},
                               status=HTTPStatus.BAD_REQUEST)
                return
            if parsed.path == "/api/notify/discord":
                self._serve_discord_notify(data)
            else:
                self.send_error(HTTPStatus.NOT_FOUND, "Not Found")
        except BrokenPipeError:
            pass
        except Exception:
            logger.exception("POST %s failed", parsed.path)
            try:
                self.send_json({"status": "error", "error": "internal error"},
                               status=HTTPStatus.INTERNAL_SERVER_ERROR)
            except Exception:
                pass

    def _serve_discord_notify(self, data: Dict[str, Any]):
        if not _env_bool("DISCORD_NOTIFY_ENABLED", False):
            self.send_json({"status": "error",
                            "error": "Discord notify endpoint is disabled"},
                           status=HTTPStatus.FORBIDDEN)
            return
        if not notify_token_configured():
            self.send_json({"status": "error",
                            "error": "DISCORD_NOTIFY_TOKEN is not configured"},
                           status=HTTPStatus.SERVICE_UNAVAILABLE)
            return
        if not is_authorized(self.headers):
            self.send_json({"status": "error", "error": "unauthorized"},
                           status=HTTPStatus.UNAUTHORIZED)
            return
        from core.discord_notifier import send_prediction_alert
        try:
            game, period, pred_data = validate_notify_payload(data)
        except ValueError as exc:
            self.send_json({"status": "error", "error": str(exc)},
                           status=HTTPStatus.BAD_REQUEST)
            return
        sent = send_prediction_alert(game, period, pred_data)
        self.send_json({"status": "success" if sent else "error",
                        "sent": sent},
                       status=HTTPStatus.OK if sent
                       else HTTPStatus.SERVICE_UNAVAILABLE)

    # --- read-only handlers ---
    def _serve_history(self, qs: Dict[str, List[str]]):
        game = validate_game(qs.get("game", [None])[0])
        page_size = parse_page_size(
            qs.get("pageSize", qs.get("page_size", [None]))[0])
        raw = self._fetcher.fetch_past_draws(game_code=game, page_size=page_size)
        if raw is None:
            self.send_json({"status": "error",
                            "error": "upstream history unavailable"},
                           status=HTTPStatus.BAD_GATEWAY)
            return
        draws = self._fetcher.extract_draws(raw)
        self.send_json({"status": "success", "data": {"list": _remap_draws(draws)}})

    def _serve_prediction(self, qs: Dict[str, List[str]]):
        game = validate_game(qs.get("game", [None])[0])
        raw = self._fetcher.fetch_past_draws(game_code=game, page_size=100)
        draws = self._fetcher.extract_draws(raw) if raw else []
        numbers = [int(d["number"]) for d in draws]
        if len(numbers) < MIN_DRAWS_FOR_PREDICTION:
            self.send_json({
                "status": "insufficient_data",
                "error": f"need at least {MIN_DRAWS_FOR_PREDICTION} draws, "
                         f"got {len(numbers)}",
                "draws_used": len(numbers),
                "calibrated": False,
            }, status=HTTPStatus.SERVICE_UNAVAILABLE)
            return
        try:
            result = Predictor(numbers[:100]).generate_prediction()
        except Exception:
            logger.exception("Prediction failed")
            self.send_json({"status": "error", "error": "prediction failed"},
                           status=HTTPStatus.INTERNAL_SERVER_ERROR)
            return
        top3 = []
        for slot in ("primary_prediction", "alternative_prediction",
                     "backup_prediction"):
            entry = result.get(slot)
            if entry:
                top3.append({
                    "number": entry["number"],
                    "size": entry["size"],
                    "color": entry["color"],
                    # Uncalibrated model score in 0..1, not a win probability.
                    "score": entry.get("score"),
                    "prob": entry.get("score"),
                })
        patterns: Dict[str, Any] = {}
        try:
            all_patterns = PatternDetector(numbers[:100]).analyze_all_patterns()
            patterns = {
                "color_patterns": all_patterns.get("color_patterns", {}),
                "size_patterns": all_patterns.get("size_patterns", {}),
                "recent_colors": [get_color(n) for n in numbers[:10]],
            }
        except Exception:
            logger.exception("Pattern analysis failed")
        self.send_json({
            "status": "success",
            "top3": top3,
            "patterns": patterns,
            "draws_used": len(numbers),
            "calibrated": False,
            "disclaimer": "Scores are uncalibrated model scores, not "
                          "measured accuracy or betting advice.",
        })

    def _serve_stats(self, qs: Dict[str, List[str]]):
        game = validate_game(qs.get("game", [None])[0])
        summary: Dict[str, Any] = {}
        try:
            import firebase_client
            summary = firebase_client.get_hit_miss_summary(game) or {}
        except Exception:
            logger.exception("Stats lookup failed")
            summary = {}
        if not isinstance(summary, dict):
            summary = {}
        sample_size = stats_sample_size(summary)
        if sample_size <= 0:
            # Same convention as /api/advanced/predict insufficient
            # data: HTTP 503, status/error/calibrated, plus the count
            # actually available (sample_size here, draws_used there).
            self.send_json({
                "status": "insufficient_data",
                "data": None,
                "sample_size": 0,
                "calibrated": False,
                "error": "no recorded hit/miss stats for this game yet",
            }, status=HTTPStatus.SERVICE_UNAVAILABLE)
            return
        data = dict(summary)
        # Legacy summaries may carry hit/miss counts without (or with a
        # stale) total_predictions; surface the derived sample size so
        # readers keying off total_predictions see the real count.
        if _safe_stat_count(data.get("total_predictions")) < sample_size:
            data["total_predictions"] = sample_size
        self.send_json({"status": "success", "data": data,
                        "sample_size": sample_size, "calibrated": False})

    def log_message(self, fmt, *args):
        logger.debug("HTTP %s", fmt % args)


def background_discord_monitor(stop_event: Optional[threading.Event] = None):
    """Opt-in read-only Discord alerts. Disabled by default.

    Enabled only with DISCORD_MONITOR_ENABLED=true and a configured
    DISCORD_WEBHOOK_URL. The threshold is a model-score threshold
    (DISCORD_ALERT_MIN_SCORE, 0..1), explicitly not a win probability.
    """
    from core.discord_notifier import discord_configured, send_prediction_alert
    if not _env_bool("DISCORD_MONITOR_ENABLED", False):
        logger.info("Discord monitor disabled (DISCORD_MONITOR_ENABLED!=true)")
        return
    if not discord_configured():
        logger.warning("Discord monitor enabled but DISCORD_WEBHOOK_URL unset")
        return
    threshold = _env_float("DISCORD_ALERT_MIN_SCORE", 0.85)
    interval = max(5.0, _env_float("DISCORD_MONITOR_INTERVAL", 15.0))
    fetcher = DataFetcher()
    last_notified: Dict[str, Optional[str]] = {g: None for g in GAME_CODES}
    logger.info("Discord monitor started (score threshold %.2f, uncalibrated)",
                threshold)
    while stop_event is None or not stop_event.is_set():
        for game in GAME_CODES:
            try:
                raw = fetcher.fetch_past_draws(game_code=game, page_size=100)
                draws = fetcher.extract_draws(raw) if raw else []
                numbers = [int(d["number"]) for d in draws]
                if len(numbers) < MIN_DRAWS_FOR_PREDICTION or not draws:
                    continue
                target_issue = next_period_id(draws[0]["period"])
                if target_issue is None:
                    continue
                if target_issue == last_notified[game]:
                    continue
                result = Predictor(numbers, period=str(draws[0]["period"])
                                   ).generate_prediction()
                primary = result.get("primary_prediction") or {}
                score = float(primary.get("score") or 0.0)
                if score >= threshold:
                    send_prediction_alert(game, target_issue, {
                        "number": primary.get("number"),
                        "size": primary.get("size"),
                        "color": primary.get("color"),
                        "confidence": f"{score:.2f} (uncalibrated)",
                        "pattern": None,
                    })
                last_notified[game] = target_issue
            except Exception:
                logger.exception("Discord monitor error for %s", game)
        if stop_event is not None:
            stop_event.wait(interval)
        else:
            time.sleep(interval)


class BDGServer(http.server.ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def resolve_bind(host: Optional[str] = None,
                 port: Optional[int] = None) -> Tuple[str, int]:
    """Deployment platforms set $PORT and expect 0.0.0.0; local default
    stays on loopback.

    An invalid $PORT/--port raises ValueError with a clean message
    (callers exit without a traceback); int() alone would accept
    "1_0"/"+10" and crash on "abc" or out-of-range values at bind.
    """
    env_port = (os.getenv("PORT") or "").strip()
    if port is None:
        if not env_port:
            port = 8787
        elif len(env_port) <= 5 and _PAGE_SIZE_RE.fullmatch(env_port) \
                and 1 <= int(env_port) <= 65535:
            port = int(env_port)
        else:
            raise ValueError(
                "PORT must be an integer between 1 and 65535")
    elif isinstance(port, bool) or not isinstance(port, int) \
            or not 0 <= port <= 65535:
        raise ValueError("port must be an integer between 0 and 65535")
    if host is None:
        host = (os.getenv("HOST") or "").strip() or (
            "0.0.0.0" if env_port else "127.0.0.1")
    return host, port


def run_server(host: Optional[str] = None, port: Optional[int] = None):
    # Load .env before reading any env config (bind, opt-ins).
    # Existing environment variables are never overridden.
    load_dotenv()
    host, port = resolve_bind(host, port)
    if _env_bool("DISCORD_MONITOR_ENABLED", False):
        threading.Thread(target=background_discord_monitor, daemon=True).start()
    with BDGServer((host, port), BDGHandler) as httpd:
        logger.info("BDG Model API running at http://%s:%s", host, port)
        logger.info("Read-only API (no bet-placement capability)")
        httpd.serve_forever()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="BDG Model API server")
    parser.add_argument("--host", default=None)
    parser.add_argument("--port", type=int, default=None)
    args = parser.parse_args()
    try:
        run_server(args.host, args.port)
    except ValueError as exc:
        parser.error(str(exc))
