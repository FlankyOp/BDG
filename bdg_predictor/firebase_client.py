import logging
import os
import re
import time
from typing import Dict, Any, List, Optional, cast

try:  # Optional at import time so tests/offline tools can import this module.
    import firebase_admin  # type: ignore[import]
    from firebase_admin import credentials  # type: ignore[import]
    from firebase_admin import db  # type: ignore[import]
except ImportError:  # pragma: no cover - exercised only without the package
    firebase_admin = None  # type: ignore[assignment]
    credentials = None  # type: ignore[assignment]
    db = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)

_HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_SERVICE_ACCOUNT_PATH = os.path.join(_HERE, "firebase-adminsdk.json")
SERVICE_ACCOUNT_PATH = os.getenv("FIREBASE_SERVICE_ACCOUNT_PATH", DEFAULT_SERVICE_ACCOUNT_PATH)
DATABASE_URL = os.getenv("FIREBASE_DATABASE_URL", "https://flankygod-bdg-default-rtdb.firebaseio.com")

PREDICTIONS_PATH = "/predictions/{game_code}"
GAME_STATE_PATH = "/game_state/{game_code}"
HIT_MISS_PATH = "/hit_miss/{game_code}"
RECENT_HISTORY_LIMIT = 10
HIT_MISS_HISTORY_LIMIT = 100
INIT_FAILURE_COOLDOWN_SECONDS = 60
MAX_CONSECUTIVE_INIT_FAILURES = 3

_firebase_initialized = False
_firebase_init_failures = 0
_last_init_failure_at = 0.0


def _is_valid_game_code(game_code: Any) -> bool:
    return isinstance(game_code, str) and bool(game_code.strip())


def _firebase_path(template: str, game_code: str) -> str:
    return template.format(game_code=game_code.strip())


def _should_skip_init_retry() -> bool:
    if _firebase_init_failures < MAX_CONSECUTIVE_INIT_FAILURES:
        return False
    return (time.time() - _last_init_failure_at) < INIT_FAILURE_COOLDOWN_SECONDS


def _trim_history(history_ref: Any, limit: int) -> None:
    try:
        snapshot = history_ref.get()  # type: ignore[attr-defined]
    except Exception as exc:
        logger.debug("Unable to inspect Firebase history for trimming: %s", exc)
        return

    if not isinstance(snapshot, dict):
        return

    snapshot_dict = cast(Dict[str, Any], snapshot)
    if len(snapshot_dict) <= limit:
        return

    items: List[tuple[str, Dict[str, Any]]] = [
        (str(key), cast(Dict[str, Any], value)) for key, value in snapshot_dict.items()
    ]
    items.sort(key=lambda item: str(item[1].get("evaluated_at", "")) or item[0])

    excess = len(items) - limit
    for key, _ in items[:excess]:
        try:
            history_ref.child(key).delete()  # type: ignore[attr-defined]
        except Exception as exc:
            logger.debug("Unable to trim Firebase history entry %s: %s", key, exc)


def get_latest_prediction(game_code: str) -> Optional[Dict[str, Any]]:
    """Return the latest prediction payload for a game code, if available."""
    if not _is_valid_game_code(game_code):
        logger.warning("Skipping Firebase read: invalid game code %r", game_code)
        return None
    if not init_firebase():
        return None

    try:
        ref: Any = db.reference(_firebase_path(PREDICTIONS_PATH, game_code))  # type: ignore[attr-defined]
        payload = ref.get()  # type: ignore[attr-defined]
        return cast(Optional[Dict[str, Any]], payload if isinstance(payload, dict) else None)
    except Exception as exc:
        logger.error("Error reading prediction from Firebase: %s", exc)
        return None


def init_firebase() -> bool:
    """Initialize the Firebase Admin SDK once, with retry throttling on failure."""
    global _firebase_initialized, _firebase_init_failures, _last_init_failure_at
    if firebase_admin is None:
        logger.warning("firebase-admin is not installed; Firebase disabled")
        return False
    if _firebase_initialized:
        return True
    if _should_skip_init_retry():
        logger.debug("Skipping Firebase init retry during cooldown window")
        return False

    if SERVICE_ACCOUNT_PATH == DEFAULT_SERVICE_ACCOUNT_PATH:
        logger.warning("Using default Firebase service-account path: %s", SERVICE_ACCOUNT_PATH)
    if not os.path.exists(SERVICE_ACCOUNT_PATH):
        _firebase_init_failures += 1
        _last_init_failure_at = time.time()
        logger.warning("Firebase service-account file not found at %s", SERVICE_ACCOUNT_PATH)
        return False
        
    try:
        cred: Any = credentials.Certificate(SERVICE_ACCOUNT_PATH)  # type: ignore[attr-defined]
        initialize_app = getattr(firebase_admin, "initialize_app")
        initialize_app(cred, {
            'databaseURL': DATABASE_URL
        })
        _firebase_initialized = True
        _firebase_init_failures = 0
        _last_init_failure_at = 0.0
        logger.info("Firebase Admin SDK initialized successfully.")
        return True
    except Exception as e:
        _firebase_init_failures += 1
        _last_init_failure_at = time.time()
        logger.warning(f"Failed to initialize Firebase: {e}. Please ensure credentials are correct.")
        return False


def push_prediction(game_code: str, prediction_data: Dict[str, Any]) -> None:
    """Push the latest prediction payload to `/predictions/{game_code}`.

    Expected payload: the full predictor output dictionary containing primary,
    alternative, backup/strong possibility, summary, and metadata fields.
    """
    if not _is_valid_game_code(game_code):
        logger.warning("Skipping Firebase prediction push: invalid game code %r", game_code)
        return
    if not prediction_data:
        logger.warning("Skipping Firebase prediction push for %s: empty payload", game_code)
        return
    if not init_firebase():
        return
        
    try:
        ref: Any = db.reference(_firebase_path(PREDICTIONS_PATH, game_code))  # type: ignore[attr-defined]
        ref.set(prediction_data)  # type: ignore[attr-defined]
        logger.info(f"Successfully pushed prediction for {game_code} to Firebase.")
    except Exception as e:
        logger.error(f"Error pushing prediction to Firebase: {e}")


def push_game_state(game_code: str, live_data: Dict[str, Any], history_data: List[Dict[str, Any]]) -> None:
    """Push the current live game state to `/game_state/{game_code}`.

    `live_data` is expected to contain `current` and `next` blocks used by the UI.
    `history_data` should be a list of normalized draw rows, newest first.
    """
    if not _is_valid_game_code(game_code):
        logger.warning("Skipping Firebase game-state push: invalid game code %r", game_code)
        return
    if not live_data:
        logger.warning("Skipping Firebase game-state push for %s: empty live_data", game_code)
        return
    if not init_firebase():
        return
        
    try:
        state_payload: Dict[str, Any] = {
            "live": live_data,
            "recent_history": history_data[:RECENT_HISTORY_LIMIT] if history_data else []
        }
        ref: Any = db.reference(_firebase_path(GAME_STATE_PATH, game_code))  # type: ignore[attr-defined]
        ref.set(state_payload)  # type: ignore[attr-defined]
        logger.debug(f"Pushed game state for {game_code} to Firebase.")
    except Exception as e:
        logger.error(f"Error pushing game state to Firebase: {e}")


def _safe_count(value: Any) -> int:
    """Non-negative int count from a stored summary; junk counts as 0."""
    if isinstance(value, bool):
        return 0
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


def _summarise_hit_miss(current: Any, status_block: Dict[str, Any],
                        evaluated_at: Any = None) -> Dict[str, Any]:
    """Next hit/miss summary after one evaluation (pure; testable).

    Rates use per-field scored denominators (hit + miss); UNSCORED
    and unknown statuses count in neither numerator nor denominator.
    """
    current_dict = cast(Dict[str, Any], current) \
        if isinstance(current, dict) else {}
    summary: Dict[str, Any] = {
        'total_predictions':
            _safe_count(current_dict.get('total_predictions')) + 1,
    }
    for field in ('number', 'color', 'size'):
        hit = _safe_count(current_dict.get(f'{field}_hit')) + \
            (1 if status_block.get(field) == 'HIT' else 0)
        miss = _safe_count(current_dict.get(f'{field}_miss')) + \
            (1 if status_block.get(field) == 'MISS' else 0)
        scored = hit + miss
        summary[f'{field}_hit'] = hit
        summary[f'{field}_miss'] = miss
        summary[f'{field}_scored'] = scored
        summary[f'{field}_hit_rate'] = \
            round((hit / scored) * 100, 2) if scored else 0.0
    summary['updated_at'] = evaluated_at
    return summary


def push_hit_miss_status(game_code: str, status_data: Dict[str, Any]) -> None:
    """Store hit/miss evaluation and aggregate summary under `/hit_miss/{game_code}`.

    `status_data` is expected to contain `status`, `actual`, `predicted`, and
    `evaluated_at` fields produced by the controller.
    """
    if not _is_valid_game_code(game_code):
        logger.warning("Skipping Firebase hit/miss push: invalid game code %r", game_code)
        return
    status_block_raw = status_data.get("status", {})
    if not isinstance(status_block_raw, dict):
        logger.warning("Skipping Firebase hit/miss push for %s: invalid payload", game_code)
        return
    if not init_firebase():
        return

    try:
        base_ref: Any = db.reference(_firebase_path(HIT_MISS_PATH, game_code))  # type: ignore[attr-defined]
        latest_ref: Any = base_ref.child('latest')  # type: ignore[attr-defined]
        history_ref: Any = base_ref.child('history')  # type: ignore[attr-defined]
        summary_ref: Any = base_ref.child('summary')  # type: ignore[attr-defined]
        status_block = cast(Dict[str, Any], status_block_raw)

        latest_ref.set(status_data)  # type: ignore[attr-defined]
        history_ref.push(status_data)  # type: ignore[attr-defined]
        _trim_history(history_ref, HIT_MISS_HISTORY_LIMIT)

        def _update_summary(current: Any) -> Dict[str, Any]:
            # UNSCORED (or any non-HIT/MISS) fields are excluded from
            # that field's denominator: a prediction with no colour
            # must not dilute the colour hit rate. ``total_predictions``
            # still counts every evaluated prediction, and each
            # ``*_scored`` count is the exact denominator used, so
            # readers never need to derive rates from the total.
            # Legacy summaries self-heal on the next push because the
            # stored hit/miss counts already exclude UNSCORED.
            return _summarise_hit_miss(current, status_block,
                                       status_data.get('evaluated_at'))

        summary_ref.transaction(_update_summary)  # type: ignore[attr-defined]
        logger.info(f"Stored hit/miss status for {game_code} in Firebase.")
    except Exception as e:
        logger.error(f"Error pushing hit/miss status to Firebase: {e}")


def get_hit_miss_summary(game_code: str) -> Dict[str, Any]:
    """Fetch the latest global hit/miss summary from `/hit_miss/{game_code}/summary`."""
    if not _is_valid_game_code(game_code):
        return {}
    if not init_firebase():
        return {}
    
    result = {}
    def _fetch():
        nonlocal result
        try:
            ref = db.reference(_firebase_path(HIT_MISS_PATH + "/summary", game_code))  # type: ignore[attr-defined]
            payload = ref.get()  # type: ignore[attr-defined]
            result = cast(Dict[str, Any], payload if isinstance(payload, dict) else {})
        except Exception as exc:
            logger.error("Error reading hit/miss summary from Firebase: %s", exc)

    import threading
    t = threading.Thread(target=_fetch)
    t.start()
    t.join(timeout=2.0)
    
    if t.is_alive():
        logger.warning(f"Firebase get() timed out for {game_code} stats")
        return {}
        
    return result


# ============================================================
# Cloud Firestore — bdg_history collection
# ============================================================
# Firestore stores historical draw documents with fields:
#   number (int), color (str, primary), size (str), period (str),
#   period_num (int, numeric period for ordering), game_code (str),
#   ts (timestamp, first-write time)
#
# These functions let us:
#   1. fetch_firestore_history()  -> latest draws, newest period first
#   2. push_draw_to_firestore()   -> write each new draw after every poll
#
# The per-game history query (game_code == X, order by period_num DESC)
# orders numerically in Firestore itself: ordering by the period *string*
# with limit() selects the wrong docs when period lengths vary.
# needs the composite index declared in the repo-root
# firestore.indexes.json; see bdg_predictor/README.md.  A missing
# index raises FirestoreIndexError instead of silently returning []
# (which callers would misread as "no history").
# ============================================================

FIRESTORE_HISTORY_COLLECTION = "bdg_history"


class FirestoreIndexError(RuntimeError):
    """The bdg_history composite index is missing/building.

    Raised by fetch_firestore_history (instead of returning []) so
    callers can distinguish "index not ready" from "no history".
    Deploy firestore.indexes.json (repo root) or create the index
    from the link in the original Firestore error, then retry.
    """


def _get_firestore_client() -> Any:
    """Return an authenticated Cloud Firestore client, or None on failure."""
    if not init_firebase():
        return None
    try:
        from firebase_admin import firestore as _fs  # type: ignore[import]
        return _fs.client()
    except Exception as exc:
        logger.warning("Firestore client unavailable: %s", exc)
        return None


# A period is 1-18 ASCII digits. The bound keeps period_num inside
# Firestore's 64-bit integer and rejects overflow-length strings;
# [0-9] (not \d / str.isdigit) rejects Unicode digits such as
# Arabic-Indic or fullwidth digits, which int() would otherwise
# accept and which must never reach a document ID.
_PERIOD_RE = re.compile(r"^[0-9]{1,18}$")
_GAME_CODE_RE = re.compile(r"^[A-Za-z0-9_-]+$")


def _validated_period(period: Any) -> Optional[str]:
    """Canonical period text, or None if it may not be stored.

    Outer whitespace is stripped, then the remainder must match
    ``^[0-9]{1,18}$`` exactly: slashes (document-path injection),
    internal spaces, signs, decimal points, Unicode digits and
    over-length values are all rejected. Plain ints are accepted
    (callers historically pass both); bools/floats are not.
    """
    if isinstance(period, bool) or isinstance(period, float):
        return None
    if isinstance(period, int):
        text = str(period)
    elif isinstance(period, str):
        text = period.strip()
    else:
        return None
    return text if _PERIOD_RE.match(text) else None


def _validated_game_code(game_code: Any) -> Optional[str]:
    """Game code safe for a document ID; None/empty means "unknown"."""
    if game_code is None or (isinstance(game_code, str)
                             and not game_code.strip()):
        return "unknown"
    if not isinstance(game_code, str):
        return None
    game = game_code.strip()
    return game if _GAME_CODE_RE.match(game) else None


def _normalised_period_key(period: Any) -> Optional[str]:
    """Dedupe key for a stored period, or None for period-less docs.

    Numeric periods lose leading zeros ("0" and "00" are the same
    period, as are "0100"/"100"); a missing/blank period returns
    None so phantom docs are dropped instead of kept under a
    synthetic key. Non-numeric legacy periods keep their stripped
    text as the key.
    """
    if period is None or isinstance(period, bool):
        return None
    text = str(period).strip()
    if not text:
        return None
    if text.isascii() and text.isdigit():
        return text.lstrip("0") or "0"
    return text


def firestore_doc_id(period: str, game_code: Optional[str] = None) -> str:
    """Document ID scoped by game mode so modes cannot overwrite each other.

    Raises ValueError for a period/game code that fails validation,
    so an unvalidated value can never become a document path;
    ``push_draw_to_firestore`` validates first and returns False
    instead of raising.
    """
    period_text = _validated_period(period)
    game = _validated_game_code(game_code)
    if period_text is None or game is None:
        raise ValueError("invalid period or game_code for Firestore doc ID")
    return f"{game}_{period_text}"


def _is_index_error(exc: Exception) -> bool:
    text = f"{type(exc).__name__}: {exc}".lower()
    return ("index" in text or "failed_precondition" in text
            or "failed precondition" in text)


def _period_sort_key(period: Any) -> tuple:
    """Sort key ordering periods descending, numerically where possible.

    Numeric periods sort by value (so 1000 > 100 > 99, unlike the
    lexicographic order Firestore applies to the stored strings);
    non-numeric periods sort after numeric ones, lexicographically.
    """
    text = str(period).strip() if period is not None else ""
    try:
        return (1, int(text), "")
    except ValueError:
        return (0, 0, text)


def _numbers_from_docs(docs: Any,
                       game_code: Optional[str] = None) -> List[int]:
    """Extract draw numbers newest-period-first from Firestore docs.

    Legacy handling: docs missing ``ts`` are fine (ordering is by
    period, not write time).  When ``game_code`` is requested, docs
    whose game_code is missing or different are skipped (count
    logged) -- backfill game_code to make them visible per-game.
    Docs with an invalid/missing number, or with no period at all
    (phantom docs that cannot be ordered or deduped), are skipped
    (count logged).

    Dedupe key is ``(game_code, normalised period)``: the same
    period in two game modes is two draws, while "0100"/"100" and
    "0"/"00" within one mode are one. A legacy doc with no
    game_code is a wildcard duplicate of a scoped doc for the same
    period (the scoped doc wins); it is kept only when no scoped
    doc for that period exists.
    """
    requested_game = str(game_code).strip() if game_code else None
    # (game, normalised period) -> (sort_key, value, preference)
    by_key: Dict[tuple, tuple] = {}
    scoped_periods = set()
    skipped_legacy = 0
    skipped_invalid = 0
    skipped_no_period = 0
    for doc in docs:
        try:
            data: Dict[str, Any] = doc.to_dict() or {}
        except Exception:
            skipped_invalid += 1
            continue
        if not isinstance(data, dict):
            skipped_invalid += 1
            continue
        raw_game = data.get("game_code")
        doc_game = str(raw_game).strip() if raw_game else ""
        if requested_game and doc_game != requested_game:
            skipped_legacy += 1
            continue
        raw_num = data.get("number")
        if isinstance(raw_num, bool) or isinstance(raw_num, float):
            skipped_invalid += 1
            continue
        try:
            value = int(raw_num)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            skipped_invalid += 1
            continue
        if not 0 <= value <= 9:
            skipped_invalid += 1
            continue
        norm_period = _normalised_period_key(data.get("period"))
        if norm_period is None:
            skipped_no_period += 1
            continue
        preference = (1 if doc_game else 0) + \
            (1 if isinstance(data.get("period_num"), int)
             and not isinstance(data.get("period_num"), bool) else 0)
        if doc_game:
            scoped_periods.add(norm_period)
        key = (doc_game, norm_period)
        existing = by_key.get(key)
        if existing is None or preference > existing[2]:
            by_key[key] = (_period_sort_key(norm_period),
                           value, preference)
    if skipped_legacy:
        logger.warning(
            "[Firestore] Skipped %d legacy/mismatched docs without "
            "game_code=%s (backfill game_code to include them)",
            skipped_legacy, game_code)
    if skipped_invalid:
        logger.warning("[Firestore] Skipped %d docs with invalid number",
                       skipped_invalid)
    if skipped_no_period:
        logger.warning(
            "[Firestore] Skipped %d period-less docs", skipped_no_period)
    rows = [row for (doc_game, norm_period), row in by_key.items()
            if doc_game or norm_period not in scoped_periods]
    rows.sort(key=lambda row: row[0], reverse=True)
    return [value for _key, value, _pref in rows]


def fetch_firestore_history(limit: int = 5000,
                            game_code: Optional[str] = None,
                            client: Any = None) -> List[int]:
    """Return the *latest* draws, newest period first, for one game mode.

    Ordering is by numeric ``period_num`` descending in Firestore
    (string ordering + limit() picks wrong docs for variable-length
    periods), then deduped by period locally so legacy unscoped and
    game-scoped duplicates count once. Docs missing ``period_num``
    are excluded by the order_by until backfilled (see README
    migration). The filtered query needs the composite index in
    repo-root ``firestore.indexes.json`` (game_code ASC,
    period_num DESC).

    Returns [] when Firestore is unavailable or on ordinary read
    errors (backward compatible), but raises FirestoreIndexError
    when the composite index is missing/building so that failure is
    never silently mistaken for empty history.
    """
    if client is None:
        client = _get_firestore_client()
    if client is None:
        return []
    if isinstance(limit, bool) or not isinstance(limit, int):
        raise ValueError("limit must be an integer")
    limit = max(1, min(10000, limit))
    try:
        query: Any = client.collection(FIRESTORE_HISTORY_COLLECTION)
        if game_code:
            query = query.where("game_code", "==", str(game_code))
        direction = "DESCENDING"
        try:
            from firebase_admin import firestore as _fs  # type: ignore[import]
            direction = _fs.Query.DESCENDING  # type: ignore[attr-defined]
        except Exception:
            pass
        # Fetch extra rows: legacy+scoped duplicates dedupe locally, so
        # a bare limit(limit) could return fewer than `limit` draws.
        fetch_limit = min(10000, limit * 2)
        docs = query.order_by("period_num", direction=direction) \
            .limit(fetch_limit).get()
    except Exception as exc:
        if _is_index_error(exc):
            logger.error(
                "[Firestore] bdg_history composite index missing/building "
                "(game_code ASC, period_num DESC); deploy firestore.indexes.json "
                "or create it from the Firestore console link. Original "
                "error: %s", exc)
            raise FirestoreIndexError(
                "bdg_history composite index (game_code ASC, period_num DESC) "
                "missing or building; see firestore.indexes.json") from exc
        logger.warning("[Firestore] Failed to read history: %s", exc)
        return []
    draws = _numbers_from_docs(docs, game_code=game_code)[:limit]
    logger.info("[Firestore] Loaded %d latest draws (game=%s)",
                len(draws), game_code or "all")
    return draws


def push_draw_to_firestore(period: str, number: int, color: str, size: str,
                           game_code: Optional[str] = None,
                           client: Any = None) -> bool:
    """Write one draw under a game-scoped document ID. Returns success.

    Duplicate writes preserve the original ``ts`` (first-write time):
    if the document already exists it is merged without a ``ts``
    field, so replays/backfills never rewrite history timestamps.
    The stored colour is the canonical primary colour for the number
    (5=Green, 0=Red); ``color`` is accepted for caller compatibility.
    The period (after stripping outer whitespace) must match
    ``^[0-9]{1,18}$`` and the game code must be document-ID safe;
    anything else is rejected before a document ID is built.
    """
    try:
        from wingo import get_color as _canonical_color
        from wingo import validate_number as _validate_number
        number_int = _validate_number(number)
        canonical_color = _canonical_color(number_int)
    except Exception:
        return False
    period_text = _validated_period(period)
    game = _validated_game_code(game_code)
    if period_text is None or game is None:
        logger.warning(
            "[Firestore] Rejecting draw with invalid period/game_code")
        return False
    if client is None:
        client = _get_firestore_client()
    if client is None:
        return False
    try:
        doc_ref: Any = client.collection(
            FIRESTORE_HISTORY_COLLECTION).document(
                firestore_doc_id(period_text, game))
        payload: Dict[str, Any] = {
            "period": period_text,
            "period_num": int(period_text),
            "number": number_int,
            "color": canonical_color,
            "size": str(size),
            "game_code": game,
        }
        exists = False
        get_existing = getattr(doc_ref, "get", None)
        if callable(get_existing):
            snapshot = get_existing()
            exists = bool(getattr(snapshot, "exists", False))
            if not exists:
                try:
                    exists = snapshot.to_dict() is not None
                except Exception:
                    exists = False
        if exists:
            # Merge without ts: preserve the original first-write time.
            doc_ref.set(payload, merge=True)
        else:
            try:
                from firebase_admin import firestore
                ts_value: Any = firestore.SERVER_TIMESTAMP  # type: ignore[attr-defined]
            except Exception:
                ts_value = time.time()
            doc_ref.set({**payload, "ts": ts_value}, merge=False)
        logger.debug("[Firestore] Stored draw period=%s game=%s",
                     period_text, game)
        return True
    except Exception as exc:
        logger.warning("[Firestore] Failed to push draw period=%s: %s", period, exc)
        return False
