"""Optional Telegram notifications, disabled unless configured.

Set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID in the environment to enable.
With either unset this is a no-op, so local/offline runs never contact
Telegram. The token is never logged.
"""
import json
import logging
import os
import urllib.error
import urllib.request
from typing import Any, Dict

logger = logging.getLogger(__name__)


def telegram_configured() -> bool:
    return bool(os.getenv("TELEGRAM_BOT_TOKEN") and os.getenv("TELEGRAM_CHAT_ID"))


def send_prediction(prediction: Dict[str, Any]) -> bool:
    """Send a short prediction summary. Returns True only if sent."""
    token = os.getenv("TELEGRAM_BOT_TOKEN", "")
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "")
    if not token or not chat_id:
        logger.debug("Telegram not configured; skipping notification")
        return False
    primary = (prediction or {}).get("primary_prediction") or {}
    text = (
        "BDG prediction (uncalibrated score, not a guarantee)\n"
        f"Period: {prediction.get('next_period', '?')}\n"
        f"Primary: {primary.get('number', '?')} "
        f"{primary.get('color', '')} {primary.get('size', '')}"
    )
    payload = json.dumps({"chat_id": chat_id, "text": text}).encode("utf-8")
    request = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/sendMessage",
        data=payload,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return response.status == 200
    except (urllib.error.URLError, OSError) as exc:
        logger.warning("Telegram notification failed: %s", type(exc).__name__)
        return False
